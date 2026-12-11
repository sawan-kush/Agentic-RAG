"""The one shared state every node reads and writes.

Everything in here is plain JSON-able data (dicts, lists, strings, numbers) on purpose: LangGraph Studio shows it as-is,
and nothing depends on pickling our dataclasses (Chunk / ToolResult are rebuilt from dicts inside the nodes).
"""
import operator
from typing import Annotated, Any, TypedDict


class InputState(TypedDict, total=False):
    """What a caller (FastAPI, voice, or the LangGraph Studio form) provides."""
    query: str
    user_id: str          # in production this is ALWAYS the id taken from the verified Supabase JWT, never user input
    history: list[dict]   # [{"role": "user"|"assistant", "text": "..."}]
    use_cache: bool       # False = skip the Redis answer cache (benchmarks, debugging)


class OutputState(TypedDict, total=False):
    """What Studio shows as the result of a run."""
    answer: str
    sources: list[dict]
    verified: dict | None
    route: dict
    errors: list[str]
    timings: list[dict]


class CognixState(InputState, OutputState, total=False):
    # derived input
    hist_text: str
    # cache
    cache_key: str | None
    cache_hit: bool
    # routing
    plan: dict                       # the router's decision, also the options the tools read (search_query, index, crawl)
    tools: list[str] | None          # optional tools chosen for this query (None = no tools)
    need_web: bool                   # the direct answer asked for live data
    # document route
    subs: list[str]                  # rewritten standalone search queries
    chunks: list[dict]               # retrieved chunks {text, doc_id, file_name, score}: the ones the answer is written from
    pool: list[dict]                 # the wider candidate list fetched once per question; the verifier retry widens `chunks` from it
    top_k: int
    attempt: int
    attempt_t0: float
    candidate: str                   # latest generated answer (the one being verified); `answer` is what the user sees
    general: bool                    # the documents had nothing relevant: answered from general knowledge
    skip_verify: bool
    retry: bool
    verification: dict | None        # {"grounded", "unsupported": [...], "failed"}
    # tool route
    tool_results: Annotated[list[dict], operator.add]   # parallel tool nodes each append one
    # bookkeeping
    meta: dict                       # cache hints from tool results {"ttl", "nocache"}
    used_sql: bool
    errors: Annotated[list[str], operator.add]
    timings: Annotated[list[dict], operator.add]         # [{"node", "ms"}] per node execution: the bottleneck view in Studio