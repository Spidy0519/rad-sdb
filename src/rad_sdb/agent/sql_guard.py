"""SQLGlot AST read-only SQL validator pinned to a specific CatalogSnapshot."""

from __future__ import annotations

import re
from typing import Any

import sqlglot
from pydantic import BaseModel, Field
from sqlglot import exp

from rad_sdb.core.db_providers import ENGINE_SQLGLOT_DIALECT, PROVIDER_SPEC_MAP
from rad_sdb.intelligence.policy import ProjectSQLPolicy
from rad_sdb.metadata.models import CatalogSnapshot

_MYSQL_CONDITIONAL_COMMENT_RE = re.compile(r"/\*![0-9]*")

_DANGEROUS_FUNCTIONS = frozenset(
    {
        "load_file",
        "load_extension",
        "randomblob",
        "zeroblob",
        "pg_read_file",
        "pg_read_binary_file",
        "pg_ls_dir",
        "pg_sleep",
        "pg_terminate_backend",
        "pg_cancel_backend",
        "pg_reload_conf",
        "pg_rotate_logfile",
        "pg_execute_server_program",
        "dblink",
        "dblink_exec",
        "dblink_connect",
        "lo_import",
        "lo_export",
        "lo_unlink",
        "lo_put",
        "lo_get",
        "set_config",
        "query_to_xml",
        "query_to_xml_and_xmlschema",
        "table_to_xml",
        "database_to_xml",
        "sleep",
        "benchmark",
        "xp_cmdshell",
        "openrowset",
        "opendatasource",
        "openquery",
        "sp_executesql",
        "sp_configure",
        "attach",
        "detach",
        "eval",
        "exec",
        "sqlite_compileoption_get",
        "sqlite_compileoption_used",
    }
)

_FORBIDDEN_EXPRESSIONS = (
    exp.Insert,
    exp.Update,
    exp.Delete,
    exp.Drop,
    exp.Alter,
    exp.Create,
    exp.Command,
    exp.TruncateTable,
    exp.Pragma,
    exp.Grant,
    exp.Revoke,
    exp.Into,
    exp.Merge,
    exp.LoadData,
    exp.Copy,
)

_SAFE_FUNCTIONS_COMMON = frozenset(
    {
        # Aggregates
        "count",
        "sum",
        "avg",
        "min",
        "max",
        "total",
        "count_if",
        "any_value",
        "group_concat",
        "string_agg",
        "array_agg",
        "stddev",
        "stddev_pop",
        "stddev_samp",
        "variance",
        "var_pop",
        "var_samp",
        "median",
        # Null / conditional / conversion
        "coalesce",
        "ifnull",
        "nullif",
        "nvl",
        "if",
        "iif",
        "greatest",
        "least",
        "typeof",
        "cast",
        "try_cast",
        # String
        "lower",
        "upper",
        "trim",
        "ltrim",
        "rtrim",
        "length",
        "len",
        "char_length",
        "character_length",
        "octet_length",
        "substr",
        "substring",
        "replace",
        "concat",
        "concat_ws",
        "left",
        "right",
        "lpad",
        "rpad",
        "reverse",
        "instr",
        "position",
        "charindex",
        "initcap",
        "split_part",
        # Math
        "abs",
        "round",
        "floor",
        "ceil",
        "ceiling",
        "mod",
        "power",
        "pow",
        "sqrt",
        "sign",
        "trunc",
        "truncate",
        "log",
        "log10",
        "exp",
        # Date / time
        "now",
        "current_date",
        "current_time",
        "current_timestamp",
        "date",
        "time",
        "datetime",
        "timestamp",
        "year",
        "month",
        "day",
        "hour",
        "minute",
        "second",
        "quarter",
        "week",
        "dayofweek",
        "dayofyear",
        "datediff",
        "date_diff",
        "timestampdiff",
        "date_add",
        "date_sub",
        "date_trunc",
        "date_part",
        "extract",
        "to_char",
        "to_date",
        "to_timestamp",
        "to_number",
        # Window / ranking
        "row_number",
        "rank",
        "dense_rank",
        "ntile",
        "lag",
        "lead",
        "first_value",
        "last_value",
        "percent_rank",
        "cume_dist",
        # Read-only JSON inspection
        "json_extract",
        "json_extract_path",
        "json_extract_path_text",
        "json_array_length",
        "json_type",
        "json_valid",
        # Logical / SQLGlot internal predicate helpers that inherit from exp.Func
        "anonymous",
        "eq",
        "neq",
        "lt",
        "lte",
        "gt",
        "gte",
        "and",
        "or",
        "not",
        "is",
        "like",
        "ilike",
        "regexp",
        "exists",
        "in",
        "between",
        "case",
        "distinct",
        "paren",
        "tsordstotime",
        "strtotime",
        "timetostr",
        "time_to_str",
        "str_to_time",
        "str_to_date",
        "date_format",
        "strftime",
        "dateadd",
        "datesub",
        "datetrunc",
        "datepart",
        "unixtimestamp",
        "unix_timestamp",
        "from_unixtime",
        "getdate",
        "sysdate",
        "localtime",
        "localtimestamp",
        "array_length",
        "regexp_like",
        "regexp_replace",
        "regexp_extract",
        "bool_and",
        "bool_or",
        "logical_and",
        "logical_or",
        "approx_count_distinct",
    }
)

