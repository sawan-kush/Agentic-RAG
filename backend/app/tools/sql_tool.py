"""Text-to-SQL on the existing Supabase Postgres.

Flow (runs ONLY when the router picked "database"):
  1. schema   the allow-listed tables and the columns the read-only role may see (one RPC, then cached in memory
              and in Redis, so normally no database call happens here at all)
  2. write    one LLM call turns the question into a SELECT (cached by prompt, so a repeated question costs nothing)
  3. check    sql_guard parses it and rebuilds it. Rejected? the model gets the reason and ONE more try
  4. run      the RPC `rag_run_select` executes it as a SELECT-only role, scoped to this user by row-level security

Authorization (UUID allow-list, SQL_TOOL_ALLOWED_USER_IDS) is checked on the server in THREE places, so no code path can skip it:
the graph before the tool is chosen (graph/builder.py), when the tool starts (gather_database), and immediately before every
query is sent to the database (run_select). An unauthorized account never triggers a schema lookup, an LLM call or a query.
"""
import asyncio, json, re, time
from datetime import date
from app import cache
from app.agents.router import ask_json, format_history
from app.config import supabase
from app.tools import settings as S
from app.tools.common import ToolResult, clip, step
from app.tools.sql_guard import SQLRejected, validate_select

class AccessDenied(PermissionError):
    """The account is not on the SQL allow-list. Never retried, never repaired, never shown to the model."""


MAX_REPAIRS = 1
CONTEXT_CHARS = 8000
CELL_CHARS = 300

_schema_memo: tuple[float, list[dict]] | None = None


async def _rpc(name: str, params: dict):
    return await asyncio.to_thread(
        lambda: supabase.rpc(name, params).execute().data
    )


async def load_schema() -> list[dict]:
    """Return allow-listed tables and columns visible to rag_reader."""
    global _schema_memo

    now = time.monotonic()

    if _schema_memo and now - _schema_memo[0] < S.SQL_SCHEMA_TTL:
        return _schema_memo[1]

    key = cache.key(
        "sqlschema",
        cache.digest(",".join(sorted(S.SQL_ALLOWED_TABLES))),
    )

    schema = await cache.aget_json(key) if S.SQL_SCHEMA_TTL else None

    if not isinstance(schema, list):
        rows = await _rpc(
            "rag_get_schema",
            {"p_tables": sorted(S.SQL_ALLOWED_TABLES)},
        ) or []

        by_table: dict[str, dict] = {}

        for row in rows:
            table = by_table.setdefault(
                row["table_name"],
                {
                    "table": row["table_name"],
                    "columns": [],
                    "rls": bool(row["rls_enabled"]),
                    "comment": row.get("table_comment") or "",
                },
            )

            table["columns"].append({
                "name": row["column_name"],
                "type": row["data_type"],
                "comment": row.get("column_comment") or "",
            })

        schema = list(by_table.values())

        hidden = [
            table["table"]
            for table in schema
            if not table["rls"] and not S.SQL_ALLOW_NON_RLS
        ]

        if hidden:
            print(
                "[sql] hiding tables without row-level security: "
                + ", ".join(hidden)
            )

        schema = [
            table
            for table in schema
            if table["rls"] or S.SQL_ALLOW_NON_RLS
        ]

        if S.SQL_SCHEMA_TTL and schema:
            await cache.aset_json(key, schema, S.SQL_SCHEMA_TTL)

    _schema_memo = (now, schema)
    return schema


def schema_text(schema: list[dict]) -> str:
    """One line per table (name and typed columns), followed by the descriptions written with COMMENT ON, if there are any."""
    lines = []
    for table in schema:
        cols = ", ".join(f"{c['name']} {c['type']}" for c in table["columns"])
        lines.append(f"{table['table']}({cols})")
        if table.get("comment"):
            lines.append(f"  note: {clip(table['comment'], 400)}")
        for c in table["columns"]:
            if c.get("comment"):
                lines.append(f"  {c['name']}: {clip(c['comment'], 200)}")
    return "\n".join(lines)


def sql_prompt(
    query: str,
    history: list[dict] | None,
    schema: list[dict],
    problem: str = "",
    previous: str = "",
) -> str:
    convo = format_history(history)

    retry = (
        f"\nYour previous query was:\n{previous}\n"
        f"It failed: {problem}\nWrite a corrected query.\n"
        if problem else ""
    )

    return (
        "You write ONE PostgreSQL SELECT query that answers the user's question.\n"
        "Tables you may use (and only these tables and columns):\n"
        f"{schema_text(schema)}\n\n"
        "Rules:\n"
        "- A single read-only SELECT (or WITH ... SELECT). Never INSERT/UPDATE/DELETE/DDL.\n"
        "- The database already decides which rows you may see: do not add filters for access control (no user_id filters).\n"
        "- Relative dates: \'last month\' = the previous CALENDAR month (from date_trunc(\'month\', current_date) minus one month, up to but "
        "not including the first day of this month), \'this month\' / \'this year\' = from the start of that period until today, "
        "\'last 7 days\' = the 7 days up to today. Use the dates above, never the last 30 days for \'month\'.\n"
        "- Use the table notes (\'note:\' lines) for what words mean, e.g. which table is the sales record. Money is in the currency they state.\n"
        "- Use plain standard functions (count, sum, avg, min, max, date_trunc, lower, coalesce, ...).\n"
        f"- Add a LIMIT of at most {S.SQL_MAX_ROWS} unless the query is a single aggregate row.\n"
        f"- Today is {date.today().isoformat()}.\n"
        f"{('Conversation so far (to understand follow-ups):' + chr(10) + convo + chr(10)) if convo else ''}"
        f"Question: {query}\n{retry}"
        'Return JSON only: {"sql": "<the query, or null if these tables cannot answer the question>", '
        '"reason": "<one short sentence>"}'
    )


