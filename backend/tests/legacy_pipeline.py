"""Orchestrates the 3 agents. Yields events that main.py streams to the browser.

Event types (one JSON object per line):
  trace     {"agent","detail","ms"}      what each agent did (shown as the agent trace)
  token     {"text"}                     next piece of the answer (append it)
  replace   {"text"}                     overwrite the WHOLE answer text with this one
  verified  {"grounded","unsupported"}   result of the verifier (only for document answers)
  artifacts {"items"}                    files / charts made by the Python tool (shown right away)
  done      {"sources"}                  always the last event
(Events whose type starts with "_" are internal: run_pipeline consumes them and they never reach the browser.)
"""
import asyncio, json, re, time
from app import cache
from app.config import llm, supabase, MODEL_SALT
from app.agents.router import route_query, format_history, is_chitchat
from app.agents.retriever import retrieve
from app.agents.verifier import verify
from app.tools import settings as tool_settings, routing as tool_routing, orchestrator  # optional tools: all OFF unless enabled in .env

MAX_RETRIES = 1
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


async def run_pipeline(query: str, user_id: str, history: list[dict] | None = None):
    """Public entry point (same events as before). A repeated question is answered from Redis; anything
    else runs the real pipeline below and, if the result is complete and trustworthy, is stored."""
    history = history or []
    t = time.perf_counter()
    key = await answer_cache_key(query, user_id, history)
    hit = await cache.aget_json(key) if key else None
    if isinstance(hit, dict) and "text" in hit and "sources" in hit:  # anything else counts as a miss
        yield trace("Cache", "answer served from Redis", t)
        yield {"type": "token", "text": hit["text"]}
        if hit.get("verified"):
            yield {"type": "verified", **hit["verified"]}
        yield {"type": "done", "sources": hit["sources"]}
        return

    parts: list[str] = []
    verified, used_sql, meta = None, False, {}
    async for ev in _run_pipeline(query, user_id, history):
        if ev["type"] == "_meta":  # internal: how long an answer built on live tool data may be cached
            meta = ev
            continue
        if ev["type"] == "token":
            parts.append(ev["text"])
        elif ev["type"] == "replace":
            parts = [ev["text"]]
        elif ev["type"] == "verified":
            verified = {"grounded": ev["grounded"], "unsupported": ev["unsupported"]}
        elif ev["type"] == "trace" and ev["agent"] == "Metadata query":
            used_sql = True
        elif ev["type"] == "done":
            text = "".join(parts)
            # Store before `done` goes out. Never store an empty answer, or an answer the verifier could
            # not confirm (a retry might do better). direct/sql answers have no verifier (verified is None).
            # A tool that failed, or whose data must always be fresh (ttl 0), is never cached either.
            if key and text.strip() and not meta.get("nocache") and (verified is None or verified["grounded"]):
                ttl = min(cache.ANSWER_TTL, SQL_ANSWER_TTL) if used_sql else cache.ANSWER_TTL
                if meta.get("ttl") is not None:  # live data (database / web) is kept for minutes, not an hour
                    ttl = min(ttl, meta["ttl"])
                await cache.aset_json(key, {"text": text, "sources": ev["sources"], "verified": verified}, ttl)
        yield ev