_SAFE_FUNCTIONS_BY_DIALECT: dict[str, frozenset[str]] = {
    "sqlite": _SAFE_FUNCTIONS_COMMON | {"printf", "unicode", "char", "sqlite_version", "julianday", "json_object", "json_array", "json_each"},
    "mysql": _SAFE_FUNCTIONS_COMMON | {"version", "database", "schema", "curdate", "curtime", "ifnull", "group_concat", "char_length", "date_format", "timestampdiff", "str_to_date", "md5", "sha1", "sha2", "json_unquote", "json_contains"},
    "postgres": _SAFE_FUNCTIONS_COMMON | {"version", "current_database", "current_schema", "age", "btrim", "strpos", "to_hex", "array_to_string", "jsonb_extract_path", "jsonb_extract_path_text", "jsonb_array_length", "jsonb_typeof"},
    "tsql": _SAFE_FUNCTIONS_COMMON | {"isnull", "len", "charindex", "getdate", "getutcdate", "datepart", "datediff", "dateadd", "format", "convert", "try_convert", "string_agg", "db_name"},
    "snowflake": _SAFE_FUNCTIONS_COMMON | {"iff", "nvl2", "zeroifnull", "nullifzero", "date_trunc", "datediff", "dateadd", "to_varchar", "parse_json", "try_parse_json", "get_path", "array_size", "object_keys"},
    "databricks": _SAFE_FUNCTIONS_COMMON | {"iff", "nvl2", "date_trunc", "datediff", "date_add", "to_date", "to_timestamp", "get_json_object", "size", "explode", "collect_list", "collect_set"},
}

_DIALECT_MAP = {
    **ENGINE_SQLGLOT_DIALECT,
    **{pid: spec.sqlglot_dialect for pid, spec in PROVIDER_SPEC_MAP.items()},
}

_SAFE_SYSTEM_SCHEMAS = frozenset({"information_schema", "pg_catalog"})
_SAFE_INFORMATION_SCHEMA_TABLES = frozenset(
    {
        "tables",
        "columns",
        "views",
        "table_constraints",
        "key_column_usage",
        "referential_constraints",
        "statistics",
        "schemata",
        "pg_tables",
        "pg_views",
        "pg_class",
        "pg_attribute",
        "pg_namespace",
    }
)
_SAFE_SQLITE_CATALOG_TABLES = frozenset({"sqlite_master", "sqlite_schema"})


