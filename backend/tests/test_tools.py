"""Tests for the optional tools (SQL, Python sandbox, web). Run from the backend folder:  python -m pytest -v
No API keys or internet needed. The sandbox tests start the REAL sandbox/runner.py as a local process."""
import asyncio, base64, json, os, socket, subprocess, sys, time, types
from pathlib import Path
import pytest
from aiohttp import web
from fastapi import HTTPException
from fastapi.testclient import TestClient

from app import cache
from app.config import Reply
from app.tools import settings as S, routing, orchestrator, artifacts
from app.tools import sql_guard, sql_tool, python_tool, web_tool, safe_http
from app.tools.common import ToolResult
from conftest import run

RUNNER = Path(__file__).resolve().parents[2] / "sandbox" / "runner.py"


# ================================================================== helpers
@pytest.fixture(autouse=True)
def tools_off(monkeypatch):
    """Every test starts with all tools OFF (the default), and the in-memory helpers reset."""
    for flag in ("SQL_ENABLED", "PYTHON_ENABLED", "WEB_SEARCH_ENABLED", "WEB_SCRAPE_ENABLED"):
        monkeypatch.setattr(S, flag, False)
    monkeypatch.setattr(S, "SQL_ALLOWED_TABLES", ["documents", "conversations"])
    monkeypatch.setattr(S, "SQL_TOOL_ALLOWED_USER_IDS", {"u", "user-1"})   # the business-SQL allow-list: these test accounts are authorized
    monkeypatch.setattr(sql_tool, "_schema_memo", None)
    monkeypatch.setattr(web_tool, "_robots", {})
    from app.tools import common
    common._hits.clear()


class FakeLLM:
    """Stands in for Gemini/Groq. `router` is the JSON the router call returns; `streams` is consumed one answer per astream call."""
    def __init__(self, router=None, streams=None):
        self.router = router or {"route": "direct", "reason": "test"}
        self.streams = list(streams or [["Hello ", "there."]])
        self.prompts, self.json_calls, self.stream_calls = [], 0, 0

    async def acomplete(self, prompt):
        self.json_calls += 1
        self.prompts.append(prompt)
        if "Classify the user" in prompt:
            return Reply(json.dumps(self.router))
        if "Check every factual claim" in prompt:
            return Reply(json.dumps({"grounded": True, "unsupported": []}))
        return Reply("ok")

    async def astream(self, prompt):
        self.stream_calls += 1
        self.prompts.append(prompt)
        pieces = self.streams.pop(0) if len(self.streams) > 1 else self.streams[0]
        for p in pieces:
            await asyncio.sleep(0)
            yield ("token", p)


@pytest.fixture
def fake(monkeypatch):
    import app.pipeline as pipeline, app.agents.router as router
    f = FakeLLM()
    monkeypatch.setattr(pipeline, "llm", f)
    monkeypatch.setattr(router, "llm", f)

    async def fake_retrieve(query, user_id, top_k=5, history=None, queries=None):
        from app.agents.retriever import Chunk
        return [Chunk("Refunds take 30 days.", "d1", "policy.pdf", 0.9)], [query]
    monkeypatch.setattr(pipeline, "retrieve", fake_retrieve)
    return f


async def collect(query, user="u1", history=None):
    from app.pipeline import run_pipeline
    return [ev async for ev in run_pipeline(query, user, history)]


def text_of(events):
    parts = []
    for e in events:
        if e["type"] == "token":
            parts.append(e["text"])
        elif e["type"] == "replace":
            parts = [e["text"]]
    return "".join(parts)


# ================================================================== router prompt: byte-for-byte unchanged when tools are off
def test_router_prompt_is_identical_to_the_original_when_all_tools_are_off(monkeypatch):
    import app.agents.router as router
    seen = []

    async def spy(prompt):
        seen.append(prompt)
        return {"route": "direct"}
    monkeypatch.setattr(router, "ask_json", spy)
    run(router.route_query("hi there"))
    assert seen[0] == '''Classify the user's newest query.
- "direct": chit-chat or general knowledge, no documents needed
- "sql": asks about document metadata (counts, names, upload dates, sizes)
- "vector": asks about the content of uploaded documents or photos, including what a picture shows (its scene, place, objects or people)
Query: "hi there"
Return {"route":"direct|sql|vector","reason":"<one sentence>"}'''


def test_router_prompt_only_offers_the_enabled_tools(monkeypatch):
    import app.agents.router as router
    seen = []

    async def spy(prompt):
        seen.append(prompt)
        return {"route": "direct"}
    monkeypatch.setattr(router, "ask_json", spy)
    monkeypatch.setattr(S, "PYTHON_ENABLED", True)
    run(router.route_query("integrate x^2"))
    assert '"python"' in seen[0] and '"web"' not in seen[0] and '"database"' not in seen[0] and "Today is" not in seen[0]
    monkeypatch.setattr(S, "WEB_SEARCH_ENABLED", True)
    run(router.route_query("latest news"))
    assert '"web"' in seen[1] and "Today is" in seen[1] and "search_query" in seen[1]


def test_plan_only_returns_enabled_tools_and_keeps_plain_vector_on_the_old_path(monkeypatch):
    monkeypatch.setattr(S, "WEB_SEARCH_ENABLED", True)
    monkeypatch.setattr(S, "SQL_ENABLED", True)
    assert routing.plan({"route": "web"}) == ["web"]
    assert routing.plan({"route": "python"}) is None                      # python is off
    assert routing.plan({"route": "vector"}) is None                      # plain vector: the existing verified pipeline
    assert routing.plan({"route": "vector", "tools": ["vector", "database"]}) == ["vector", "database"]
    assert routing.plan({"route": "database", "tools": ["vector", "web", "python"]}) == ["database", "vector", "web"]
    assert routing.plan({"route": "direct", "tools": ["web"]}) is None
    assert routing.extract_urls("see www.example.com/a, and https://x.org/y?z=1).") == ["https://www.example.com/a", "https://x.org/y?z=1"]


# ================================================================== SQL guard
ALLOWED = {"documents", "conversations"}


