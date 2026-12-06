"""Building blocks of the pipeline + the public entry point `run_pipeline`.

Since the LangGraph integration the ORCHESTRATION (which step runs next, retries, parallel tools, caching) lives in the
graph (app/graph/); this module keeps the reusable pieces the graph nodes call: routing decision, prompts, streaming
helpers, verifier wrapper, cache key. `run_pipeline` / `_run_pipeline` are thin wrappers that run the graph.

Yields events that main.py streams to the browser.

Event types (one JSON object per line):
  trace     {"agent","detail","ms"}      what each agent did (shown as the agent trace)
  token     {"text"}                     next piece of the answer (append it)
  replace   {"text"}                     overwrite the WHOLE answer text with this one
  verified  {"grounded","unsupported"}   result of the verifier (only for document answers)
  artifacts {"items"}                    files / charts made by the Python tool (shown right away)
  done      {"sources"}                  always the last event
(Events whose type starts with "_" are internal to the building blocks and never reach the browser.)
"""
import asyncio, json, re, time
from app import cache
from app.config import llm, supabase, MODEL_SALT
from app.agents.router import route_query, format_history, is_chitchat
from app.agents.retriever import retrieve
from app.agents.verifier import verify
from app.tools import settings as tool_settings, routing as tool_routing, orchestrator  # optional tools: all OFF unless enabled in .env

MAX_RETRIES = 1
RETRY_TOP_K = 12  # the verifier retry widens the search to this many chunks
ROUTES = {"direct", "sql", "vector"}


def trace(agent: str, detail: str, started: float) -> dict:
    return {"type": "trace", "agent": agent, "detail": detail, "ms": round((time.perf_counter() - started) * 1000)}


async def stream_llm(prompt: str, parts: list[str]):
    """Streams the LLM answer as token events and records the pieces in `parts`.
    (An async generator can't `return` a value, so the caller reads the full text from `parts`.)"""
    async for kind, piece in llm.astream(prompt):
        if kind == "reset":  # Gemini failed midway and Groq restarts: wipe the partial text
            parts.clear()
            yield {"type": "replace", "text": ""}
        else:
            parts.append(piece)
            yield {"type": "token", "text": piece}


async def safe_verify(answer: str, chunks) -> dict:
    """Never let a verifier hiccup (bad JSON, API error) destroy an answer the user already sees."""
    try:
        v = await verify(answer, chunks)
        return {"grounded": bool(v.get("grounded")), "unsupported": list(v.get("unsupported") or []), "failed": False}
    except Exception as e:
        print(f"[verifier] failed: {type(e).__name__}: {e}")
        return {"grounded": False, "unsupported": [], "failed": True}


GENERAL = "[[GENERAL]]"
GENERAL_NOTE = ""  # no user-facing "not found in your documents" message: the answer just reads naturally
NOT_FOUND = re.compile(r"(could not|couldn't|can ?not|can't) find", re.I)


async def stream_docs_first(prompt: str, parts: list[str], flag: dict):
    """Streams the answer. If the model's first words are the marker [[GENERAL]] (the documents don't cover the question),
    the marker is replaced by a short note and flag['general'] is set. Normal answers stream straight through; only a first
    chunk that might still turn into the marker is held back for a moment."""
    head, decided = "", False
    async for kind, piece in llm.astream(prompt):
        if kind == "reset":
            parts.clear(); head, decided = "", False; flag["general"] = False
            yield {"type": "replace", "text": ""}
            continue
        if decided:
            parts.append(piece)
            yield {"type": "token", "text": piece}
            continue
        head += piece
        probe = head.lstrip()
        if len(probe) < len(GENERAL) and GENERAL.startswith(probe):
            continue  # could still be the marker: wait for more
        decided = True
        if probe.startswith(GENERAL):
            flag["general"] = True
            text = GENERAL_NOTE + probe[len(GENERAL):].lstrip()
        else:
            text = head
        parts.append(text)
        yield {"type": "token", "text": text}
    if not decided and head:
        parts.append(head)
        yield {"type": "token", "text": head}


IMAGE_FILE = re.compile(r"\.(png|jpe?g|webp|heic|heif)$", re.I)
PHOTO_NOTE = ("Some context items are AI descriptions of the user's uploaded photos and images, written from what the picture "
              "shows. Treat them as the contents of the photo and answer questions about the photo from them (the scene, place, "
              "landmarks, objects, how people look, any text). Never name a real person from how they look: describe them instead. "
              "If a description doesn't say something, say you can't tell that from the photo.\n\n")


