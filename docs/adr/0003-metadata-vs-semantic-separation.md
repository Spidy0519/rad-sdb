# ADR 0003: Separation of Structural Metadata and Semantic Mappings

- **Status:** Accepted
- **Date:** 2026-12-25

## Context
Ambiguous column names like `grade` or `class` mean completely different things across tables (`students.grade` vs `exam_results.grade`, `students.class` vs `fee_details.class`). Guessing semantics silently poisons analytics and AI answers.

## Decision
Store discovered structure (`SchemaObject`, `ColumnDef`, `ConstraintDef`, `IndexDef`) separately from semantic `ReferenceModel` concepts, `MappingCandidate` records, `MappingEvidence` rows, and `ReviewDecision` audits. Suggestions remain `CANDIDATE` or `NEEDS_REVIEW` until approved by a human reviewer (or a narrow explicit rule). When a new snapshot changes a mapped column's hash or removes it, revalidation marks the mapping `STALE` / `NEEDS_REVIEW`.

## Consequences
- No semantic inference mutates structural metadata.
- Every semantic claim is auditable with independent evidence records and review history.
