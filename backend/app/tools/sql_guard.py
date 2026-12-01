"""Validates model-written SQL before it gets anywhere near the database.

The model's text is PARSED (sqlglot, PostgreSQL dialect), checked against an allow-list, and then re-generated from the
parsed tree. The string that is finally executed is that canonical form, never the model's original text, so comments,
odd spacing and parser-differential tricks cannot smuggle anything through.

Rules (anything else is rejected with a short reason that is also shown to the model so it can repair its query):
  * exactly ONE statement, and it must be a SELECT (a WITH ... SELECT or a UNION of SELECTs also counts)
  * no INSERT/UPDATE/DELETE/DDL/COPY/SET/transactions, no SELECT ... INTO, no FOR UPDATE, no parameters
  * only allow-listed tables of the public schema (CTE names are fine); no pg_catalog / information_schema
  * functions: parser-known standard functions are fine; unknown ones must be on ALLOWED_FUNCTIONS (so pg_sleep,
    set_config, pg_read_file, dblink, lo_import, ... are all refused)
  * a row limit is always enforced

This is the FIRST of three layers. The database function (supabase/tools.sql) is the second: it runs the query as a
SELECT-only role under row-level security for the calling user. The statement timeout is the third.
"""
from dataclasses import dataclass
from sqlglot import exp, parse
from sqlglot.errors import SqlglotError

MAX_SQL_CHARS = 4000
MAX_TABLE_REFS = 8
MAX_JOINS = 6


class SQLRejected(ValueError):
    """The query is not allowed. The message is safe to show to the user and to the model."""


_STATEMENT_TYPES = ("Insert", "Update", "Delete", "Merge", "Create", "Drop", "Alter", "Command", "Copy", "Set", "Use",
                    "Transaction", "Commit", "Rollback", "TruncateTable", "Grant", "Revoke", "Declare", "Execute",
                    "Pragma", "Describe", "Show", "Analyze", "Attach", "Detach", "Install", "Kill", "LoadData",
                    "Refresh", "Comment", "Cache", "Uncache", "Summarize", "Into", "Lock", "Placeholder", "Parameter")
FORBIDDEN_NODES = tuple(getattr(exp, n) for n in _STATEMENT_TYPES if hasattr(exp, n))
_SET_OPS = tuple(getattr(exp, n) for n in ("Union", "Intersect", "Except", "SetOperation") if hasattr(exp, n))

# Functions the parser does not model itself (it returns them as "anonymous"). Everything not listed here is refused.
ALLOWED_FUNCTIONS = frozenset({
    "now", "age", "date_part", "char_length", "btrim", "split_part", "initcap", "starts_with", "to_timestamp", "to_date",
    "make_date", "justify_days", "trunc", "jsonb_array_length", "json_array_length", "jsonb_extract_path_text",
    "json_extract_path_text", "array_length", "cardinality", "bool_and", "bool_or", "every", "stddev", "stddev_pop",
    "stddev_samp", "variance", "var_pop", "var_samp", "corr", "regr_slope", "regr_intercept", "sign", "pg_size_pretty",
    "width_bucket", "mode", "div", "log10", "cbrt", "isfinite", "date_bin", "to_number",
    "string_to_array", "array_to_string", "array_agg", "string_agg", "unnest", "generate_series", "regexp_match",
    "regexp_matches", "regexp_split_to_array", "translate", "repeat", "reverse", "lpad", "rpad",
})


@dataclass
class Validated:
    sql: str            # canonical SQL to execute (this is what is sent to the database)
    tables: list[str]   # allow-listed tables it reads
    limit: int          # rows the database will return at most (+1 is fetched to detect truncation)


def _is_set_op(node) -> bool:
    return isinstance(node, _SET_OPS)


def validate_select(sql: str, allowed_tables: set[str] | list[str], max_rows: int) -> Validated:
    allowed = {t.lower() for t in allowed_tables}
    text = (sql or "").strip()
    if not text:
        raise SQLRejected("The query is empty.")
    if len(text) > MAX_SQL_CHARS:
        raise SQLRejected(f"The query is longer than {MAX_SQL_CHARS} characters.")
    if "\x00" in text:
        raise SQLRejected("The query contains invalid characters.")

    try:
        statements = [s for s in parse(text, read="postgres") if s is not None]
    except SqlglotError:
        raise SQLRejected("The query could not be parsed as PostgreSQL.")
    if len(statements) != 1:
        raise SQLRejected("Only one SQL statement is allowed.")
    stmt = statements[0]
    if not (isinstance(stmt, exp.Select) or _is_set_op(stmt)):
        raise SQLRejected("Only SELECT queries are allowed.")

    cte_names = {c.alias.lower() for c in stmt.find_all(exp.CTE) if c.alias}
    tables: set[str] = set()
    table_refs = joins = 0

    for node in stmt.walk():
        if isinstance(node, FORBIDDEN_NODES):
            raise SQLRejected(f"{type(node).__name__.upper()} is not allowed. Only plain SELECT queries can run.")
        if isinstance(node, exp.Join):
            joins += 1
        if isinstance(node, exp.Anonymous) and node.name.lower() not in ALLOWED_FUNCTIONS:
            raise SQLRejected(f"The function {node.name}() is not allowed.")
        if isinstance(node, exp.Table):
            table_refs += 1
            if not isinstance(node.this, exp.Identifier):
                if isinstance(node.this, exp.Func):  # a table-valued function such as generate_series(): judged as a function above
                    continue
                raise SQLRejected("This kind of table reference is not allowed.")
            if node.args.get("catalog") is not None:
                raise SQLRejected("Cross-database references are not allowed.")
            schema = node.args.get("db")
            name = node.this.name if node.this.quoted else node.this.name.lower()  # quoted names are case-sensitive in Postgres
            if schema is None and name in cte_names:
                continue
            if schema is not None and schema.name.lower() != "public":
                raise SQLRejected(f"Schema {schema.name} is not available. Use the tables listed in the schema.")
            if name not in allowed:
                raise SQLRejected(f"Table {name} is not available. Use only: {', '.join(sorted(allowed))}.")
            tables.add(name)

    if table_refs > MAX_TABLE_REFS or joins > MAX_JOINS:
        raise SQLRejected("The query is too complex (too many tables or joins). Simplify it.")

    # Row limit: keep the model's own LIMIT when it is small enough, otherwise cap it. One extra row is fetched
    # so the caller can tell the user that the result was cut.
    limit = stmt.args.get("limit")
    own = None
    if isinstance(limit, exp.Limit) and isinstance(limit.expression, exp.Literal) and limit.expression.is_int:
        own = int(limit.expression.name)
    if own is None or own > max_rows:
        stmt = stmt.limit(max_rows + 1)

    canonical = stmt.sql(dialect="postgres", comments=False)
    again = [s for s in parse(canonical, read="postgres") if s is not None]  # round trip: what we run must parse to ONE select
    if len(again) != 1 or not (isinstance(again[0], exp.Select) or _is_set_op(again[0])):
        raise SQLRejected("The query could not be normalised safely.")
    return Validated(sql=canonical, tables=sorted(tables), limit=max_rows)