def answer_prompt(query: str, chunks, hist_text: str) -> str:
    ctx = "\n\n".join(f"[{i}] ({c.file_name}) {c.text}" for i, c in enumerate(chunks))
    convo = f"Conversation so far (only to understand the question):\n{hist_text}\n\n" if hist_text else ""
    photos = PHOTO_NOTE if any(IMAGE_FILE.search(c.file_name) for c in chunks) else ""  # only when an image is involved
    return (f"Answer from the context below whenever it covers the question, using only facts from it. "
            f"If the context does NOT contain the answer, begin your reply with exactly {GENERAL} and then answer the question "
            f"from your own knowledge instead. Never make up facts about the user's documents.\n\n"
            f"{photos}{convo}Context:\n{ctx}\n\nQuestion: {query}")


SQL_ANSWER_TTL = 300  # answers about the document list can mention dates ("today"), so keep them short-lived


async def answer_cache_key(query: str, user_id: str, history: list[dict]) -> str | None:
    """Same user + same question + same chat context + same document library + same models = same answer.
    Returns None when Redis can't be used (then nothing is looked up or stored)."""
    version = await cache.docs_version(user_id)  # changes on every upload / delete (see main.py)
    if version is None:
        return None
    convo = json.dumps([[m["role"], m["text"]] for m in history], ensure_ascii=False)
    # Include current SQL authorization in the key. If an account is removed from the allow-list,
    # it cannot receive a previously cached business-SQL answer.
    return cache.key("ans", cache.digest(MODEL_SALT, "docs-first-v3", user_id, version, str(tool_settings.sql_user_allowed(user_id)), 
                                          " ".join(query.split()), convo))


def doc_sources(chunks) -> list[dict]:
    """The source chips under a document answer: one per document, in retrieval order."""
    return list({c.doc_id: {"docId": c.doc_id, "fileName": c.file_name} for c in chunks}.values())


def cache_ttl(used_sql: bool, meta: dict) -> int:
    """How long (seconds) a finished answer may stay in the Redis answer cache."""
    ttl = min(cache.ANSWER_TTL, SQL_ANSWER_TTL) if used_sql else cache.ANSWER_TTL
    if meta.get("ttl") is not None:  # live data (database / web) is kept for minutes, not an hour
        ttl = min(ttl, meta["ttl"])
    return ttl


async def decide_route(query: str, history: list[dict]) -> dict:
    """The routing decision: LLM router (one cached call) -> regex backstop for tools -> documents-first override."""
    try:
        r = await route_query(query, history)
        if r.get("route") not in ROUTES | set(tool_settings.enabled_routes()):
            raise ValueError(f"bad route {r.get('route')!r}")
    except Exception as e:  # if the router fails, searching the documents is the safest default
        print(f"[router] failed: {type(e).__name__}: {e}")
        r = {"route": "vector", "reason": "router unavailable, searching your documents"}
    # Backstop for the LLM router (regex, no extra call): a database / maths question must reach its tool even if the router said "vector".
    if r.get("route") in ("vector", "direct") and tool_settings.any_enabled():
        h = tool_routing.hint(query)
        if h:
            r = {"route": h[0], "tools": h[1:], "reason": "the question needs " + " + ".join(h) + " (matched by rule)"}
    # Documents first: the model may only answer without searching for plain chit-chat. If the LLM router chose
    # "direct" for anything else, override it (regex check, no extra call) so the knowledge base is always searched.
    if r.get("route") == "direct" and not is_chitchat(query):
        r = {"route": "vector", "reason": "documents are searched first (router chose direct for a non-chit-chat question)"}
    return r


async def run_pipeline(query: str, user_id: str, history: list[dict] | None = None):
    """Public entry point (same events as before; used by main.py and voice.py). Runs the LangGraph graph in
    app/graph/: a repeated question is answered from Redis, anything else runs the graph and, if the result is
    complete and trustworthy, is stored."""
    from app.graph.runner import run_graph  # imported here: the graph imports this module for its building blocks
    async for ev in run_graph(query, user_id, history, use_cache=True):
        yield ev


async def _run_pipeline(query: str, user_id: str, history: list[dict]):
    """The same graph WITHOUT the Redis answer cache (kept for tests/bench_latency.py, which times the pipeline itself)."""
    from app.graph.runner import run_graph
    async for ev in run_graph(query, user_id, history, use_cache=False):
        yield ev