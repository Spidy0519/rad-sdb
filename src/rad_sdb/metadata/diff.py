"""Structural snapshot diff engine with uncertain possible-rename detection."""

from __future__ import annotations

import re
from difflib import SequenceMatcher

from rad_sdb.core.ids import new_id

from .models import (
    CatalogSnapshot,
    ColumnChange,
    ColumnDef,
    DiffChangeType,
    FieldDelta,
    ObjectChange,
    RenameCandidate,
    SchemaObject,
    SnapshotDiff,
)

_TOKEN_SPLIT = re.compile(r"[^a-z0-9]+")


def _name_similarity(a: str, b: str) -> float:
    a_low, b_low = a.lower(), b.lower()
    seq_ratio = SequenceMatcher(None, a_low, b_low).ratio()
    a_toks = {t for t in _TOKEN_SPLIT.split(a_low) if t}
    b_toks = {t for t in _TOKEN_SPLIT.split(b_low) if t}
    jaccard = len(a_toks & b_toks) / len(a_toks | b_toks) if (a_toks or b_toks) else 0.0
    return max(seq_ratio, jaccard)


def _column_deltas(old_col: ColumnDef, new_col: ColumnDef) -> tuple[FieldDelta, ...]:
    deltas: list[FieldDelta] = []
    for field in ("normalized_type", "nullable", "default_expr", "is_primary_key", "comment"):
        old_val = getattr(old_col, field)
        new_val = getattr(new_col, field)
        if old_val != new_val:
            deltas.append(FieldDelta(field=field, old_value=old_val, new_value=new_val))
    return tuple(deltas)


def _detect_column_renames(
    obj_schema: str,
    obj_name: str,
    removed: list[ColumnDef],
    added: list[ColumnDef],
) -> list[RenameCandidate]:
    candidates: list[RenameCandidate] = []
    for old_col in removed:
        for new_col in added:
            reasons: list[str] = []
            score = 0.0
            if old_col.normalized_type == new_col.normalized_type:
                score += 0.35
                reasons.append("matching_normalized_type")
            if old_col.nullable == new_col.nullable:
                score += 0.1
                reasons.append("matching_nullability")
            if old_col.ordinal_position == new_col.ordinal_position:
                score += 0.15
                reasons.append("same_ordinal_position")
            sim = _name_similarity(old_col.name, new_col.name)
            score += 0.4 * sim
            if sim >= 0.4:
                reasons.append(f"name_similarity={sim:.2f}")
            if score >= 0.55:
                candidates.append(
                    RenameCandidate(
                        entity_type="column",
                        schema_name=obj_schema,
                        object_name=obj_name,
                        old_name=old_col.name,
                        new_name=new_col.name,
                        score=round(min(score, 0.99), 3),
                        certainty="uncertain",
                        reasons=tuple(reasons),
                    )
                )
    return sorted(candidates, key=lambda c: c.score, reverse=True)


def _detect_table_renames(
    removed: list[SchemaObject], added: list[SchemaObject]
) -> list[RenameCandidate]:
    candidates: list[RenameCandidate] = []
    for old_obj in removed:
        old_cols = {c.name for c in old_obj.columns}
        for new_obj in added:
            if old_obj.schema_name != new_obj.schema_name:
                continue
            new_cols = {c.name for c in new_obj.columns}
            col_overlap = (
                len(old_cols & new_cols) / len(old_cols | new_cols)
                if (old_cols or new_cols)
                else 0.0
            )
            name_sim = _name_similarity(old_obj.name, new_obj.name)
            score = 0.65 * col_overlap + 0.35 * name_sim
            if score >= 0.55:
                reasons = [f"column_jaccard={col_overlap:.2f}", f"name_similarity={name_sim:.2f}"]
                candidates.append(
                    RenameCandidate(
                        entity_type="table",
                        schema_name=old_obj.schema_name,
                        old_name=old_obj.name,
                        new_name=new_obj.name,
                        score=round(min(score, 0.99), 3),
                        certainty="uncertain",
                        reasons=tuple(reasons),
                    )
                )
    return sorted(candidates, key=lambda c: c.score, reverse=True)


