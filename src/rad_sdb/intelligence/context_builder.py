"""Trusted Metadata Context Builder pinned to snapshot + Reference Model version.

Treats all discovered names/comments as untrusted data and exposes ONLY approved
mappings as trusted semantic facts.
"""

from __future__ import annotations

import re
import threading

from pydantic import BaseModel, Field

from rad_sdb.metadata.models import CatalogSnapshot
from rad_sdb.reference_model.models import MappingCandidate, MappingStatus

from .join_graph import GraphEdge, build_join_graph
from .policy import ProjectSQLPolicy

_TOKEN_RE = re.compile(r"[a-z0-9]+")
_STOP_WORDS = frozenset(
    {
        "the", "and", "for", "this", "that", "with", "from", "what", "show", "find",
        "give", "list", "get", "all", "can", "you", "details", "detail", "info",
        "information", "data", "full", "please", "about", "where", "how", "are", "is",
        "id", "no", "number", "record", "records", "many", "only", "name", "names",
        "status", "active", "inactive", "count", "total", "have", "has", "want", "yes",
        "not", "its", "their", "each", "per", "every", "table", "tables", "row", "rows",
        "without", "more", "less", "than", "between", "after", "before", "sort", "by",
    }
)


def _select_relevant_objects(
    snapshot: CatalogSnapshot,
    question: str | None,
    max_tables: int,
) -> list:
    """Rank and prune snapshot objects to the most relevant tables for a question.

    Prevents massive multi-hundred-table ERP schemas from blowing
    LLM context windows or timing out.
    """
    if not question or len(snapshot.objects) <= max_tables:
        return list(snapshot.objects[:max_tables])

    raw_tokens = [t for t in _TOKEN_RE.findall(question.lower()) if len(t) >= 2 and t not in _STOP_WORDS]
    # Also recognize ERP-style short code prefixes like HREM -> emp / hr
    prefix_hints: set[str] = set()
    for t in raw_tokens:
        if len(t) == 4 and t.isalpha():
            prefix_hints.add(t[:2])
            prefix_hints.add(t[2:])
    stems = {t.rstrip("s") for t in raw_tokens if len(t) >= 3}
    all_terms = set(raw_tokens) | stems | prefix_hints

    scored: list[tuple[int, str, object]] = []
    for obj in snapshot.objects:
        if obj.object_type.value != "table":
            continue
        score = 0
        tlow = obj.name.lower()
        tparts = set(tlow.split("_"))
        for term in all_terms:
            if term in tparts:
                score += 12
            elif term in tlow:
                score += 5
        for col in obj.columns:
            clow = col.name.lower()
            for term in all_terms:
                if term == clow or clow == f"{term}_code" or clow == f"{term}_no" or clow == f"{term}_id":
                    score += 8
                elif len(term) >= 3 and term in clow:
                    score += 2
        if score > 0:
            scored.append((score, obj.qualified_name, obj))

    scored.sort(key=lambda item: (-item[0], item[1]))
    chosen = [item[2] for item in scored[:max_tables]]
    if not chosen:
        return list(snapshot.objects[:max_tables])
    return chosen


class TrustedColumnContext(BaseModel, frozen=True):
    name: str
    data_type: str
    normalized_type: str
    is_primary_key: bool
    approved_concept_id: str | None = None
    approved_concept_name: str | None = None
    untrusted_comment: str | None = None


class TrustedTableContext(BaseModel, frozen=True):
    qualified_name: str
    object_type: str
    columns: tuple[TrustedColumnContext, ...]
    untrusted_comment: str | None = None


class MetadataContextPacket(BaseModel, frozen=True):
    snapshot_id: str
    reference_model_version_id: str | None = None
    tables: tuple[TrustedTableContext, ...] = ()
    declared_joins: tuple[GraphEdge, ...] = ()
    ambiguous_terms: dict[str, tuple[str, ...]] = Field(default_factory=dict)
    total_tables_in_snapshot: int = 0
    estimated_prompt_tokens: int = 0
    tokens_saved_pct: float = 0.0
    compact_ddl: str = ""


