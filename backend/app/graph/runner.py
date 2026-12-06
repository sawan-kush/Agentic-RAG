"""Runs the graph and hands the pipeline's NDJSON events to the caller (main.py / voice.py), unchanged."""
from app.graph.builder import build_graph

_graph = None


def get_graph():
    """Compiled once per process (compiling is cheap, but there is no reason to repeat it per request)."""
    global _graph
    if _graph is None:
        _graph = build_graph()
    return _graph


async def run_graph(query: str, user_id: str, history: list[dict] | None = None, use_cache: bool = True):
    """Async generator of pipeline events (trace, token, replace, verified, artifacts, done).

    The graph's nodes push these events through LangGraph's custom stream, so tokens reach the browser while a node is
    still running. If the caller stops reading (the user closed the tab), the run is cancelled with it."""
    stream = get_graph().astream(
        {"query": query, "user_id": user_id, "history": history or [], "use_cache": use_cache},
        stream_mode="custom",
    )
    try:
        async for event in stream:
            yield event
    finally:
        await stream.aclose()