"""Python tool: the model WRITES a script, the hardened sandbox container RUNS it, the answer explains the real output.

Runs ONLY when the router picked "python". LLM calls: one to write the script (cached by prompt) plus one more only if the
script failed. The sandbox is a separate container with no network (see sandbox/runner.py and docker-compose.yml).
"""
import ast, asyncio, base64, csv, io, re, time, weakref
import aiohttp
from app import cache
from app.agents.router import format_history
from app.config import llm, MODEL_SALT
from app.tools import artifacts, settings as S
from app.tools.common import ToolResult, clip, step

DENIED_MODULES = {"subprocess", "socket", "ctypes", "multiprocessing", "importlib", "builtins", "pickle", "shutil", "signal",
                  "resource", "pty", "http", "urllib", "requests", "ftplib", "smtplib", "webbrowser", "asyncio", "gc", "inspect",
                  "code", "codeop", "marshal", "sysconfig", "telnetlib", "xmlrpc", "socketserver", "sys"}
DENIED_CALLS = {"eval", "exec", "compile", "__import__", "breakpoint", "input"}
DENIED_ATTRS = {"__subclasses__", "__globals__", "__builtins__", "__import__", "__code__", "__closure__", "__mro__", "__bases__",
                "__loader__", "__spec__", "__getattribute__"}


class CodeRejected(ValueError):
    pass


def check_code(code: str) -> None:
    """Quick static screen. It only saves a round trip and filters obviously wrong scripts: it is NOT the security boundary
    (that is the sandbox container). A determined script could get past an AST check, and the container is built for that."""
    try:
        tree = ast.parse(code)
    except SyntaxError as e:
        raise CodeRejected(f"SyntaxError: {e.msg} (line {e.lineno})")
    for node in ast.walk(tree):
        names = []
        if isinstance(node, ast.Import):
            names = [a.name for a in node.names]
        elif isinstance(node, ast.ImportFrom):
            names = [node.module or ""]
        for n in names:
            if n.split(".")[0] in DENIED_MODULES:
                raise CodeRejected(f"importing {n.split('.')[0]} is not allowed in the sandbox")
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id in DENIED_CALLS:
            raise CodeRejected(f"{node.func.id}() is not allowed in the sandbox")
        if isinstance(node, ast.Attribute) and node.attr in DENIED_ATTRS:
            raise CodeRejected(f"{node.attr} is not allowed in the sandbox")


_CODE_BLOCK = re.compile(r"```(?:python|py)?\s*\n(.*?)```", re.S | re.I)


def extract_code(text: str) -> str:
    m = _CODE_BLOCK.search(text or "")
    return (m.group(1) if m else (text or "")).strip()


def code_prompt(query: str, history: list[dict] | None, files_note: str, context: str, problem: str, previous: str) -> str:
    convo = format_history(history)
    retry = (f"\nYour previous script:\n```python\n{previous}\n```\nIt failed with:\n{problem}\nFix it and return the full corrected script.\n"
             if problem else "")
    return (f"You are a careful scientific programmer. Write ONE self-contained Python 3 script that answers the request by running real code.\n"
            f"Installed: numpy, scipy, sympy, pandas, matplotlib. There is NO internet and no other packages.\n"
            f"Rules:\n- print() every result the user needs (the last expression is not shown automatically).\n"
            f"- Symbolic maths (derivatives, integrals, limits, equations, ODEs): use sympy, print the exact result and a numeric value when useful.\n"
            f"- Numbers and optimisation: numpy / scipy. Tables: pandas.\n"
            f"- Charts: matplotlib with a title, axis labels and a legend if there are several lines. Do NOT call plt.show(): open figures are saved automatically.\n"
            f"- A file for the user (csv, txt, json, png) goes into the folder outputs/ (it already exists).\n"
            f"{files_note}"
            f"- Finish in under {S.PYTHON_TIMEOUT_S} seconds, no input(), no network, no installing, no sys/subprocess/socket imports.\n"
            f"{('Facts gathered for you (use these numbers as literals if needed):' + chr(10) + context + chr(10)) if context else ''}"
            f"{('Conversation so far (to understand follow-ups):' + chr(10) + convo + chr(10)) if convo else ''}"
            f"Request: {query}\n{retry}"
            f"Reply with ONLY the code in a single ```python block.")


async def write_code(prompt: str) -> str:
    k = cache.key("pycode", cache.digest(MODEL_SALT, prompt))
    hit = await cache.aget_json(k)
    if isinstance(hit, dict) and isinstance(hit.get("code"), str):
        return hit["code"]
    code = extract_code((await llm.acomplete(prompt)).text)
    if code:
        await cache.aset_json(k, {"code": code}, cache.LLM_TTL)
    return code


# ------------------------------------------------------------------ talking to the sandbox container
class SandboxUnavailable(RuntimeError):
    pass


_slots: "weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, asyncio.Semaphore]" = weakref.WeakKeyDictionary()