def format_compact_ddl(
    tables: tuple[TrustedTableContext, ...],
    joins: tuple[GraphEdge, ...],
    *,
    max_chars: int = 4500,
) -> str:
    """Serialize selected tables/joins into ultra-compact DDL-lite to minimize LLM tokens."""
    fk_targets: dict[tuple[str, str], str] = {}
    for edge in joins:
        if edge.from_columns and edge.to_columns:
            src_tbl = edge.from_node.split(".")[-1]
            dst_tbl = edge.to_node.split(".")[-1]
            fk_targets[(src_tbl, edge.from_columns[0])] = f"{dst_tbl}.{edge.to_columns[0]}"

    lines: list[str] = []
    used = 0
    for tbl in tables:
        tname = tbl.qualified_name.split(".")[-1]
        col_bits: list[str] = []
        for c in tbl.columns:
            bit = f"{c.name} {c.normalized_type}"
            if c.is_primary_key:
                bit += " PK"
            fk = fk_targets.get((tname, c.name))
            if fk:
                bit += f"->{fk}"
            if c.approved_concept_name:
                bit += f"[{c.approved_concept_id}]"
            col_bits.append(bit)
        line = f"{tname}({', '.join(col_bits)})"
        if used + len(line) + 1 > max_chars and lines:
            break
        lines.append(line)
        used += len(line) + 1

    for edge in joins[:20]:
        line = (
            f"FK {edge.from_node.split('.')[-1]}.{','.join(edge.from_columns)}"
            f"={edge.to_node.split('.')[-1]}.{','.join(edge.to_columns)}"
        )
        if used + len(line) + 1 > max_chars:
            break
        lines.append(line)
        used += len(line) + 1
    return "\n".join(lines)


def _stem_token(tok: str) -> str:
    if len(tok) > 4 and tok.endswith("ies"):
        return tok[:-3] + "y"
    if len(tok) > 4 and tok.endswith("s") and not tok.endswith(("ss", "us", "is")):
        return tok[:-1]
    return tok


def extract_query_tokens(question: str | None) -> list[str]:
    """Extract normalized lookup tokens (avoiding junk 2-char splits of normal English words).

    Only splits uppercase/mixed ERP-style 4-char code prefixes (e.g. ``HREM-2026-00892`` -> ``hr``, ``emp``).
    """
    if not question:
        return []
    raw_lower = [t for t in _TOKEN_RE.findall(question.lower()) if len(t) >= 2 and t not in _STOP_WORDS]
    stems = {_stem_token(t) for t in raw_lower if len(t) >= 4}
    hints: set[str] = set()
    # Split ONLY all-caps 4-char code prefixes from the original-case question (e.g. HREM, POIN)
    for orig in re.findall(r"\b[A-Z]{4}(?=[-_0-9\s]|$)", question):
        low = orig.lower()
        if low not in _STOP_WORDS:
            hints.add(low[:2])
            hints.add(low[2:])
    return sorted(set(raw_lower) | stems | hints)


