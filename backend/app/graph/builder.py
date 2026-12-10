"""Wires the nodes into the Cognix graph. The conditional edges below ARE the routing rules.

  START -> prepare_input -> cache_lookup --hit--> finalize
                                 | miss
                                 v
                            route_query --+-- (tools chosen, account not allowed for SQL) --> sql_denied --> finalize
                                          +-- (tools chosen) --> tool_vector | tool_database | tool_web | tool_scrape  (parallel)
                                          |                       --> join_tools --> [tool_python] --> tool_generate --> finalize
                                          +-- direct --> direct_answer --(needs live data)--> tool_web ...  /  --> finalize
                                          +-- sql ----> metadata_sql --> finalize
                                          +-- vector --> rewrite_query -> retrieve_docs -> generate_answer
                                                              general / "not found" --> finalize
                                                              otherwise --> verify_answer --ungrounded, first try--> widen_search -> retrieve_docs
                                                                                           --> finalize
  finalize (stores the answer in Redis if it may be cached, then sends `done`) -> END
"""
from langgraph.graph import StateGraph, START, END

from app.graph import nodes as N
from app.graph.state import CognixState, InputState, OutputState
from app.tools import settings as tool_settings, routing as tool_routing

STAGE_ONE_NODES = [f"tool_{n}" for n in tool_routing.STAGE_ONE]


# ------------------------------------------------------------------ routing rules (pure functions of the state)
def after_cache(state: CognixState) -> str:
    return "finalize" if state.get("cache_hit") else "route_query"


def after_route(state: CognixState):
    tools = state.get("tools")
    if tools:
        # Authorization is checked BEFORE any tool runs, so a denied account triggers no schema lookup or SQL.
        if "database" in tools and not tool_settings.sql_user_allowed(state["user_id"]):
            return "sql_denied"
        return stage_one_targets(tools)
    route = state["route"]["route"]
    if route == "direct":
        return "direct_answer"
    if route == "sql":
        return "metadata_sql"
    return "rewrite_query"  # "vector" (and anything unexpected): documents are searched first


def stage_one_targets(tools: list[str]) -> list[str]:
    """Independent tools run in parallel; a python-only plan skips straight to the sandbox."""
    targets = [f"tool_{n}" for n in tool_routing.STAGE_ONE if n in tools]
    return targets or ["tool_python"]


def after_direct(state: CognixState) -> str:
    return "tool_web" if state.get("need_web") else "finalize"


def after_generate(state: CognixState) -> str:
    if state.get("need_web"):  # web fallback: no document and no model knowledge: search the web, then write the answer
        return "tool_web"
    return "finalize" if state.get("general") or state.get("skip_verify") else "verify_answer"

def after_verify(state: CognixState) -> str:
    return "widen_search" if state.get("retry") else "finalize"


def after_join(state: CognixState) -> str:
    return "tool_python" if "python" in (state.get("tools") or []) else "tool_generate"


def build_graph():
    """Compiles the graph WITHOUT a checkpointer: conversation history already lives in Supabase and is passed in, so
    production keeps no second copy of user content. (`langgraph dev` / Studio adds its own in-memory persistence.)"""
    g = StateGraph(CognixState, input_schema=InputState, output_schema=OutputState)

    for name, fn in [
        ("prepare_input", N.prepare_input), ("cache_lookup", N.cache_lookup), ("route_query", N.route_query),
        ("sql_denied", N.sql_denied), ("direct_answer", N.direct_answer), ("metadata_sql", N.metadata_sql),
        ("rewrite_query", N.rewrite_query), ("retrieve_docs", N.retrieve_docs), ("generate_answer", N.generate_answer),
        ("verify_answer", N.verify_answer), ("widen_search", N.widen_search),
        ("tool_vector", N.tool_vector), ("tool_database", N.tool_database), ("tool_web", N.tool_web),
        ("tool_scrape", N.tool_scrape), ("join_tools", N.join_tools), ("tool_python", N.tool_python),
        ("tool_generate", N.tool_generate), ("finalize", N.finalize),
    ]:
        g.add_node(name, fn)

    g.add_edge(START, "prepare_input")
    g.add_edge("prepare_input", "cache_lookup")
    g.add_conditional_edges("cache_lookup", after_cache, ["finalize", "route_query"])
    g.add_conditional_edges("route_query", after_route,
                            ["sql_denied", "direct_answer", "metadata_sql", "rewrite_query", "tool_python", *STAGE_ONE_NODES])
    g.add_conditional_edges("direct_answer", after_direct, ["tool_web", "finalize"])

    g.add_edge("metadata_sql", "finalize")
    g.add_edge("sql_denied", "finalize")

    g.add_edge("rewrite_query", "retrieve_docs")
    g.add_edge("retrieve_docs", "generate_answer")
    g.add_conditional_edges("generate_answer", after_generate, ["verify_answer", "finalize", "tool_web"])
    g.add_conditional_edges("verify_answer", after_verify, ["widen_search", "finalize"])
    g.add_edge("widen_search", "retrieve_docs")

    for node in STAGE_ONE_NODES:
        g.add_edge(node, "join_tools")
    g.add_conditional_edges("join_tools", after_join, ["tool_python", "tool_generate"])
    g.add_edge("tool_python", "tool_generate")
    g.add_edge("tool_generate", "finalize")

    g.add_edge("finalize", END)
    return g.compile(name="cognix")