class SQLValidationResult(BaseModel, frozen=True):
    valid: bool
    normalized_sql: str = ""
    reasons: tuple[str, ...] = ()
    referenced_tables: tuple[str, ...] = ()
    limit_applied: int | None = None
    ast_checks: tuple[str, ...] = Field(default_factory=tuple)


def _direct_select_sources(sel: exp.Select) -> tuple[list[exp.Table], bool]:
    """Return direct ``FROM``/``JOIN`` tables for ``sel`` and whether any source is a subquery."""
    tables: list[exp.Table] = []
    has_subquery = False
    roots: list[exp.Expression] = []
    from_clause = sel.args.get("from_") or sel.args.get("from")
    if isinstance(from_clause, exp.Expression):
        roots.append(from_clause.this)
    for join in sel.args.get("joins") or ():
        if isinstance(join, exp.Join) and isinstance(join.this, exp.Expression):
            roots.append(join.this)
    for src in roots:
        if isinstance(src, exp.Table):
            tables.append(src)
        elif isinstance(src, exp.Subquery):
            has_subquery = True
        else:
            has_subquery = True
    return tables, has_subquery


def _in_clause(node: exp.Expression, clause_node: exp.Expression | list[Any] | None) -> bool:
    if clause_node is None:
        return False
    cur: Any = node
    targets = clause_node if isinstance(clause_node, list) else [clause_node]
    while cur is not None:
        if any(cur is t for t in targets):
            return True
        cur = cur.parent
    return False


def _validate_unqualified_columns(
    stmt: exp.Expression,
    known_tables: dict[str, set[str]],
    cte_names: set[str],
    system_aliases: set[str],
    snapshot_id: str,
) -> str | None:
    """Validate unqualified column names against each ``SELECT`` scope's snapshot tables.

    Skips derived/CTE/system scopes and output aliases used in ``GROUP BY``,
    ``HAVING``, ``ORDER BY``, or ``QUALIFY``. Supports correlated outer scopes.
    """
    scope_cols: dict[int, set[str]] = {}
    scope_labels: dict[int, str] = {}
    scope_skip: set[int] = set()

    for sel in stmt.find_all(exp.Select):
        direct_tables, has_subquery = _direct_select_sources(sel)
        if has_subquery or not direct_tables:
            # Validate simple single-derived-table columns (e.g. SELECT x FROM (SELECT id FROM t))
            from_clause = sel.args.get("from_") or sel.args.get("from")
            joins = sel.args.get("joins") or ()
            if (
                isinstance(from_clause, exp.Expression)
                and isinstance(from_clause.this, exp.Subquery)
                and not joins
            ):
                inner = from_clause.this.this
                if isinstance(inner, exp.Select):
                    inner_cols: set[str] = set()
                    has_star = False
                    for expr in inner.expressions:
                        if isinstance(expr, exp.Star) or (
                            isinstance(expr, exp.Column) and expr.is_star
                        ):
                            has_star = True
                            break
                        if isinstance(expr, exp.Alias) and expr.alias:
                            inner_cols.add(expr.alias.lower())
                        elif isinstance(expr, exp.Column) and expr.name:
                            inner_cols.add(expr.name.lower())
                    if not has_star and inner_cols:
                        scope_cols[id(sel)] = inner_cols
                        scope_labels[id(sel)] = "(subquery)"
                        continue
            scope_skip.add(id(sel))
            continue
        valid_tbl_names: list[str] = []
        skip_sel = False
        for tbl in direct_tables:
            tn = (tbl.name or "").lower()
            ts = (tbl.db or "").lower()
            al = (tbl.alias_or_name or tn).lower()
            if (
                not tn
                or tn in cte_names
                or al in system_aliases
                or ts in _SAFE_SYSTEM_SCHEMAS
                or tn in _SAFE_SQLITE_CATALOG_TABLES
                or tn not in known_tables
            ):
                skip_sel = True
                break
            valid_tbl_names.append(tn)
        if skip_sel or not valid_tbl_names:
            scope_skip.add(id(sel))
            continue
        cols: set[str] = set()
        for tn in valid_tbl_names:
            cols.update(known_tables[tn])
        scope_cols[id(sel)] = cols
        scope_labels[id(sel)] = ", ".join(sorted(set(valid_tbl_names)))

    for col in stmt.find_all(exp.Column):
        if col.table:
            continue
        col_name = (col.name or "").lower()
        if not col_name or col_name == "*":
            continue
        parent_sel = col.parent_select
        if parent_sel is None or id(parent_sel) in scope_skip:
            continue
        # Output alias references are valid in GROUP BY / HAVING / ORDER BY / QUALIFY
        select_aliases = {
            e.alias.lower()
            for e in parent_sel.expressions
            if isinstance(e, exp.Alias) and e.alias
        }
        if col_name in select_aliases and any(
            _in_clause(col, parent_sel.args.get(k)) for k in ("group", "having", "order", "qualify")
        ):
            continue
        # Allowed if present in this scope OR any enclosing correlated scope
        allowed = set(scope_cols[id(parent_sel)])
        outer: Any = parent_sel.parent
        while outer is not None:
            if isinstance(outer, exp.Select) and id(outer) in scope_cols:
                allowed.update(scope_cols[id(outer)])
            outer = outer.parent
        if col_name not in allowed:
            label = scope_labels[id(parent_sel)]
            return (
                f"Column '{col.name}' does not exist in table '{label}' "
                f"of snapshot {snapshot_id}."
            )
    return None