@pytest.mark.parametrize("sql", [
    "select count(*) from documents",
    "select file_name, size_bytes from documents order by size_bytes desc limit 5",
    "with t as (select date_trunc('month', created_at) m, count(*) c from documents group by 1) select * from t",
    "select * from documents union all select * from documents",
    "select now(), age(created_at) from documents",
    "select d.file_name from documents d join conversations c on c.user_id = d.user_id",
    "select * from public.documents -- comment",
    "select percentile_cont(0.5) within group (order by size_bytes) from documents",
])
def test_guard_accepts_ordinary_selects_and_always_adds_a_limit(sql):
    v = sql_guard.validate_select(sql, ALLOWED, 200)
    assert " LIMIT " in v.sql.upper() and "--" not in v.sql


@pytest.mark.parametrize("sql", [
    "drop table documents", "select 1; drop table documents", "update documents set file_name='x'",
    "insert into documents(id) values (1)", "delete from documents", "truncate documents", "copy documents to '/tmp/x'",
    "set role postgres", "with x as (delete from documents returning *) select * from x",
    "select pg_sleep(5)", "select set_config('role','postgres',false)", "select pg_read_file('/etc/passwd')",
    "select dblink('a','b')", "select lo_import('/etc/passwd')", "select current_setting('x')", "select version_x()",
    "select * from pg_catalog.pg_user", "select * from information_schema.tables", "select * from auth.users",
    "select * from chunks", "select * from \"Documents\"", "select * from other.documents",
    "select * into t from documents", "select * from documents for update", "select * from documents where id = $1",
    "select * from documents where file_name = (select pg_sleep(1))", "", "   ", "select " + "x," * 3000 + "1",
    "select 1 from documents a, documents b, documents c, documents d, documents e, documents f, documents g, documents h, documents i",
])
def test_guard_rejects_everything_that_is_not_a_plain_allowed_select(sql):
    with pytest.raises(sql_guard.SQLRejected):
        sql_guard.validate_select(sql, ALLOWED, 200)


def test_guard_caps_the_limit_but_keeps_a_smaller_one():
    assert sql_guard.validate_select("select id from documents limit 5", ALLOWED, 200).sql.endswith("LIMIT 5")
    assert sql_guard.validate_select("select id from documents limit 99999", ALLOWED, 200).sql.endswith("LIMIT 201")
    assert sql_guard.validate_select("select id from documents", ALLOWED, 200).sql.endswith("LIMIT 201")


# ================================================================== SQL tool (fake Supabase + fake model)
class FakeRPC:
    def __init__(self, schema_rows, run_result=None, fail_first=None):
        self.calls, self.schema_rows, self.run_result, self.fail_first = [], schema_rows, run_result or [], fail_first

    def rpc(self, name, params):
        self.calls.append((name, params))
        data = self.schema_rows if name == "rag_get_schema" else self.run_result
        if name == "rag_run_select" and self.fail_first and sum(1 for c in self.calls if c[0] == name) == 1:
            def boom():
                raise RuntimeError('column "nope" does not exist')
            return types.SimpleNamespace(execute=boom)
        return types.SimpleNamespace(execute=lambda: types.SimpleNamespace(data=data))


SCHEMA_ROWS = [{"table_name": "documents", "column_name": "file_name", "data_type": "text", "rls_enabled": True},
               {"table_name": "documents", "column_name": "size_bytes", "data_type": "bigint", "rls_enabled": True},
               {"table_name": "conversations", "column_name": "title", "data_type": "text", "rls_enabled": False}]


def test_sql_tool_happy_path_validates_runs_as_user_and_caches_the_schema(monkeypatch):
    rpc = FakeRPC(SCHEMA_ROWS, run_result=[{"file_name": "a.pdf", "size_bytes": 10}])
    monkeypatch.setattr(sql_tool, "supabase", rpc)

    async def ask(prompt):
        assert "conversations(" not in prompt            # a table without row-level security is hidden from the model
        return {"sql": "select file_name, size_bytes from documents order by size_bytes desc", "reason": "r"}
    monkeypatch.setattr(sql_tool, "ask_json", ask)
    res = run(sql_tool.gather_database("biggest file?", "user-1", []))
    assert res.error is None and res.data == [{"file_name": "a.pdf", "size_bytes": 10}]
    name, params = [c for c in rpc.calls if c[0] == "rag_run_select"][0]
    assert params["p_user_id"] == "user-1" and params["p_sql"].endswith("LIMIT 201") and params["p_max_rows"] == 201
    assert res.sources[0]["kind"] == "sql" and res.ttl == S.TTL_DATABASE
    run(sql_tool.gather_database("again", "user-1", []))
    assert sum(1 for c in rpc.calls if c[0] == "rag_get_schema") == 1   # the schema is read once, then remembered


def test_sql_tool_repairs_a_rejected_query_once_and_then_gives_up_politely(monkeypatch):
    rpc = FakeRPC(SCHEMA_ROWS, run_result=[{"n": 3}])
    monkeypatch.setattr(sql_tool, "supabase", rpc)
    prompts = []

    async def ask(prompt):
        prompts.append(prompt)
        return {"sql": "delete from documents" if len(prompts) == 1 else "select count(*) as n from documents"}
    monkeypatch.setattr(sql_tool, "ask_json", ask)
    res = run(sql_tool.gather_database("how many?", "u", []))
    assert res.error is None and len(prompts) == 2 and "Only SELECT" in prompts[1]
    assert not any(c[1].get("p_sql", "").lower().startswith("delete") for c in rpc.calls)   # the bad query never reached the database

    async def always_bad(prompt):
        return {"sql": "select pg_sleep(9)"}
    monkeypatch.setattr(sql_tool, "ask_json", always_bad)
    res = run(sql_tool.gather_database("x", "u", []))
    assert res.error and "safe query" in res.error and not res.context


def test_sql_tool_repairs_a_database_error_and_reports_unanswerable_questions(monkeypatch):
    rpc = FakeRPC(SCHEMA_ROWS, run_result=[{"n": 1}], fail_first=True)
    monkeypatch.setattr(sql_tool, "supabase", rpc)
    seen = []

    async def ask(prompt):
        seen.append(prompt)
        return {"sql": "select count(*) n from documents"}
    monkeypatch.setattr(sql_tool, "ask_json", ask)
    assert run(sql_tool.gather_database("q", "u", [])).error is None and "does not exist" in seen[1]

    async def none(prompt):
        return {"sql": None, "reason": "no sales table"}
    monkeypatch.setattr(sql_tool, "ask_json", none)
    assert "no sales table" in run(sql_tool.gather_database("revenue?", "u", [])).error


