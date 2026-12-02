"""Agent 1: Intent & Routing. Decides which tool handles the query."""
import json, re
from app import cache
from app.config import llm, MODEL_SALT
from app.tools import routing as tool_routing


async def ask_json(prompt: str):
    # The router, query rewriter and verifier all come through here, and the LLM runs at temperature 0,
    # so an identical prompt gets an identical answer: reuse it from Redis. Only parsed (valid) JSON is stored.
    k = cache.key("llm", cache.digest(MODEL_SALT, prompt))
    hit = await cache.aget_json(k)
    if hit is not None:
        return hit
    r = await llm.acomplete(prompt + "\nRespond with JSON only.")
    parsed = json.loads(re.sub(r"```(?:json)?", "", r.text).strip())
    await cache.aset_json(k, parsed, cache.LLM_TTL)
    return parsed


def format_history(history: list[dict] | None, max_chars: int = 400) -> str:
    """Turns the last few chat messages into a short text block for prompts.
    Each message is cut to `max_chars` so the prompt (and the free-tier token budget) stays small."""
    lines = []
    for m in history or []:
        who = "User" if m["role"] == "user" else "Assistant"
        lines.append(f"{who}: {m['text'][:max_chars]}")
    return "\n".join(lines)


CHITCHAT = re.compile(
    r"^\s*(hi+|hello+|hey+|yo|good\s+(morning|afternoon|evening|night)|thanks?( you)?|thank you|ok(ay)?|cool|great|bye|goodbye|"
    r"who are you|what are you|what can you do|help)\b[\s\w?!.,']{0,40}$", re.I)


def is_chitchat(query: str) -> bool:
    """True only for greetings / thanks / questions about the assistant. Pure regex: no LLM call, no latency."""
    return bool(CHITCHAT.match(query or ""))


async def route_query(query: str, history: list[dict] | None = None) -> dict:
    convo = format_history(history)
    context = f"Recent conversation (use it to understand follow-up questions):\n{convo}\n\n" if convo else ""
    tools = tool_routing.menu()  # None unless an optional tool (SQL / Python / web) is switched on in .env
    if tools is None:  # exactly the original prompt, so Redis keys and behaviour are unchanged
        return await ask_json(f"""Classify the user's newest query.
- "direct": ONLY greetings, thanks, or questions about the assistant itself (e.g. "hi", "thanks", "who are you"). Anything else is NOT direct.
- "sql": asks about document metadata (counts, names, upload dates, sizes)
- "vector": DEFAULT for questions about a topic, person, event, concept or fact (even a general-knowledge one), because the user's uploaded documents must be searched first. Also anything about uploaded photos. Do NOT use "vector" when a more specific route listed below clearly fits.
{context}Query: "{query}"
Return {{"route":"direct|sql|vector","reason":"<one sentence>"}}""")
    return await ask_json(f"""Classify the user's newest query.
- "direct": ONLY greetings, thanks, or questions about the assistant itself (e.g. "hi", "thanks", "who are you"). Anything else is NOT direct.
- "sql": asks about document metadata (counts, names, upload dates, sizes)
- "vector": DEFAULT for questions about a topic, person, event, concept or fact (even a general-knowledge one), because the user's uploaded documents must be searched first. Also anything about uploaded photos. Do NOT use "vector" when a more specific route listed below clearly fits.
{tools['lines']}
{tools['rules']}
{tools['today']}{context}Query: "{query}"
Return {tools['format']}""")