"""Latency benchmark for NORMAL chat turns (direct answers and document questions), before vs after the optional tools.

  python tests/bench_latency.py --backend /path/to/backend --tools off      # run once against the ORIGINAL code
  python tests/bench_latency.py --backend . --tools off                     # the new code, every tool off (the default)
  python tests/bench_latency.py --backend . --tools on                      # the new code, every tool switched on

Model, database and Pinecone calls are replaced by fakes, so what is measured is OUR code. Two modes:
  --sim 0     zero-latency fakes: the pure per-query overhead of the pipeline code (microseconds)
  --sim 1     fakes with realistic delays (router 300 ms, first token 250 ms, 15 ms per token): what the user feels
Against your real stack:  python tests/bench_latency.py --live http://localhost:8000 --token <Supabase access token> --runs 5
(not collected by pytest: the file name does not start with test_)
"""
import argparse, asyncio, json, os, statistics, sys, time


def pct(xs, p):
    xs = sorted(xs)
    return xs[min(len(xs) - 1, int(len(xs) * p))]


def summary(label, xs):
    return f"{label:<26} mean {statistics.mean(xs):9.3f} ms   p50 {pct(xs, .5):9.3f}   p95 {pct(xs, .95):9.3f}"


async def offline(args):
    os.environ.update(GEMINI_API_KEY="t", GROQ_API_KEY="t", SUPABASE_URL="http://localhost:54321", SUPABASE_SERVICE_ROLE_KEY="a.b.c",
                      PINECONE_API_KEY="t", PINECONE_INDEX="t", REDIS_URL="")
    if args.tools == "on":
        os.environ.update(ENABLE_SQL_TOOL="true", SQL_ALLOWED_TABLES="documents", ENABLE_PYTHON_TOOL="true", SANDBOX_URL="http://sandbox:8765",
                          ENABLE_WEB_SEARCH="true", ENABLE_WEB_SCRAPE="true")
    sys.path.insert(0, os.path.abspath(args.backend))
    import pinecone
    pinecone.Pinecone.Index = lambda self, *a, **k: type("FakeIndex", (), {})()
    import app.pipeline as pipeline, app.agents.router as router
    from app.config import Reply
    from app.agents.retriever import Chunk
    sim = args.sim

    class Fake:
        def __init__(self, route):
            self.route = route

        async def acomplete(self, prompt):
            if sim:
                await asyncio.sleep(0.3)
            if "Classify the user" in prompt:
                return Reply(json.dumps({"route": self.route, "reason": "bench"}))
            return Reply(json.dumps({"grounded": True, "unsupported": []}))

        async def astream(self, prompt):
            if sim:
                await asyncio.sleep(0.25)
            for i in range(15):
                if sim:
                    await asyncio.sleep(0.015)
                yield ("token", f"word{i} ")

    async def retrieve(query, user_id, top_k=5, history=None):
        if sim:
            await asyncio.sleep(0.15)
        return [Chunk("Refunds take 30 days.", "d1", "policy.pdf", 0.9)], [query]
    pipeline.retrieve = retrieve

    print(f"backend={args.backend}  tools={args.tools}  sim={sim}  runs={args.runs}")
    for route in ("direct", "vector"):
        fake = Fake(route)
        pipeline.llm = fake
        router.llm = fake
        ttft, total = [], []
        for i in range(args.runs + 5):                     # 5 warm-up runs are discarded
            t0 = time.perf_counter()
            first = None
            async for ev in pipeline._run_pipeline(f"question number {i}", "bench-user", None):
                if first is None and ev["type"] == "token":
                    first = time.perf_counter() - t0
            if i >= 5:
                ttft.append(first * 1000)
                total.append((time.perf_counter() - t0) * 1000)
        print(summary(f"{route}: first token", ttft))
        print(summary(f"{route}: full answer", total))


def live(args):
    import httpx
    queries = ["Hello! What can you do?", "What is the capital of Japan?", "Summarise my uploaded documents in two lines."]
    print(f"live: {args.live}  runs={args.runs}")
    with httpx.Client(timeout=120) as http:
        for q in queries:
            ttft, total = [], []
            for _ in range(args.runs):
                t0, first = time.perf_counter(), None
                with http.stream("POST", f"{args.live}/chat", headers={"Authorization": f"Bearer {args.token}"}, json={"query": q + f" ({time.time()})"}) as r:
                    for line in r.iter_lines():
                        if line and first is None and json.loads(line).get("type") == "token":
                            first = time.perf_counter() - t0
                total.append((time.perf_counter() - t0) * 1000)
                ttft.append((first or 0) * 1000)
            print(f"\n{q}\n  " + summary("first token", ttft) + "\n  " + summary("full answer", total))


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--backend", default=".")
    ap.add_argument("--tools", choices=["off", "on"], default="off")
    ap.add_argument("--sim", type=int, choices=[0, 1], default=0)
    ap.add_argument("--runs", type=int, default=300)
    ap.add_argument("--live")
    ap.add_argument("--token")
    a = ap.parse_args()
    live(a) if a.live else asyncio.run(offline(a))