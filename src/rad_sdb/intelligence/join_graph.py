"""Deterministic foreign-key join graph and shortest-path join discovery."""

from __future__ import annotations

from collections import deque

from pydantic import BaseModel

from rad_sdb.metadata.models import CatalogSnapshot, ConstraintType


class GraphNode(BaseModel, frozen=True):
    id: str  # schema.table
    schema_name: str
    name: str
    object_type: str
    column_count: int


class GraphEdge(BaseModel, frozen=True):
    from_node: str
    to_node: str
    from_columns: tuple[str, ...]
    to_columns: tuple[str, ...]
    constraint_name: str | None = None


class JoinGraph(BaseModel, frozen=True):
    snapshot_id: str
    nodes: tuple[GraphNode, ...]
    edges: tuple[GraphEdge, ...]

    def shortest_join_path(self, start_table: str, end_table: str) -> list[GraphEdge]:
        """BFS shortest FK path between two qualified node IDs (undirected traversal)."""
        if start_table == end_table:
            return []
        adj: dict[str, list[tuple[str, GraphEdge]]] = {}
        for edge in self.edges:
            adj.setdefault(edge.from_node, []).append((edge.to_node, edge))
            adj.setdefault(edge.to_node, []).append((edge.from_node, edge))

        visited = {start_table}
        queue: deque[tuple[str, list[GraphEdge]]] = deque([(start_table, [])])
        while queue:
            current, path = queue.popleft()
            for neighbor, edge in adj.get(current, []):
                if neighbor in visited:
                    continue
                next_path = [*path, edge]
                if neighbor == end_table:
                    return next_path
                visited.add(neighbor)
                queue.append((neighbor, next_path))
        return []


class SuggestedRelationship(BaseModel, frozen=True):
    """Heuristic missing-FK candidate requiring explicit user confirmation before treating as fact."""

    from_node: str
    to_node: str
    from_column: str
    to_column: str
    confidence: float
    reason: str
    status: str = "suggested"  # suggested | confirmed | rejected


def _singularize(name: str) -> str:
    low = name.lower()
    if low.endswith("ies") and len(low) > 4:
        return low[:-3] + "y"
    if low.endswith("ses") and len(low) > 4:
        return low[:-2]
    if low.endswith("s") and not low.endswith("ss") and len(low) > 2:
        return low[:-1]
    return low


def suggest_relationships(
    snapshot: CatalogSnapshot,
    *,
    min_confidence: float = 0.65,
) -> list[SuggestedRelationship]:
    """Infer likely join relationships where formal FK constraints are missing.

    Suggestions are marked ``status='suggested'`` and MUST be confirmed by the user.
    """
    existing = build_join_graph(snapshot)
    declared_pairs = {
        (e.from_node, c.lower(), e.to_node)
        for e in existing.edges
        for c in e.from_columns
    }

    # Index single-column primary keys by table name & singularized base name
    pk_targets: list[tuple[str, str, str, str, str]] = []  # (qname, tbl, singular, pk_col, norm_type)
    for obj in snapshot.objects:
        pks = [c for c in obj.columns if c.is_primary_key]
        if len(pks) == 1:
            pk = pks[0]
            pk_targets.append(
                (obj.qualified_name, obj.name.lower(), _singularize(obj.name), pk.name.lower(), pk.normalized_type)
            )

    suggestions: list[SuggestedRelationship] = []
    seen: set[tuple[str, str, str, str]] = set()
    for obj in snapshot.objects:
        for col in obj.columns:
            if col.is_primary_key:
                continue
            cname = col.name.lower()
            if not cname.endswith("_id") and cname != "id":
                continue
            stem = cname[:-3] if cname.endswith("_id") else ""
            if not stem:
                continue
            for qname, tbl, sing, pk_col, pk_type in pk_targets:
                if qname == obj.qualified_name:
                    continue
                if (obj.qualified_name, cname, qname) in declared_pairs:
                    continue
                if col.normalized_type != pk_type:
                    continue
                score = 0.0
                reasons: list[str] = []
                if stem in (sing, tbl):
                    score = 0.90 if pk_col in ("id", cname) else 0.78
                    reasons.append(f"column '{col.name}' matches table '{tbl}' PK '{pk_col}'")
                elif cname == pk_col and pk_col != "id":
                    score = 0.80
                    reasons.append(f"shared identifier column '{col.name}'")
                if score >= min_confidence:
                    key = (obj.qualified_name, col.name, qname, pk_col)
                    if key not in seen:
                        seen.add(key)
                        suggestions.append(
                            SuggestedRelationship(
                                from_node=obj.qualified_name,
                                to_node=qname,
                                from_column=col.name,
                                to_column=pk_col,
                                confidence=round(score, 2),
                                reason="; ".join(reasons) + f" ({col.normalized_type})",
                            )
                        )
    suggestions.sort(key=lambda s: (-s.confidence, s.from_node, s.from_column))
    return suggestions


def build_join_graph(snapshot: CatalogSnapshot) -> JoinGraph:
    nodes = [
        GraphNode(
            id=obj.qualified_name,
            schema_name=obj.schema_name,
            name=obj.name,
            object_type=obj.object_type.value,
            column_count=len(obj.columns),
        )
        for obj in snapshot.objects
    ]
    node_ids = {n.id for n in nodes}
    edges: list[GraphEdge] = []
    for obj in snapshot.objects:
        for con in obj.constraints:
            if con.constraint_type != ConstraintType.FOREIGN_KEY or not con.referred_table:
                continue
            ref_schema = con.referred_schema or obj.schema_name
            target_id = f"{ref_schema}.{con.referred_table}"
            if target_id not in node_ids:
                # Fallback match by bare table name across single-schema snapshots
                matches = [n.id for n in nodes if n.name == con.referred_table]
                target_id = matches[0] if matches else target_id
            edges.append(
                GraphEdge(
                    from_node=obj.qualified_name,
                    to_node=target_id,
                    from_columns=con.columns,
                    to_columns=con.referred_columns,
                    constraint_name=con.name,
                )
            )
    return JoinGraph(snapshot_id=snapshot.id, nodes=tuple(nodes), edges=tuple(edges))