def diff_snapshots(base: CatalogSnapshot, target: CatalogSnapshot) -> SnapshotDiff:
    """Compute structural diff and uncertain rename candidates between two snapshots."""
    base_map = {o.qualified_name: o for o in base.objects}
    target_map = {o.qualified_name: o for o in target.objects}

    changes: list[ObjectChange] = []
    removed_objs: list[SchemaObject] = []
    added_objs: list[SchemaObject] = []
    rename_candidates: list[RenameCandidate] = []

    for qname in sorted(set(base_map) | set(target_map)):
        old_obj = base_map.get(qname)
        new_obj = target_map.get(qname)
        if old_obj is None and new_obj is not None:
            added_objs.append(new_obj)
            changes.append(
                ObjectChange(
                    schema_name=new_obj.schema_name,
                    object_name=new_obj.name,
                    object_type=new_obj.object_type,
                    change_type=DiffChangeType.ADDED,
                )
            )
            continue
        if new_obj is None and old_obj is not None:
            removed_objs.append(old_obj)
            changes.append(
                ObjectChange(
                    schema_name=old_obj.schema_name,
                    object_name=old_obj.name,
                    object_type=old_obj.object_type,
                    change_type=DiffChangeType.REMOVED,
                )
            )
            continue
        assert old_obj is not None and new_obj is not None
        if old_obj.content_hash == new_obj.content_hash:
            continue

        old_cols = {c.name: c for c in old_obj.columns}
        new_cols = {c.name: c for c in new_obj.columns}
        col_changes: list[ColumnChange] = []
        removed_cols: list[ColumnDef] = []
        added_cols: list[ColumnDef] = []
        for cname in sorted(set(old_cols) | set(new_cols)):
            oc, nc = old_cols.get(cname), new_cols.get(cname)
            if oc is None and nc is not None:
                added_cols.append(nc)
                col_changes.append(
                    ColumnChange(
                        schema_name=new_obj.schema_name,
                        object_name=new_obj.name,
                        column_name=cname,
                        change_type=DiffChangeType.ADDED,
                    )
                )
            elif nc is None and oc is not None:
                removed_cols.append(oc)
                col_changes.append(
                    ColumnChange(
                        schema_name=old_obj.schema_name,
                        object_name=old_obj.name,
                        column_name=cname,
                        change_type=DiffChangeType.REMOVED,
                    )
                )
            elif oc is not None and nc is not None and oc.content_hash != nc.content_hash:
                col_changes.append(
                    ColumnChange(
                        schema_name=new_obj.schema_name,
                        object_name=new_obj.name,
                        column_name=cname,
                        change_type=DiffChangeType.CHANGED,
                        deltas=_column_deltas(oc, nc),
                    )
                )

        if removed_cols and added_cols:
            rename_candidates.extend(
                _detect_column_renames(
                    new_obj.schema_name, new_obj.name, removed_cols, added_cols
                )
            )

        old_con = {c.content_hash: c for c in old_obj.constraints}
        new_con = {c.content_hash: c for c in new_obj.constraints}
        con_changes: list[FieldDelta] = []
        for h in set(old_con) - set(new_con):
            con_changes.append(
                FieldDelta(field="constraint", old_value=old_con[h].model_dump(), new_value=None)
            )
        for h in set(new_con) - set(old_con):
            con_changes.append(
                FieldDelta(field="constraint", old_value=None, new_value=new_con[h].model_dump())
            )

        old_idx = {i.content_hash: i for i in old_obj.indexes}
        new_idx = {i.content_hash: i for i in new_obj.indexes}
        idx_changes: list[FieldDelta] = []
        for h in set(old_idx) - set(new_idx):
            idx_changes.append(
                FieldDelta(field="index", old_value=old_idx[h].model_dump(), new_value=None)
            )
        for h in set(new_idx) - set(old_idx):
            idx_changes.append(
                FieldDelta(field="index", old_value=None, new_value=new_idx[h].model_dump())
            )

        changes.append(
            ObjectChange(
                schema_name=new_obj.schema_name,
                object_name=new_obj.name,
                object_type=new_obj.object_type,
                change_type=DiffChangeType.CHANGED,
                column_changes=tuple(col_changes),
                constraint_changes=tuple(con_changes),
                index_changes=tuple(idx_changes),
            )
        )

    if removed_objs and added_objs:
        rename_candidates.extend(_detect_table_renames(removed_objs, added_objs))

    return SnapshotDiff(
        id=new_id("diff"),
        workspace_id=target.workspace_id,
        source_id=target.source_id,
        base_snapshot_id=base.id,
        target_snapshot_id=target.id,
        object_changes=tuple(changes),
        rename_candidates=tuple(rename_candidates),
    )