def validate_read_only_sql(
    sql: str,
    snapshot: CatalogSnapshot,
    *,
    dialect: str = "sqlite",
    max_rows: int = 200,
    sql_policy: ProjectSQLPolicy | None = None,
) -> SQLValidationResult:
    """Validate SQL strictly via SQLGlot AST against a pinned ``CatalogSnapshot``.

    Guarantees:
      1. Exactly one SQL statement.
      2. Read-only root node (``SELECT`` or ``UNION`` / set op, CTEs allowed).
      3. Zero DDL/DML/command nodes anywhere in the AST (even inside CTEs).
      4. Zero dangerous filesystem/sleep/exec functions.
      5. All referenced tables and columns (qualified & unqualified) exist in ``snapshot``.
      6. Caps explicit ``LIMIT`` clauses at ``max_rows`` without injecting limits into unbounded queries
         (row fetching is bounded separately by ``fetchmany(max_rows)`` in the executor).
    """
    raw = (sql or "").strip()
    if not raw:
        return SQLValidationResult(valid=False, reasons=("SQL query is empty.",))

    if _MYSQL_CONDITIONAL_COMMENT_RE.search(raw):
        return SQLValidationResult(
            valid=False,
            reasons=("Forbidden MySQL version-conditional comment (/*!...*/) detected.",),
        )

    sg_dialect = _DIALECT_MAP.get(dialect.lower(), "sqlite")
    checks: list[str] = []

    try:
        parsed_list = [p for p in sqlglot.parse(raw, read=sg_dialect) if p is not None]
    except Exception as exc:
        return SQLValidationResult(valid=False, reasons=(f"SQL AST parse error: {exc}",))

    if len(parsed_list) != 1:
        return SQLValidationResult(
            valid=False,
            reasons=(f"Exactly one SQL statement is allowed (got {len(parsed_list)}).",),
        )
    stmt = parsed_list[0]
    checks.append("single_statement")

    # Root must be SELECT / UNION / Intersect / Except
    if not isinstance(stmt, (exp.Select, exp.Union, exp.Intersect, exp.Except)):
        return SQLValidationResult(
            valid=False,
            reasons=(f"Only read-only SELECT queries are permitted (got {type(stmt).__name__}).",),
        )
    checks.append("read_only_root")

    # Block forbidden DDL/DML nodes anywhere in AST (e.g. inside CTEs)
    for forbidden in _FORBIDDEN_EXPRESSIONS:
        hit = stmt.find(forbidden)
        if hit is not None:
            return SQLValidationResult(
                valid=False,
                reasons=(f"Forbidden SQL operation detected: {type(hit).__name__}.",),
            )
    checks.append("no_ddl_dml_nodes")

    # Block recursive CTEs (prevents unbounded CPU/memory loops)
    for with_node in stmt.find_all(exp.With):
        if with_node.args.get("recursive"):
            return SQLValidationResult(
                valid=False,
                reasons=("Forbidden recursive CTE detected (potential DoS).",),
            )

    # Block dangerous functions AND enforce strict per-dialect safe-function allow-list
    allowed_funcs = _SAFE_FUNCTIONS_BY_DIALECT.get(sg_dialect, _SAFE_FUNCTIONS_COMMON)
    for fn in stmt.find_all(exp.Func):
        fn_name_attr = str(getattr(fn, "name", "") or "").lower()
        fn_sql_name = str(fn.sql_name() or "").lower()
        fn_names = {n for n in (fn_name_attr, fn_sql_name) if n}
        hit_names = fn_names & _DANGEROUS_FUNCTIONS
        if hit_names:
            blocked = sorted(hit_names)[0]
            return SQLValidationResult(
                valid=False,
                reasons=(f"Forbidden function call detected: {blocked}().",),
            )
        for nm in fn_names:
            if nm.startswith("pragma_"):
                return SQLValidationResult(
                    valid=False,
                    reasons=(f"Forbidden pragma function call detected: {nm}().",),
                )
        if isinstance(fn, exp.Anonymous):
            anon_name = fn_name_attr or fn_sql_name
            if anon_name and anon_name not in allowed_funcs:
                return SQLValidationResult(
                    valid=False,
                    reasons=(
                        f"Function '{anon_name}()' is not in the {sg_dialect} read-only allow-list.",
                    ),
                )
        elif fn_sql_name and fn_sql_name not in allowed_funcs and fn_name_attr not in allowed_funcs:
            # Permit SQLGlot typed helper nodes whose class represents safe standard operators
            cls_name = type(fn).__name__.lower()
            if cls_name not in allowed_funcs and not isinstance(fn, exp.Binary):
                return SQLValidationResult(
                    valid=False,
                    reasons=(
                        f"Function '{fn_sql_name or cls_name}()' is not in the {sg_dialect} read-only allow-list.",
                    ),
                )
    checks.append("no_dangerous_functions")
    checks.append("function_allowlist_passed")

    # Block table-valued function calls used directly as FROM/JOIN sources (e.g. dblink, OPENROWSET, pragma_table_info)
    for sel in stmt.find_all(exp.Select):
        sources: list[exp.Expression] = []
        fc = sel.args.get("from_") or sel.args.get("from")
        if isinstance(fc, exp.Expression) and isinstance(fc.this, exp.Expression):
            sources.append(fc.this)
        for join in sel.args.get("joins") or ():
            if isinstance(join, exp.Join) and isinstance(join.this, exp.Expression):
                sources.append(join.this)
        for src in sources:
            if isinstance(src, exp.Table) and isinstance(src.this, (exp.Func, exp.Anonymous)):
                tvf_name = str(getattr(src.this, "name", "") or src.this.sql_name() or "function").lower()
                if tvf_name in _DANGEROUS_FUNCTIONS or tvf_name.startswith("pragma_"):
                    return SQLValidationResult(
                        valid=False,
                        reasons=(f"Forbidden table-valued function detected: {tvf_name}().",),
                    )
            elif isinstance(src, (exp.Func, exp.Anonymous)):
                tvf_name = str(getattr(src, "name", "") or src.sql_name() or "function").lower()
                if tvf_name in _DANGEROUS_FUNCTIONS or tvf_name.startswith("pragma_"):
                    return SQLValidationResult(
                        valid=False,
                        reasons=(f"Forbidden table-valued function detected: {tvf_name}().",),
                    )

    # Build snapshot lookup (skip internal sqlite_master / information_schema if explicitly queried)
    known_tables: dict[str, set[str]] = {}
    table_schemas: dict[str, str] = {}
    for obj in snapshot.objects:
        known_tables[obj.name.lower()] = {c.name.lower() for c in obj.columns}
        table_schemas[obj.name.lower()] = (obj.schema_name or "").lower()

    allow_system_catalogs = (
        bool(sql_policy.allow_system_catalogs) if sql_policy is not None else True
    )
    if sql_policy is not None and not sql_policy.allowed_tables:
        return SQLValidationResult(
            valid=False,
            reasons=("Project policy denies all tables (allowlist is empty).",),
        )

    cte_names = {cte.alias_or_name.lower() for cte in stmt.find_all(exp.CTE) if cte.alias_or_name}
    referenced: set[str] = set()
    alias_to_table: dict[str, str] = {}
    alias_to_schema: dict[str, str] = {}
    system_aliases: set[str] = set()

    for tbl in stmt.find_all(exp.Table):
        tname = (tbl.name or "").lower()
        tschema = (tbl.db or "").lower()
        if not tname or tname in cte_names:
            continue
        if (tname.startswith("_udb_") or tschema == "udb_meta") and (
            sql_policy is None or not sql_policy.is_table_allowed(tname, tschema)
        ):
            # Allow _udb_* ONLY when explicitly permitted by the project's SQL allowlist.
            # Otherwise remain strictly forbidden (fail-closed for security).
            return SQLValidationResult(
                valid=False,
                reasons=(
                    f"Access to internal UDIP metadata table '{tbl.sql()}' is strictly forbidden.",
                ),
            )
        # Allow safe read-only system metadata views only when permitted
        is_sys_sqlite = tname in _SAFE_SQLITE_CATALOG_TABLES
        is_sys_info = (
            (tschema in _SAFE_SYSTEM_SCHEMAS and tname in _SAFE_INFORMATION_SCHEMA_TABLES)
            or (tschema == "" and tname == "information_schema")
        )
        if is_sys_sqlite or is_sys_info:
            if not allow_system_catalogs:
                return SQLValidationResult(
                    valid=False,
                    reasons=(
                        f"Access to system catalog '{tbl.sql()}' is forbidden by project policy.",
                    ),
                )
            if is_sys_sqlite:
                referenced.add(tname)
            elif tschema:
                referenced.add(f"{tschema}.{tname}")
            else:
                referenced.add(tname)
            system_aliases.add((tbl.alias_or_name or tname).lower())
            continue
        if tname not in known_tables:
            return SQLValidationResult(
                valid=False,
                reasons=(f"Table '{tbl.sql()}' does not exist in pinned snapshot {snapshot.id}.",),
            )
        eff_schema = tschema or table_schemas.get(tname, "")
        if sql_policy is not None and not sql_policy.is_table_allowed(tname, eff_schema):
            return SQLValidationResult(
                valid=False,
                reasons=(
                    f"Table '{tbl.sql()}' is not permitted by project policy.",
                ),
            )
        referenced.add(tname)
        alias = (tbl.alias_or_name or tname).lower()
        alias_to_table[alias] = tname
        alias_to_schema[alias] = eff_schema

    checks.append("tables_verified_in_snapshot")
    if sql_policy is not None:
        checks.append("project_table_allowlist_passed")

    # Verify qualified columns belong to their resolved snapshot table
    for col in stmt.find_all(exp.Column):
        tbl_ref = (col.table or "").lower()
        col_name = (col.name or "").lower()
        if not tbl_ref or not col_name or col_name == "*" or tbl_ref in system_aliases:
            continue
        real_tbl = alias_to_table.get(tbl_ref)
        if real_tbl and real_tbl in known_tables and col_name not in known_tables[real_tbl]:
            return SQLValidationResult(
                valid=False,
                reasons=(
                    f"Column '{col.table}.{col.name}' does not exist in table '{real_tbl}' "
                    f"of snapshot {snapshot.id}.",
                ),
            )
        if sql_policy is not None and real_tbl:
            blocked_cols = sql_policy.blocked_columns_for(real_tbl, alias_to_schema.get(tbl_ref, ""))
            if col_name in blocked_cols:
                return SQLValidationResult(
                    valid=False,
                    reasons=(
                        f"Column '{col.table}.{col.name}' is blocked by project policy.",
                    ),
                )
    unqual_err = _validate_unqualified_columns(
        stmt, known_tables, cte_names, system_aliases, snapshot.id
    )
    if unqual_err is not None:
        return SQLValidationResult(valid=False, reasons=(unqual_err,))
    checks.append("columns_verified_in_snapshot")

    # Enforce project column-level blocks on unqualified columns & wildcard SELECT *
    if sql_policy is not None:
        for sel in stmt.find_all(exp.Select):
            direct_tables, has_subq = _direct_select_sources(sel)
            # Check blocked unqualified columns in this SELECT scope
            scope_blocked: set[str] = set()
            scope_tbl_has_blocked = False
            for tbl in direct_tables:
                tn = (tbl.name or "").lower()
                if not tn or tn in cte_names:
                    continue
                eff_s = (tbl.db or "").lower() or table_schemas.get(tn, "")
                bcols = sql_policy.blocked_columns_for(tn, eff_s)
                if bcols:
                    scope_tbl_has_blocked = True
                    scope_blocked.update(bcols)
            if scope_tbl_has_blocked:
                for proj in sel.expressions:
                    if isinstance(proj, exp.Star):
                        return SQLValidationResult(
                            valid=False,
                            reasons=(
                                "SELECT * is forbidden when a referenced table has blocked columns; select allowed columns explicitly.",
                            ),
                        )
                    if isinstance(proj, exp.Column) and proj.is_star:
                        ref_al = (proj.table or "").lower()
                        real_t = alias_to_table.get(ref_al, ref_al)
                        if sql_policy.has_blocked_columns(real_t, alias_to_schema.get(ref_al, "")):
                            return SQLValidationResult(
                                valid=False,
                                reasons=(
                                    f"Wildcard '{proj.sql()}' is forbidden on table '{real_t}' because it has blocked columns.",
                                ),
                            )
            if scope_blocked:
                for col in sel.find_all(exp.Column):
                    if col.parent_select is not sel or col.table:
                        continue
                    cn = (col.name or "").lower()
                    if cn in scope_blocked:
                        return SQLValidationResult(
                            valid=False,
                            reasons=(
                                f"Column '{col.name}' is blocked by project policy.",
                            ),
                        )
        checks.append("project_column_policy_passed")

    # Preserve AI-generated SQL without injecting LIMIT when none was written;
    # only cap explicit LIMIT/TOP clauses that exceed max_rows.
    limit_applied: int | None = None
    if isinstance(stmt, exp.Select):
        existing_limit = stmt.args.get("limit")
        if existing_limit is not None and isinstance(existing_limit.expression, exp.Literal):
            try:
                requested = int(existing_limit.expression.this)
                if requested > max_rows:
                    limit_applied = max_rows
                    stmt = stmt.limit(limit_applied)
                else:
                    limit_applied = max(1, requested)
            except ValueError:
                limit_applied = max_rows
                stmt = stmt.limit(limit_applied)
    checks.append(f"limit_capped_{limit_applied}" if limit_applied is not None else "no_limit_injected")

    return SQLValidationResult(
        valid=True,
        normalized_sql=stmt.sql(dialect=sg_dialect),
        referenced_tables=tuple(sorted(referenced)),
        limit_applied=limit_applied,
        ast_checks=tuple(checks),
    )