def test_sql_tool_says_so_when_the_database_setup_is_missing(monkeypatch):
    def boom(*a, **k):
        raise RuntimeError("function rag_get_schema does not exist")
    monkeypatch.setattr(sql_tool, "supabase", types.SimpleNamespace(rpc=boom))
    assert "tools.sql" in run(sql_tool.gather_database("q", "u", [])).error


# ================================================================== Python tool: static screen + fake sandbox
@pytest.mark.parametrize("code", ["import os, subprocess", "import socket", "from urllib.request import urlopen", "eval('1')",
                                  "x = ().__class__.__subclasses__()", "import sys", "__import__('os')", "def f(:"])
def test_code_screen_rejects_obviously_unsafe_or_broken_scripts(code):
    with pytest.raises(python_tool.CodeRejected):
        python_tool.check_code(code)


def test_code_screen_allows_normal_scientific_code():
    python_tool.check_code("import numpy as np, sympy as sp\nimport matplotlib.pyplot as plt\nx=sp.symbols('x')\nprint(sp.diff(x**2,x))")


def test_extract_code_handles_fences_and_plain_text():
    assert python_tool.extract_code("Sure!\n```python\nprint(1)\n```\nDone") == "print(1)"
    assert python_tool.extract_code("print(2)") == "print(2)"


def test_python_tool_runs_stores_files_and_repairs_a_failed_script_once(monkeypatch):
    monkeypatch.setattr(S, "PYTHON_ENABLED", True)
    scripts = iter(["print(1/0)", "print(42)"])
    prompts = []

    async def write(prompt):
        prompts.append(prompt)
        return next(scripts)

    results = iter([{"ok": False, "error": "ZeroDivisionError: division by zero", "stdout": "", "stderr": "", "files": []},
                    {"ok": True, "stdout": "42\n", "stderr": "", "error": None, "duration_ms": 12,
                     "files": [{"name": "figure-1.png", "b64": base64.b64encode(b"\x89PNG\r\n\x1a\nxxxx").decode()}]}])

    async def sandbox(code, files=None, timeout=None):
        return next(results)
    saved = []

    async def save(user_id, name, data):
        saved.append(name)
        return {"kind": "artifact", "artifactId": f"{len(saved)}.png", "fileName": name, "mime": "image/png", "inline": True, "size": len(data)}
    monkeypatch.setattr(python_tool, "write_code", write)
    monkeypatch.setattr(python_tool, "run_in_sandbox", sandbox)
    monkeypatch.setattr(python_tool.artifacts, "save", save)
    res = run(python_tool.gather_python("what is 42", "u", [], data_rows=[{"a": 1}]))
    assert res.error is None and "42" in res.context and len(prompts) == 2 and "ZeroDivisionError" in prompts[1]
    assert "data.csv" in prompts[0]                      # the SQL rows are offered to the script as a CSV file
    assert saved == ["figure-1.png", "script.py"] and len(res.artifacts) == 2
    assert "after 2 tries" in res.traces[0]["detail"]


def test_python_tool_reports_an_unreachable_sandbox_without_crashing(monkeypatch):
    async def write(prompt):
        return "print(1)"

    async def down(*a, **k):
        raise python_tool.SandboxUnavailable("refused")
    monkeypatch.setattr(python_tool, "write_code", write)
    monkeypatch.setattr(python_tool, "run_in_sandbox", down)
    res = run(python_tool.gather_python("q", "u", []))
    assert res.error and "not available" in res.error


