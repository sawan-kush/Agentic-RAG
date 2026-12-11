"""Agent 3: Verification & Grounding. Checks the answer against the retrieved text."""
import re
from app.agents.router import ask_json

VERIFY_MAX_CHUNKS = 5  # the verifier reads at most this many chunks (the retry used to send all 11-12: ~21k characters)
_WORD = re.compile(r"[^\W_]{4,}")


def pick_chunks(answer: str, chunks, limit: int = VERIFY_MAX_CHUNKS):
    """The chunks the verifier needs: the ones the answer actually leans on.

    With `limit` chunks or fewer nothing changes. With more, each chunk is scored by how many of the answer's words it
    contains (ties keep the retrieval order, which is already best-first), the top `limit` are kept, and they stay in
    retrieval order. Cheaper than asking the model which chunk it used, and it avoids marking a correct answer
    "ungrounded" just because the supporting chunk was ranked 8th."""
    chunks = list(chunks)
    if len(chunks) <= limit:
        return chunks
    words = set(w.lower() for w in _WORD.findall(answer))
    scored = sorted(range(len(chunks)),
                    key=lambda i: (-len(words & set(w.lower() for w in _WORD.findall(chunks[i].text))), i))
    keep = sorted(scored[:limit])
    return [chunks[i] for i in keep]


async def verify(answer: str, chunks) -> dict:
    chunks = pick_chunks(answer, chunks)
    ctx = "\n\n".join(f"[{i}] {c.text}" for i, c in enumerate(chunks))
    return await ask_json(f"""Check every factual claim in ANSWER against CONTEXT.
CONTEXT:\n{ctx}\n\nANSWER:\n{answer}
Return {{"grounded": true|false, "unsupported": ["claims not backed by the context"]}}""")