def build_context_packet(
    snapshot: CatalogSnapshot,
    mappings: list[MappingCandidate],
    *,
    reference_model_version_id: str | None = None,
    question: str | None = None,
    ranked_table_names: list[str] | None = None,
    max_tables: int = 8,
    max_chars: int = 4500,
    include_bridge_tables: bool = False,
    sql_policy: ProjectSQLPolicy | None = None,
) -> MetadataContextPacket:
    """Build a minimal-token, trusted context packet pinned to a snapshot + model version.

    When ``sql_policy`` is provided, only allowlisted tables are visible and blocked
    columns are stripped before prompt construction.
    """
    if sql_policy is not None:
        allowed_objs = tuple(
            obj
            for obj in snapshot.objects
            if sql_policy.is_table_allowed(obj.name, obj.schema_name)
        )
        effective_snapshot = snapshot.model_copy(update={"objects": allowed_objs})
    else:
        effective_snapshot = snapshot

    approved: dict[tuple[str, str, str], MappingCandidate] = {}
    term_map: dict[str, set[str]] = {}
    for m in mappings:
        if reference_model_version_id and m.reference_model_version_id != reference_model_version_id:
            continue
        if m.status == MappingStatus.APPROVED:
            if sql_policy is not None and (
                not sql_policy.is_table_allowed(m.object_name, m.schema_name)
                or m.column_name.lower() in sql_policy.blocked_columns_for(m.object_name, m.schema_name)
            ):
                continue
            approved[(m.schema_name, m.object_name, m.column_name)] = m
            term_map.setdefault(m.column_name.lower(), set()).add(m.concept_id)

    if ranked_table_names:
        by_name = {obj.name: obj for obj in effective_snapshot.objects}
        selected_objs = [by_name[n] for n in ranked_table_names if n in by_name][:max_tables]
        if not selected_objs:
            selected_objs = _select_relevant_objects(effective_snapshot, question, max_tables)
    else:
        selected_objs = _select_relevant_objects(effective_snapshot, question, max_tables)

    graph = build_join_graph(effective_snapshot)
    selected_ids = {obj.qualified_name for obj in selected_objs}

    # Optional bridge-table discovery (Ollama path): include junction tables linking 2+ selected tables
    if include_bridge_tables and len(selected_objs) >= 2 and len(selected_objs) < max_tables:
        by_qname = {obj.qualified_name: obj for obj in effective_snapshot.objects}
        adjacency: dict[str, set[str]] = {}
        for edge in graph.edges:
            if edge.from_node in selected_ids:
                adjacency.setdefault(edge.to_node, set()).add(edge.from_node)
            if edge.to_node in selected_ids:
                adjacency.setdefault(edge.from_node, set()).add(edge.to_node)
        bridge_candidates = sorted(
            (
                (len(linked), node_id)
                for node_id, linked in adjacency.items()
                if node_id not in selected_ids and len(linked) >= 2 and node_id in by_qname
            ),
            key=lambda item: (-item[0], item[1]),
        )
        for _deg, node_id in bridge_candidates:
            if len(selected_objs) >= max_tables:
                break
            selected_objs.append(by_qname[node_id])
            selected_ids.add(node_id)

    # 1-hop FK neighbor expansion (within budget)
    if len(selected_objs) < max_tables:
        by_qname = {obj.qualified_name: obj for obj in effective_snapshot.objects}
        for edge in graph.edges:
            if len(selected_objs) >= max_tables:
                break
            neighbor = None
            if edge.from_node in selected_ids and edge.to_node not in selected_ids:
                neighbor = by_qname.get(edge.to_node)
            elif edge.to_node in selected_ids and edge.from_node not in selected_ids:
                neighbor = by_qname.get(edge.from_node)
            if neighbor is not None:
                selected_objs.append(neighbor)
                selected_ids.add(neighbor.qualified_name)

    tables: list[TrustedTableContext] = []
    for obj in selected_objs:
        blocked_cols = (
            sql_policy.blocked_columns_for(obj.name, obj.schema_name)
            if sql_policy is not None
            else frozenset()
        )
        cols: list[TrustedColumnContext] = []
        for col in obj.columns:
            if col.name.lower() in blocked_cols:
                continue
            mapping = approved.get((obj.schema_name, obj.name, col.name))
            cols.append(
                TrustedColumnContext(
                    name=col.name,
                    data_type=col.data_type,
                    normalized_type=col.normalized_type,
                    is_primary_key=col.is_primary_key,
                    approved_concept_id=mapping.concept_id if mapping else None,
                    approved_concept_name=mapping.concept_name if mapping else None,
                    untrusted_comment=col.comment,
                )
            )
        tables.append(
            TrustedTableContext(
                qualified_name=obj.qualified_name,
                object_type=obj.object_type.value,
                columns=tuple(cols),
                untrusted_comment=obj.comment,
            )
        )

    relevant_joins = tuple(
        e for e in graph.edges if e.from_node in selected_ids and e.to_node in selected_ids
    )[:25]
    compact_ddl = format_compact_ddl(tuple(tables), relevant_joins, max_chars=max_chars)
    est_tokens = max(1, len(compact_ddl) // 4)
    full_est_chars = sum(len(o.name) + sum(len(c.name) + 12 for c in o.columns) for o in effective_snapshot.objects)
    full_est_tokens = max(est_tokens, full_est_chars // 4)
    saved_pct = round(max(0.0, (1.0 - (est_tokens / full_est_tokens)) * 100.0), 1) if full_est_tokens else 0.0

    ambiguous = {
        term: tuple(sorted(concepts))
        for term, concepts in term_map.items()
        if len(concepts) > 1
    }
    return MetadataContextPacket(
        snapshot_id=snapshot.id,
        reference_model_version_id=reference_model_version_id,
        tables=tuple(tables),
        declared_joins=relevant_joins,
        ambiguous_terms=ambiguous,
        total_tables_in_snapshot=len(effective_snapshot.objects),
        estimated_prompt_tokens=est_tokens,
        tokens_saved_pct=saved_pct,
        compact_ddl=compact_ddl,
    )


class SnapshotContextCache:
    """Thread-safe per-connection metadata graph/context cache invalidated on snapshot change."""

    def __init__(self, max_entries: int = 64) -> None:
        self._max_entries = max_entries
        self._lock = threading.Lock()
        self._cache: dict[tuple[str, str, str], MetadataContextPacket] = {}
        self._snap_versions: dict[str, str] = {}

    def get(
        self, source_id: str, snapshot_id: str, cache_key: str
    ) -> MetadataContextPacket | None:
        with self._lock:
            if self._snap_versions.get(source_id) != snapshot_id:
                return None
            return self._cache.get((source_id, snapshot_id, cache_key))

    def put(
        self, source_id: str, snapshot_id: str, cache_key: str, packet: MetadataContextPacket
    ) -> None:
        with self._lock:
            prev_snap = self._snap_versions.get(source_id)
            if prev_snap and prev_snap != snapshot_id:
                stale = [k for k in self._cache if k[0] == source_id and k[1] != snapshot_id]
                for k in stale:
                    self._cache.pop(k, None)
            self._snap_versions[source_id] = snapshot_id
            if len(self._cache) >= self._max_entries:
                oldest = next(iter(self._cache))
                self._cache.pop(oldest, None)
            self._cache[(source_id, snapshot_id, cache_key)] = packet

    def invalidate_source(self, source_id: str) -> None:
        with self._lock:
            self._snap_versions.pop(source_id, None)
            stale = [k for k in self._cache if k[0] == source_id]
            for k in stale:
                self._cache.pop(k, None)