# ================================================================== the REAL sandbox runner (local process)
def free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@pytest.fixture(scope="module")
def sandbox_server():
    import shutil, tempfile
    for mod in ("numpy", "scipy", "sympy", "pandas", "matplotlib"):
        pytest.importorskip(mod)
    # Directly under /tmp (not pytest's 0700 folders): as root the runner gives each run its own uid, which must be able to reach it.
    port, work = free_port(), Path(tempfile.mkdtemp(prefix="sbwork-", dir="/tmp"))
    os.chmod(work, 0o711)
    env = {**os.environ, "SANDBOX_PORT": str(port), "SANDBOX_HOST": "127.0.0.1", "SANDBOX_TOKEN": "tok", "SANDBOX_WORK_DIR": str(work)}
    proc = subprocess.Popen([sys.executable, "-I", str(RUNNER)], env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
    import urllib.request
    for _ in range(120):
        try:
            if urllib.request.urlopen(f"http://127.0.0.1:{port}/health", timeout=1).status == 200:
                break
        except Exception:
            time.sleep(0.5)
    else:
        proc.kill()
        pytest.fail("sandbox did not start")
    yield f"http://127.0.0.1:{port}", work
    proc.kill()
    shutil.rmtree(work, ignore_errors=True)


@pytest.fixture
def sandbox(monkeypatch, sandbox_server):
    url, work = sandbox_server
    monkeypatch.setattr(S, "SANDBOX_URL", url)
    monkeypatch.setattr(S, "SANDBOX_TOKEN", "tok")
    return work


def sb(code, files=None, timeout=5):
    return run(python_tool.run_in_sandbox(code, files, timeout))


def test_sandbox_does_real_maths_and_charts(sandbox):
    r = sb("import sympy as sp\nx=sp.symbols('x')\nprint(sp.integrate(sp.exp(-x**2),(x,-sp.oo,sp.oo)))\nf=sp.Function('f')\nprint(sp.dsolve(f(x).diff(x,2)+f(x),f(x)))")
    assert r["ok"] and "sqrt(pi)" in r["stdout"] and "C1*sin(x)" in r["stdout"]
    r = sb("import numpy as np, matplotlib.pyplot as plt\nplt.plot(np.linspace(0,1,10)**2); plt.title('t')")
    assert r["ok"] and [f["name"] for f in r["files"]] == ["figure-1.png"] and base64.b64decode(r["files"][0]["b64"]).startswith(b"\x89PNG")
    r = sb("import pandas as pd\ndf=pd.read_csv('data.csv')\nprint(int(df.a.sum()))\ndf.to_csv('outputs/out.csv',index=False)",
           {"data.csv": b"a\n1\n2\n"})
    assert r["ok"] and r["stdout"].strip() == "3" and r["files"][0]["name"] == "out.csv"


@pytest.mark.parametrize("code", [
    "import socket; socket.socket().connect(('1.1.1.1', 80))", "import socket; socket.gethostbyname('example.com')",
    "import subprocess; subprocess.run(['id'])", "import os; os.system('id')", "import os; os.fork()",
    "open('/tmp/pwned_by_sandbox_test','w').write('x')", "import os; os.remove('/etc/hostname')", "open('/proc/1/environ').read()",
    "import ctypes; ctypes.CDLL('libc.so.6')", "import resource; resource.setrlimit(resource.RLIMIT_AS,(-1,-1))",
    "import os; os.symlink('/etc/passwd','outputs/x.txt')",
])
def test_sandbox_blocks_network_processes_and_writes_outside_its_folder(sandbox, code):
    r = sb(code)
    assert not r["ok"] and ("not allowed" in r["error"] or "only" in r["error"]), r
    assert not os.path.exists("/tmp/pwned_by_sandbox_test")


def test_sandbox_stops_runaway_code_and_leaves_nothing_behind(sandbox):
    started = time.time()
    r = sb("while True: pass", timeout=2)
    assert not r["ok"] and "Time limit" in r["error"] and time.time() - started < 8
    r = sb("import signal\nsignal.signal(signal.SIGALRM, signal.SIG_IGN)\nwhile True: pass", timeout=2)   # ignores the soft timeout
    assert not r["ok"] and time.time() - started < 15
    assert not sb("x = bytearray(8 * 1024**3)")["ok"]                              # memory bomb
    assert not sb("import threading, time\n[threading.Thread(target=time.sleep, args=(9,)).start() for _ in range(2000)]")["ok"]
    assert sb("print('x' * 5_000_000)")["stdout"].endswith("[output cut]")          # output is capped
    assert list(Path(sandbox).iterdir()) == []                                      # every run folder was removed


def test_sandbox_environment_is_scrubbed_and_the_token_is_enforced(sandbox, monkeypatch):
    assert "tok" not in sb("import os; print(dict(os.environ))")["stdout"]
    monkeypatch.setattr(S, "SANDBOX_TOKEN", "wrong")
    with pytest.raises(python_tool.SandboxUnavailable):
        sb("print(1)")


# ================================================================== safe HTTP (SSRF protection)
@pytest.mark.parametrize("url", ["http://localhost/", "http://127.0.0.1/", "http://127.1/", "http://169.254.169.254/latest/meta-data/",
                                 "http://10.0.0.5/", "http://192.168.1.1/", "http://[::1]/", "http://[::ffff:127.0.0.1]/",
                                 "http://0.0.0.0/", "http://printer.local/", "http://db.internal/", "file:///etc/passwd", "ftp://x.org/",
                                 "http://user:pw@example.com/", "https://example.com:22/", "http://example.com:6379/", "javascript:alert(1)", ""])
def test_unsafe_addresses_are_refused_before_any_request(url):
    with pytest.raises(safe_http.FetchError):
        safe_http.check_url(url)


def test_normal_addresses_pass_and_fragments_are_dropped():
    assert safe_http.check_url("https://example.com/a?b=1#frag") == "https://example.com/a?b=1"
    assert safe_http.check_url("http://example.com:8080/x") == "http://example.com:8080/x"


def test_public_ip_classification():
    for ok in ("8.8.8.8", "1.1.1.1", "2606:4700:4700::1111"):
        assert safe_http.ip_is_public(ok)
    for bad in ("127.0.0.1", "10.1.2.3", "172.16.0.1", "192.168.0.1", "169.254.169.254", "100.64.0.1", "::1", "fe80::1", "fc00::1",
                "::ffff:10.0.0.1", "224.0.0.1", "0.0.0.0", "not-an-ip"):
        assert not safe_http.ip_is_public(bad), bad


def test_resolver_refuses_names_that_point_inside(monkeypatch):
    with pytest.raises(OSError):
        run(safe_http.SafeResolver().resolve("localhost", 80, socket.AF_INET))


@pytest.fixture
def site(monkeypatch):
    """A tiny local website. Reaching it needs the private-network guard switched off (tests only)."""
    hits = []

    async def index(request):
        hits.append(request.path)
        return web.Response(text="""<html><head><title>Home Page</title></head><body><nav><a href="/a">A</a></nav><article>
            <h1>Welcome</h1><p>""" + "Solar power is growing fast and batteries are getting cheaper every year. " * 8 + """</p>
            <a href="/a">page a</a> <a href="/b#frag">page b</a> <a href="/private/secret">secret</a> <a href="/pic.png">pic</a>
            <a href="https://other.example.org/x">external</a> <a href="/redir">redirect</a></article></body></html>""", content_type="text/html")

    def page(title, links=""):
        async def h(request):
            hits.append(request.path)
            return web.Response(text=f"<html><head><title>{title}</title></head><body><article><h1>{title}</h1><p>"
                                     + f"{title} talks about wind turbines, grid storage and heat pumps in detail. " * 8 + f"</p>{links}</article></body></html>",
                                content_type="text/html")
        return h

    async def robots(request):
        return web.Response(text="User-agent: *\nDisallow: /private/\n", content_type="text/plain")

    async def redirect(request):
        raise web.HTTPFound("http://169.254.169.254/latest/meta-data/")

    async def big(request):
        return web.Response(body=b"x" * 5_000_000, content_type="text/plain")

    async def binary(request):
        return web.Response(body=b"\x00\x01", content_type="application/zip")

    app = web.Application()
    app.add_routes([web.get("/", index), web.get("/a", page("Page A", '<a href="/c">c</a>')), web.get("/b", page("Page B")),
                    web.get("/c", page("Page C")), web.get("/private/secret", page("Secret")), web.get("/robots.txt", robots),
                    web.get("/redir", redirect), web.get("/big", big), web.get("/zip", binary)])

    async def start():
        runner = web.AppRunner(app)
        await runner.setup()
        s = web.TCPSite(runner, "127.0.0.1", 0)
        await s.start()
        return runner, s._server.sockets[0].getsockname()[1]
    return types.SimpleNamespace(start=start, hits=hits)


def with_site(site, monkeypatch, coro_fn, allow_private=True):
    monkeypatch.setattr(S, "WEB_ALLOW_PRIVATE_NETWORKS", allow_private)
    monkeypatch.setattr(S, "WEB_ALLOWED_PORTS", {80, 443})
    monkeypatch.setattr(S, "CRAWL_DELAY_S", 0.0)

    async def main():
        runner, port = await site.start()
        try:
            return await coro_fn(f"http://127.0.0.1:{port}")
        finally:
            await runner.cleanup()
    return run(main())


def test_a_local_server_is_unreachable_while_the_guard_is_on(site, monkeypatch):
    async def go(base):
        async with safe_http.new_session() as s:
            with pytest.raises(safe_http.FetchError):
                await safe_http.fetch(s, base + "/")
    with_site(site, monkeypatch, go, allow_private=False)
    assert site.hits == []                                            # nothing was even requested


def test_redirects_to_the_cloud_metadata_address_are_blocked_at_every_hop(site, monkeypatch):
    monkeypatch.setattr(S, "WEB_ALLOW_PRIVATE_NETWORKS", False)
    real = safe_http.check_url
    state = {"base": None}

    def lenient_first(url):  # lets the test reach its own local server for hop 1 only; hop 2 gets the REAL check
        return url if url.startswith(state["base"]) else real(url)
    monkeypatch.setattr(safe_http, "check_url", lenient_first)
    monkeypatch.setattr(S, "WEB_ALLOW_PRIVATE_NETWORKS", True)  # the resolver (not check_url) must still allow 127.0.0.1 for hop 1

    async def go(base):
        state["base"] = base
        monkeypatch.setattr(S, "WEB_ALLOW_PRIVATE_NETWORKS", True)
        async with safe_http.new_session() as s:
            monkeypatch.setattr(safe_http, "check_url", lambda u: u if u.startswith(base) else real_private_guard(u))
            with pytest.raises(safe_http.FetchError, match="private"):      # the reason must be the guard, not some other failure
                await safe_http.fetch(s, base + "/redir")

    def real_private_guard(u):
        old = S.WEB_ALLOW_PRIVATE_NETWORKS
        S.WEB_ALLOW_PRIVATE_NETWORKS = False
        try:
            return real(u)
        finally:
            S.WEB_ALLOW_PRIVATE_NETWORKS = old
    with_site(site, monkeypatch, go)


def test_responses_are_size_capped_and_non_pages_are_refused(site, monkeypatch):
    async def go(base):
        async with safe_http.new_session() as s:
            monkeypatch.setattr(S, "WEB_MAX_BYTES", 1_000_000)             # a 5 MB page is cut after 1 MB, never held in memory
            page = await safe_http.fetch(s, base + "/big")
            assert page.truncated and len(page.body) == 1_000_000
            monkeypatch.setattr(S, "WEB_MAX_BYTES", 100_000)               # declared size far beyond the cap: refused up front
            with pytest.raises(safe_http.FetchError, match="too large"):
                await safe_http.fetch(s, base + "/big")
            with pytest.raises(safe_http.FetchError):                      # a zip is not a web page
                await safe_http.fetch(s, base + "/zip")
    with_site(site, monkeypatch, go)


# ================================================================== extraction, robots, crawling
def test_main_content_is_extracted_without_menus_and_footers():
    html = (b"<html><head><title>T | Site</title></head><body><nav>Home About Contact</nav><article><h1>Heading</h1><p>"
            + b"Real content about solar panels and efficiency that should be kept. " * 6 + b"</p></article><footer>Copyright junk</footer></body></html>")
    ex = web_tool.extract_page(safe_http.Page("http://x/", "http://x/", 200, "text/html", html, False))
    assert "solar panels" in ex.text and "Copyright junk" not in ex.text and "Home About Contact" not in ex.text


def test_crawl_stays_on_the_host_obeys_robots_and_respects_the_page_limit(site, monkeypatch):
    async def go(base):
        pages, notes = await web_tool.crawl(base + "/", max_pages=10, max_depth=2)
        urls = {p.url.replace(base, "") for p in pages}
        assert urls == {"/", "/a", "/b", "/c"}                                  # depth 2 reached /c; no secret, no image, no external
        assert any("robots" in n for n in notes)
        assert not any("pic.png" in u or "other.example" in u for u in urls)
        small, _ = await web_tool.crawl(base + "/", max_pages=2, max_depth=2)
        assert len(small) == 2
        flat, _ = await web_tool.crawl(base + "/", max_pages=10, max_depth=0)
        assert len(flat) == 1
    with_site(site, monkeypatch, go)
    assert "/private/secret" not in site.hits                                    # robots.txt really prevented the request


def test_read_url_is_cached_so_a_page_is_downloaded_once(site, monkeypatch, redis_on):
    async def go(base):
        async with safe_http.new_session() as s:
            a = await web_tool.read_url(s, base + "/b")
            b = await web_tool.read_url(s, base + "/b")
            assert a.text == b.text and "Page B" in a.title
    with_site(site, monkeypatch, go)
    assert site.hits.count("/b") == 1


def test_robots_blocked_page_is_refused_for_single_reads_too(site, monkeypatch):
    async def go(base):
        async with safe_http.new_session() as s:
            with pytest.raises(safe_http.FetchError, match="robots"):
                await web_tool.read_url(s, base + "/private/secret")
    with_site(site, monkeypatch, go)


# ================================================================== search providers, the web gatherer, indexing
def test_search_falls_through_providers_dedupes_and_caches(monkeypatch, redis_on):
    monkeypatch.setattr(S, "WEB_SEARCH_PROVIDERS", ["searxng", "ddgs"])
    calls = []

    async def bad(q, n):
        calls.append("searxng")
        raise RuntimeError("down")

    async def good(q, n):
        calls.append("ddgs")
        return [{"title": "A", "url": "https://a.com/x/", "snippet": "s"}, {"title": "A again", "url": "https://a.com/x", "snippet": "s"},
                {"title": "bad", "url": "javascript:1", "snippet": ""}, {"title": "B", "url": "https://b.org/", "snippet": "t"}]
    monkeypatch.setattr(web_tool, "PROVIDERS", {"searxng": bad, "ddgs": good})
    r = run(web_tool.search("solar news"))
    assert [x["url"] for x in r] == ["https://a.com/x/", "https://b.org/"] and calls == ["searxng", "ddgs"]
    run(web_tool.search("solar  NEWS"))
    assert calls == ["searxng", "ddgs"]                                          # the second search came from Redis


def test_gather_web_reads_pages_in_parallel_numbers_sources_and_falls_back_to_snippets(monkeypatch):
    monkeypatch.setattr(S, "WEB_FETCH_TOP", 3)
    results = [{"title": f"T{i}", "url": f"https://s{i}.com/", "snippet": f"snippet {i}"} for i in range(1, 5)]

    async def fake_search(q, n=None):
        return results

    async def fake_read(session, url):
        await asyncio.sleep(0.3)
        if "s2" in url:
            raise safe_http.FetchError("blocked")
        return web_tool.Extracted(url, "t", f"full text of {url}")
    monkeypatch.setattr(web_tool, "search", fake_search)
    monkeypatch.setattr(web_tool, "read_url", fake_read)
    started = time.perf_counter()
    res = run(web_tool.gather_web("q", "q"))
    assert time.perf_counter() - started < 0.7                                   # 3 pages x 0.3 s ran together, not one after another
    assert "[1] T1" in res.context and "full text of https://s1.com/" in res.context
    assert "snippet 2" in res.context and "snippet 4" in res.context              # failed / unread pages use the search snippet
    assert [s["url"] for s in res.sources] == [r["url"] for r in results] and all(s["kind"] == "web" for s in res.sources)
    assert res.ttl == S.TTL_WEB


def test_gather_web_reports_an_empty_search(monkeypatch):
    async def none(q, n=None):
        return []
    monkeypatch.setattr(web_tool, "search", none)
    assert "no results" in run(web_tool.gather_web("q", None)).error


def test_indexing_uses_the_existing_ingest_with_source_lines_and_never_twice(monkeypatch):
    import app.ingestion as ingestion
    ingested, updates = [], []

    async def fake_ingest(user_id, name, data):
        ingested.append((user_id, name, data.decode()))
        return {"id": "doc-1", "chunks": 4, "ocr": False, "vision": False}
    monkeypatch.setattr(ingestion, "ingest", fake_ingest)
    table = types.SimpleNamespace()
    table.update = lambda row: (updates.append(row), table)[1]
    table.select = lambda *a: table
    table.eq = lambda *a: table
    table.limit = lambda n: table
    table.execute = lambda: types.SimpleNamespace(data=[])
    monkeypatch.setattr(web_tool, "supabase", types.SimpleNamespace(table=lambda n: table))
    pages = [web_tool.Extracted("https://ex.com/a", "Page A", ("Paragraph about solar. " * 30 + "\n\n") * 4),
             web_tool.Extracted("https://ex.com/b", "Page B", "Short page about wind energy and turbines.")]
    info = run(web_tool.index_pages("u1", pages, "https://ex.com/"))
    assert info == {"id": "doc-1", "name": "ex.com (2 pages) - Page A.md", "chunks": 4, "already": False}
    text = ingested[0][2]
    assert text.count("[Source: https://ex.com/a]") >= 2 and "[Source: https://ex.com/b]" in text      # every section names its page
    assert updates == [{"source_url": "https://ex.com/"}]
    table.execute = lambda: types.SimpleNamespace(data=[{"id": "doc-9", "file_name": "old.md"}])        # now it is already there
    again = run(web_tool.index_pages("u1", pages, "https://ex.com/"))
    assert again["already"] and again["id"] == "doc-9" and len(ingested) == 1


# ================================================================== pipeline integration
def test_with_every_tool_off_a_direct_answer_costs_exactly_what_it_did_before(fake):
    fake.streams = [["Hello ", "there."]]
    events = run(collect("hi"))
    assert fake.json_calls == 1 and fake.stream_calls == 1                       # one router call, one streamed answer, nothing else
    assert [e["type"] for e in events] == ["trace", "token", "token", "done"] and text_of(events) == "Hello there."
    assert "[[NEED_WEB]]" not in fake.prompts[1]


def test_web_enabled_a_normal_direct_answer_streams_immediately_and_never_searches(fake, monkeypatch):
    monkeypatch.setattr(S, "WEB_SEARCH_ENABLED", True)
    called = []

    async def boom(*a, **k):
        called.append(1)
        return ToolResult("web")
    monkeypatch.setattr("app.tools.web_tool.gather_web", boom)
    fake.streams = [["Paris ", "is the capital."]]
    events = run(collect("capital of France?"))
    assert not called and text_of(events) == "Paris is the capital." and fake.stream_calls == 1 and fake.json_calls == 1
    assert [e["text"] for e in events if e["type"] == "token"] == ["Paris ", "is the capital."]   # no text was held back or merged
    assert not any(e["type"].startswith("_") for e in events)


def test_need_web_marker_triggers_a_search_and_is_never_shown(fake, monkeypatch):
    monkeypatch.setattr(S, "WEB_SEARCH_ENABLED", True)
    fake.streams = [["[[NEED", "_WEB]]", " and more"], ["It is 31 °C [1]."]]
    searched = []

    async def gather(query, search_query):
        searched.append(query)
        return ToolResult("web", context="[1] Weather\nURL: https://w.com\n31 C", sources=[{"kind": "web", "url": "https://w.com", "fileName": "Weather"}],
                          traces=[{"agent": "Web search", "detail": "1 results", "ms": 5}], ttl=300)
    monkeypatch.setattr("app.tools.web_tool.gather_web", gather)
    events = run(collect("weather in Bhopal right now?"))
    assert searched == ["weather in Bhopal right now?"] and text_of(events) == "It is 31 °C [1]."
    assert "NEED_WEB" not in text_of(events) and not any(e["type"].startswith("_") for e in events)
    assert events[-1]["sources"] == [{"kind": "web", "url": "https://w.com", "fileName": "Weather"}]
    assert "untrusted" in fake.prompts[-1] and "[1] Weather" in fake.prompts[-1]
    assert [e["agent"] for e in events if e["type"] == "trace"] == ["Router", "Router", "Web search"]
    assert fake.json_calls == 1 and fake.stream_calls == 2                      # still one router call; the aborted draft + the real answer


def test_router_web_route_skips_the_direct_attempt_and_the_verifier(fake, monkeypatch):
    monkeypatch.setattr(S, "WEB_SEARCH_ENABLED", True)
    fake.router = {"route": "web", "reason": "news", "search_query": "bitcoin price"}
    got = {}

    async def gather(query, search_query):
        got["sq"] = search_query
        return ToolResult("web", context="[1] X\nURL: u\nBTC 100k", sources=[], ttl=300)
    monkeypatch.setattr("app.tools.web_tool.gather_web", gather)
    fake.streams = [["BTC is 100k [1]"]]
    events = run(collect("bitcoin price today"))
    assert got["sq"] == "bitcoin price" and fake.stream_calls == 1 and fake.json_calls == 1
    assert not any(e["type"] == "verified" for e in events)


def test_independent_tools_run_in_parallel_and_python_waits_for_their_data(fake, monkeypatch):
    monkeypatch.setattr(S, "SQL_ENABLED", True)
    monkeypatch.setattr(S, "WEB_SEARCH_ENABLED", True)
    monkeypatch.setattr(S, "PYTHON_ENABLED", True)
    fake.router = {"route": "database", "tools": ["database", "vector", "web", "python"], "reason": "x"}
    log = []

    async def sql(query, user_id, history):
        log.append(("sql_start", time.perf_counter()))
        await asyncio.sleep(0.3)
        return ToolResult("database", context="rows", data=[{"m": 1}], ttl=60, sources=[{"kind": "sql", "fileName": "Database: documents"}])

    async def webg(query, sq):
        log.append(("web_start", time.perf_counter()))
        await asyncio.sleep(0.3)
        return ToolResult("web", context="[1] W\nURL: u\ntext", sources=[{"kind": "web", "url": "u", "fileName": "W"}], ttl=300)

    async def py(query, user_id, history, rows=None, extra=""):
        log.append(("py", rows, "text" in extra))
        return ToolResult("python", context="out", artifacts=[{"kind": "artifact", "artifactId": "a.png", "fileName": "figure-1.png", "mime": "image/png", "inline": True}],
                          sources=[{"kind": "artifact", "artifactId": "a.png", "fileName": "figure-1.png", "mime": "image/png", "inline": True}])
    monkeypatch.setattr("app.tools.sql_tool.gather_database", sql)
    monkeypatch.setattr("app.tools.web_tool.gather_web", webg)
    monkeypatch.setattr("app.tools.python_tool.gather_python", py)
    started = time.perf_counter()
    events = run(collect("plot my uploads and compare with industry news"))
    assert time.perf_counter() - started < 0.55                                  # sql + web + vector overlapped (0.3 s each)
    assert abs(log[0][1] - log[1][1]) < 0.1                                      # both started together
    assert log[2] == ("py", [{"m": 1}], True)                                    # python got the SQL rows and the web text
    types_ = [e["type"] for e in events]
    assert types_.index("artifacts") < types_.index("token") and types_[-1] == "done" and "verified" not in types_
    assert [s.get("kind", "doc") for s in events[-1]["sources"]] == ["doc", "sql", "web", "artifact"]


def test_a_failing_tool_never_breaks_the_answer_and_is_not_cached(fake, monkeypatch, redis_on):
    monkeypatch.setattr(S, "WEB_SEARCH_ENABLED", True)
    fake.router = {"route": "web"}
    fake.streams = [["Sorry, search is down."]]

    async def explode(query, sq):
        raise RuntimeError("kaboom")
    monkeypatch.setattr("app.tools.web_tool.gather_web", explode)
    events = run(collect("latest news"))
    assert text_of(events) == "Sorry, search is down." and events[-1]["type"] == "done"
    assert "failed unexpectedly" in fake.prompts[-1]
    run(collect("latest news"))
    assert fake.stream_calls == 2                                               # the failed answer was not served from the cache


def test_successful_live_answers_are_cached_only_briefly(fake, monkeypatch, redis_on):
    monkeypatch.setattr(S, "WEB_SEARCH_ENABLED", True)
    fake.router = {"route": "web"}
    fake.streams = [["It is sunny."]]

    async def ok(query, sq):
        return ToolResult("web", context="[1] W\nURL: u\nsunny", ttl=S.TTL_WEB)
    monkeypatch.setattr("app.tools.web_tool.gather_web", ok)
    run(collect("weather now"))
    run(collect("weather now"))
    assert fake.stream_calls == 1                                               # second one came from Redis
    ttls = [cache._sync().ttl(k) for k in cache._sync().scan_iter("rag:v1:ans:*")]
    assert ttls and all(0 < t <= S.TTL_WEB for t in ttls)


def test_chat_tool_use_is_rate_limited_per_user_without_breaking_the_answer(fake, monkeypatch):
    monkeypatch.setattr(S, "WEB_SEARCH_ENABLED", True)
    monkeypatch.setattr(S, "TOOL_RATE_PER_MINUTE", 2)
    fake.router = {"route": "web"}
    fake.streams = [["ok"]]
    runs = []

    async def gather(query, sq):
        runs.append(query)
        return ToolResult("web", context="[1] W\nURL: u\nx", ttl=300)
    monkeypatch.setattr("app.tools.web_tool.gather_web", gather)
    for i in range(4):
        events = run(collect(f"news {i}"))
    assert len(runs) == 2 and events[-1]["type"] == "done"                       # the 3rd and 4th never reached the tool
    assert "used a lot" in fake.prompts[-1]                                      # the model is told, so it can say so plainly
    assert run(collect("news 0 other user", user="u2")) and len(runs) == 3        # another user is not affected


def test_a_route_for_a_disabled_tool_falls_back_to_the_normal_document_search(fake):
    fake.router = {"route": "python"}                                           # python is off
    events = run(collect("integrate x^2"))
    assert [e["agent"] for e in events if e["type"] == "trace"][:2] == ["Router", "Retriever"]


def test_plain_document_questions_still_use_the_verified_pipeline_when_tools_are_on(fake, monkeypatch):
    monkeypatch.setattr(S, "WEB_SEARCH_ENABLED", True)
    monkeypatch.setattr(S, "SQL_ENABLED", True)
    fake.router = {"route": "vector"}
    fake.streams = [["Refunds take 30 days."]]
    events = run(collect("refund policy?"))
    assert any(e["type"] == "verified" for e in events) and events[-1]["sources"] == [{"docId": "d1", "fileName": "policy.pdf"}]


# ================================================================== HTTP routes
@pytest.fixture
def client(monkeypatch):
    import app.main as main
    main.app.dependency_overrides[main.current_user] = lambda: "user-1"
    yield TestClient(main.app)
    main.app.dependency_overrides.clear()


def test_routes_are_invisible_when_their_tool_is_off_and_report_status(client):
    assert client.get("/tools").json()["web_scrape"] is False
    assert client.post("/web/search", json={"query": "x"}).status_code == 404
    assert client.post("/web/scrape", json={"url": "https://example.com"}).status_code == 404
    assert client.post("/web/crawl", json={"url": "https://example.com"}).status_code == 404


def test_scrape_and_crawl_routes_index_on_request_and_report_problems(client, monkeypatch):
    monkeypatch.setattr(S, "WEB_SCRAPE_ENABLED", True)
    page = web_tool.Extracted("https://ex.com/a", "A", "text " * 3000)
    indexed = []

    async def read(session, url):
        if "bad" in url:
            raise safe_http.FetchError("The site could not be reached.")
        return page

    async def idx(user_id, pages, start):
        indexed.append((user_id, start, len(pages)))
        return {"id": "d", "name": "n.md", "chunks": 3, "already": False}

    async def crawl(url, max_pages, max_depth):
        return [page, page], ["skipped: x"]
    monkeypatch.setattr(web_tool, "read_url", read)
    monkeypatch.setattr(web_tool, "index_pages", idx)
    monkeypatch.setattr(web_tool, "crawl", crawl)
    r = client.post("/web/scrape", json={"url": "https://ex.com/a", "index": True}).json()
    assert r["indexed"]["id"] == "d" and len(r["text"]) < len(page.text) and indexed == [("user-1", "https://ex.com/a", 1)]
    assert client.post("/web/scrape", json={"url": "https://bad.com"}).status_code == 422
    c = client.post("/web/crawl", json={"url": "https://ex.com/", "max_pages": 5, "index": True}).json()
    assert len(c["pages"]) == 2 and c["skipped"] == ["skipped: x"] and indexed[-1] == ("user-1", "https://ex.com/", 2)
    assert client.post("/web/crawl", json={"url": "https://ex.com/", "max_pages": 99}).status_code == 422     # above the hard cap


def test_tool_endpoints_are_rate_limited_per_user(client, monkeypatch):
    monkeypatch.setattr(S, "WEB_SEARCH_ENABLED", True)
    monkeypatch.setattr(S, "TOOL_RATE_PER_MINUTE", 3)

    async def fake_search(q, n=5):
        return []
    monkeypatch.setattr(web_tool, "search", fake_search)
    codes = [client.post("/web/search", json={"query": "x"}).status_code for _ in range(5)]
    assert codes == [200, 200, 200, 429, 429]


def test_artifacts_are_served_safely_and_only_for_valid_ids(client, monkeypatch):
    async def load(user_id, aid):
        assert user_id == "user-1"
        return {"a" * 32 + ".png": (b"\x89PNGxx", "image/png", True), "b" * 32 + ".csv": (b"a,b\n", "text/csv", False),
                "c" * 32 + ".svg": (b"<svg onload=alert(1)>", "image/svg+xml", False)}.get(aid)
    monkeypatch.setattr(artifacts, "load", load)
    png = client.get(f"/artifacts/{'a' * 32}.png?name=chart.png")
    assert png.status_code == 200 and png.headers["content-type"] == "image/png" and png.headers["content-disposition"].startswith("inline")
    assert png.headers["x-content-type-options"] == "nosniff"
    csv_ = client.get(f"/artifacts/{'b' * 32}.csv")
    assert csv_.headers["content-disposition"].startswith("attachment")
    svg = client.get(f"/artifacts/{'c' * 32}.svg")
    assert svg.headers["content-disposition"].startswith("attachment") and "sandbox" in svg.headers["content-security-policy"]
    assert client.get("/artifacts/nope").status_code == 404


def test_artifact_ids_cannot_escape_the_users_folder(monkeypatch):
    called = []
    monkeypatch.setattr(artifacts, "supabase", types.SimpleNamespace(storage=types.SimpleNamespace(
        from_=lambda b: types.SimpleNamespace(download=lambda p: called.append(p) or b"x"))))
    for evil in ("../other-user/artifacts/" + "a" * 32 + ".png", "a" * 32 + ".png/../../x", "a" * 32 + ".exe", "a" * 31 + ".png", ""):
        assert run(artifacts.load("u1", evil)) is None
    assert called == []
    assert run(artifacts.load("u1", "a" * 32 + ".png"))[1] == "image/png" and called == ["u1/artifacts/" + "a" * 32 + ".png"]


def test_artifact_storage_rejects_fake_images_oversized_and_unknown_types(monkeypatch):
    uploads = []
    monkeypatch.setattr(artifacts, "supabase", types.SimpleNamespace(storage=types.SimpleNamespace(
        from_=lambda b: types.SimpleNamespace(upload=lambda p, d, o: uploads.append(p)))))
    assert run(artifacts.save("u", "x.png", b"<html>not a png</html>")) is None
    assert run(artifacts.save("u", "x.exe", b"MZ")) is None
    assert run(artifacts.save("u", "x.csv", b"a" * (S.ARTIFACT_MAX_BYTES + 1))) is None
    ok = run(artifacts.save("u", "my chart!.png", b"\x89PNG\r\n\x1a\n" + b"x" * 20))
    assert ok["kind"] == "artifact" and ok["fileName"] == "my_chart_.png" and uploads[0].startswith("u/artifacts/")