async def _run_pipeline(query: str, user_id: str, history: list[dict]):
    hist_text = format_history(history)

    t = time.perf_counter()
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
    on = tool_settings.enabled_routes()
    yield trace("Router", f"{r['route']}: {r.get('reason', '')} [optional tools on: {', '.join(on) if on else 'none'}]", t)

    # ---- optional tools (SQL / Python / web / scrape). Only reached when one is enabled AND the router chose it. ----
    tools = tool_routing.plan(r) if tool_settings.any_enabled() else None

    # Business Text-to-SQL authorization. user_id comes from main.current_user(), which
    # verifies the Supabase JWT; never trust a UID supplied in the chat request.
    # Deny before the SQL tool is invoked, so no schema lookup or SQL query is executed.
    if tools and "database" in tools and not tool_settings.sql_user_allowed(user_id):
        yield trace("SQL access", "denied: this account is not authorized to use business SQL", time.perf_counter())
        yield {"type": "token", "text": (
            "Access denied. You don't have permission to access the business SQL database. "
            "Please contact the account owner to request access."
        )}
        yield {"type": "_meta", "ttl": 0, "nocache": True}
        yield {"type": "done", "sources": []}
        return

    if tools:
        async for ev in orchestrator.run_tools(tool_routing.ordered(tools), r, query, user_id, history, hist_text, retrieve, stream_llm):
            yield ev
        return

    if r["route"] == "direct":
        prompt = f"Conversation so far:\n{hist_text}\n\nReply to the latest user message: {query}" if hist_text else query
        if tool_settings.WEB_SEARCH_ENABLED:
            # Gemini answers from its own knowledge FIRST. Only if it says it can't ("[[NEED_WEB]]") do we search the web.
            # The tokens stream exactly as before; only a first chunk that might still be the marker is held for a moment.
            need_web, parts = False, []
            async for ev in orchestrator.stream_direct(orchestrator.DIRECT_NOTE + prompt, parts, lambda p: llm.astream(p)):
                if ev["type"] == "_need_web":
                    need_web = True  # (no break: the generator ends by itself and closes the model stream)
                    continue
                yield ev
            if need_web:
                yield trace("Router", "the model needs live data: searching the web", time.perf_counter())
                async for ev in orchestrator.run_tools(["web"], {"search_query": None}, query, user_id, history, hist_text, retrieve, stream_llm):
                    yield ev
                return
        else:
            async for ev in stream_llm(prompt, []):
                yield ev
        yield {"type": "done", "sources": []}
        return

    if r["route"] == "sql":
        t = time.perf_counter()
        # The model never writes SQL: we run a fixed query scoped to this user.
        rows = await asyncio.to_thread(lambda: supabase.table("documents")
            .select("file_name,created_at,chunk_count,size_bytes").eq("user_id", user_id).execute().data)
        yield trace("Metadata query", f"{len(rows)} rows", t)
        async for ev in stream_llm(f"Answer using this document list only:\n{rows}\n\nQ: {query}", []):
            yield ev
        yield {"type": "done", "sources": []}
        return

    # ---- vector route: retrieve -> stream a draft -> verify -> (maybe) retry once ----
    top_k, chunks, answer = 5, [], ""
    for attempt in range(MAX_RETRIES + 1):
        t = time.perf_counter()
        chunks, subs = await retrieve(query, user_id, top_k, history)
        yield trace("Retriever", f"{len(chunks)} chunks (hybrid), top-k {top_k}, {len(subs)} sub-queries", t)
        prompt = answer_prompt(query, chunks, hist_text)

        if attempt == 0:
            # First try: the user watches the draft appear word by word.
            parts: list[str] = []
            flag = {"general": False}
            async for ev in stream_docs_first(prompt, parts, flag):
                yield ev
            answer = "".join(parts)
            if flag["general"]:  # documents don't cover it: answered from general knowledge. Nothing to verify or retry.
                yield trace("Answer", "documents had nothing relevant: answered with general knowledge", t)
                yield {"type": "done", "sources": []}
                return
        else:
            # Retry: generate quietly. The user already has a draft on screen, and we only
            # swap it out (with a `replace` event) once the new answer has been checked.
            answer = (await llm.acomplete(prompt)).text
            if answer.lstrip().startswith(GENERAL):
                yield {"type": "replace", "text": GENERAL_NOTE + answer.lstrip()[len(GENERAL):].lstrip()}
                yield {"type": "done", "sources": []}
                return

        # A short "could not find it" reply makes no factual claims: verifying it and retrying only wastes time.
        if len(answer) < 200 and NOT_FOUND.search(answer):
            yield trace("Verifier", "skipped: no factual claims to check", time.perf_counter())
            break

        t = time.perf_counter()
        v = await safe_verify(answer, chunks)
        if v["failed"]:
            detail = "check failed, answer not verified"
        else:
            detail = "grounded" if v["grounded"] else f"ungrounded: {len(v['unsupported'])} claims"
        yield trace("Verifier", detail, t)

        if not v["grounded"] and not v["failed"] and attempt < MAX_RETRIES:
            top_k = 12  # widen the search and try once more
            continue

        if attempt > 0:  # the draft is being corrected: overwrite it with the re-checked answer
            yield {"type": "replace", "text": answer}
        yield {"type": "verified", "grounded": v["grounded"], "unsupported": len(v["unsupported"])}
        break

    sources = list({c.doc_id: {"docId": c.doc_id, "fileName": c.file_name} for c in chunks}.values())
    yield {"type": "done", "sources": sources}