def _slot() -> asyncio.Semaphore:  # one semaphore per event loop (a Semaphore must not be shared between loops)
    loop = asyncio.get_running_loop()
    if loop not in _slots:
        _slots[loop] = asyncio.Semaphore(S.SANDBOX_CLIENT_CONCURRENCY)
    return _slots[loop]


async def run_in_sandbox(code: str, files: dict[str, bytes] | None = None, timeout: int | None = None) -> dict:
    timeout = timeout or S.PYTHON_TIMEOUT_S
    headers = {"Authorization": f"Bearer {S.SANDBOX_TOKEN}"} if S.SANDBOX_TOKEN else {}
    body = {"code": code, "timeout": timeout, "files": {n: base64.b64encode(d).decode() for n, d in (files or {}).items()}}
    try:
        async with _slot():
            async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=timeout + 15), trust_env=False) as http:
                async with http.post(f"{S.SANDBOX_URL}/run", json=body, headers=headers) as r:
                    if r.status != 200:
                        raise SandboxUnavailable(f"sandbox answered HTTP {r.status}")
                    return await r.json()
    except (aiohttp.ClientError, asyncio.TimeoutError, OSError) as e:
        raise SandboxUnavailable(f"{type(e).__name__}: {e}")


def rows_to_csv(rows: list[dict]) -> bytes:
    buf = io.StringIO()
    if rows:
        w = csv.DictWriter(buf, fieldnames=list(rows[0].keys()), extrasaction="ignore")
        w.writeheader()
        w.writerows(rows)
    return buf.getvalue().encode("utf-8")


# ------------------------------------------------------------------ the tool
async def gather_python(query: str, user_id: str, history: list[dict] | None, data_rows: list[dict] | None = None,
                        extra_context: str = "") -> ToolResult:
    t = time.perf_counter()
    files, files_note = {}, ""
    if data_rows:  # SQL rows from the same question arrive as a CSV the script can read
        files["data.csv"] = rows_to_csv(data_rows)
        files_note = (f"- The file data.csv holds the database result (columns: {', '.join(data_rows[0].keys())}). "
                      f"Read it with pandas.read_csv('data.csv').\n")

    problem, previous, res, code, attempts = "", "", None, "", 0
    for _ in range(1 + S.PYTHON_MAX_REPAIRS):
        attempts += 1
        try:
            code = await write_code(code_prompt(query, history, files_note, clip(extra_context, 3000), problem, previous))
        except Exception as e:
            print(f"[python] could not write code: {type(e).__name__}: {e}")
            return ToolResult("python", error="I couldn't write the code for that.", traces=[step("Python sandbox", "code generation failed", t)])
        if not code:
            return ToolResult("python", error="I couldn't write the code for that.", traces=[step("Python sandbox", "no code produced", t)])
        try:
            check_code(code)
        except CodeRejected as e:
            problem, previous, res = str(e), code, None
            continue
        try:
            res = await run_in_sandbox(code, files)
        except SandboxUnavailable as e:
            print(f"[python] sandbox unavailable: {e}")
            return ToolResult("python", error="The Python sandbox is not available right now.",
                              traces=[step("Python sandbox", "sandbox unreachable", t)])
        if res.get("ok"):
            break
        problem, previous = clip(res.get("error") or "unknown error", 1500), code

    ok = bool(res and res.get("ok"))
    stdout = clip((res or {}).get("stdout", ""), 4000)
    stderr = clip((res or {}).get("stderr", ""), 800)

    saved = []
    if res:
        for f in res.get("files") or []:
            try:
                entry = await artifacts.save(user_id, f["name"], base64.b64decode(f["b64"]))
            except Exception:
                entry = None
            if entry:
                saved.append(entry)
    script = await artifacts.save(user_id, "script.py", code.encode()) if code and ok else None
    if script:
        saved.append(script)

    ctx = [f"Python script that was run:\n{clip(code, 3500)}"]
    if ok:
        ctx.append(f"Its printed output:\n{stdout or '(nothing was printed)'}")
        if stderr.strip():
            ctx.append(f"Warnings:\n{stderr}")
        made = [a["fileName"] for a in saved if a["fileName"] != "script.py"]
        if made:
            ctx.append("Files and charts created (the user sees them under your answer): " + ", ".join(made))
        detail = f"ran in {res.get('duration_ms', '?')} ms" + (f" · {len(made)} file(s)" if made else "") + (f" · after {attempts} tries" if attempts > 1 else "")
        return ToolResult("python", context="\n\n".join(ctx), sources=saved, artifacts=saved, traces=[step("Python sandbox", detail, t)])
    ctx.append(f"It FAILED after {attempts} attempt(s) with:\n{problem}")
    if stdout.strip():
        ctx.append(f"Output before the failure:\n{stdout}")
    return ToolResult("python", context="\n\n".join(ctx), error=f"The code could not be run successfully ({clip(problem, 160)})",
                      traces=[step("Python sandbox", f"failed: {clip(problem.splitlines()[-1] if problem else '', 120)}", t)])