def rows_context(sql: str, rows: list[dict], truncated: bool) -> str:
    cleaned = [
        {
            key: clip(value, CELL_CHARS) if isinstance(value, str) else value
            for key, value in row.items()
        }
        for row in rows
    ]

    body = json.dumps(
        cleaned,
        ensure_ascii=False,
        default=str,
        separators=(",", ":"),
    )

    note = f" (showing the first {len(rows)}; there are more)" if truncated else ""

    return (
        f"SQL that was run:\n{sql}\n\n"
        f"Result: {len(rows)} row(s){note}\n"
        f"{clip(body, CONTEXT_CHARS)}"
    )


async def run_select(user_id: str, sql: str, limit: int) -> list[dict]:
    # Last line of defence: the allow-list is checked again immediately before the database is touched, so even a future code
    # path that forgets the earlier checks cannot run a query for an unauthorized account.
    if not S.sql_user_allowed(user_id):
        raise AccessDenied(S.SQL_DENIED_MESSAGE)
    rows = await asyncio.wait_for(
        _rpc(
            "rag_run_select",
            {
                "p_user_id": user_id,
                "p_sql": sql,
                "p_max_rows": limit,
            },
        ),
        timeout=S.SQL_TIMEOUT_S,
    )

    return rows if isinstance(rows, list) else []


async def gather_database(
    query: str,
    user_id: str,
    history: list[dict] | None,
) -> ToolResult:

    started = time.perf_counter()

    # Defense in depth: deny before schema loading or SQL execution.
    if not S.sql_user_allowed(user_id):
        return ToolResult(
            "database",
            error=S.SQL_DENIED_MESSAGE,
            traces=[
                step("SQL access", "denied", started)
            ],
        )

    try:
        schema = await load_schema()

    except Exception as e:
        print(
            f"[sql] schema unavailable: "
            f"{type(e).__name__}: {e}"
        )

        return ToolResult(
            "database",
            error=(
                "The database tool is not set up yet "
                "(run supabase/tools.sql)."
            ),
            traces=[
                step("SQL query", "schema unavailable", started)
            ],
        )

    if not schema:
        return ToolResult(
            "database",
            error="No tables are available to query.",
            traces=[
                step("SQL query", "no tables available", started)
            ],
        )

    problem = ""
    previous = ""

    for attempt in range(MAX_REPAIRS + 1):

        try:
            plan = await ask_json(
                sql_prompt(
                    query,
                    history,
                    schema,
                    problem,
                    previous,
                )
            )

            sql = plan.get("sql") if isinstance(plan, dict) else None

        except Exception as e:
            print(
                f"[sql] could not write a query: "
                f"{type(e).__name__}: {e}"
            )

            return ToolResult(
                "database",
                error="I couldn't turn that into a database query.",
                traces=[
                    step("SQL query", "query generation failed", started)
                ],
            )

        if not sql:
            reason = (
                plan.get("reason")
                if isinstance(plan, dict) else ""
            ) or "the tables don't hold that information"

            return ToolResult(
                "database",
                error=f"The database can't answer this: {reason}",
                traces=[
                    step("SQL query", "not answerable from the tables", started)
                ],
            )

        try:
            ok = validate_select(
                sql,
                {table["table"] for table in schema},
                S.SQL_MAX_ROWS,
            )

            rows = await run_select(
                user_id,
                ok.sql,
                ok.limit + 1,
            )

        except AccessDenied:
            return ToolResult(
                "database",
                error=S.SQL_DENIED_MESSAGE,
                traces=[step("SQL access", "denied", started)],
            )

        except SQLRejected as e:
            problem = str(e)
            previous = sql
            continue

        except asyncio.TimeoutError:
            problem = (
                "it took too long to run; make it cheaper "
                "(fewer joins, add filters)"
            )
            previous = sql
            continue

        except Exception as e:
            problem = clip(
                re.sub(r"\s+", " ", str(e)),
                300,
            )
            previous = sql

            print(
                f"[sql] execution failed: "
                f"{type(e).__name__}: {problem}"
            )
            continue

        truncated = len(rows) > ok.limit
        rows = rows[:ok.limit]

        return ToolResult(
            "database",
            context=rows_context(ok.sql, rows, truncated),
            data=rows,
            ttl=S.TTL_DATABASE,
            sources=[
                {
                    "kind": "sql",
                    "fileName": (
                        f"Database: {', '.join(ok.tables) or 'query'}"
                    ),
                    "sql": ok.sql,
                }
            ],
            traces=[
                step(
                    "SQL query",
                    f"{len(rows)} rows · {clip(ok.sql, 160)}",
                    started,
                )
            ],
        )

    return ToolResult(
        "database",
        error=f"I couldn't run a safe query for that ({problem}).",
        traces=[
            step(
                "SQL query",
                f"rejected: {clip(problem, 120)}",
                started,
            )
        ],
    )