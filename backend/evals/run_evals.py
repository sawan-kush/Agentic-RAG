"""
RAG eval harness for the Cognix / Agentic-RAG backend.

Put this file and rag_eval_dataset.json in  backend/evals/  and run from  backend/ .
Log in once per terminal window (PowerShell shown; use `export` on Git Bash / Mac):

    $env:EVAL_EMAIL="you@mail.com"; $env:EVAL_PASSWORD="your-password"      (or set EVAL_TOKEN)

Common runs
    python evals/run_evals.py --limit 5                    smoke test
    python evals/run_evals.py --sample 20 --tag s20 --delay 4   20 questions spread over all 5 documents
    python evals/run_evals.py --tag baseline               full run, saved as results_baseline.*
    python evals/run_evals.py --tag no_rerank              run again after changing your system
    python evals/run_evals.py --compare baseline no_rerank before/after table (ablation)
    python evals/run_evals.py --repeat 3 --limit 30        run-to-run stability
    python evals/run_evals.py --cache-test                 Redis cache speed-up (needs ANSWER_CACHE_TTL=3600)
    python evals/run_evals.py --min-correctness 0.7 --min-recall3 0.8 --max-hallucination 0.2   pass/fail gate (CI)
    python evals/run_evals.py --no-judge                   no LLM judge (rough word-overlap scoring)

Metrics (all retrieval metrics are DOCUMENT-level, because the API returns source files, not chunks)
    Recall@1 / Recall@3 / MRR   where the expected document(s) rank in the answer's source list
    Correctness                 LLM judge vs ground truth (1 / 0.5 / 0)
    Grounded rate               the pipeline's own verifier verdict (faithfulness proxy)
    Refusal precision / recall  on unanswerable + false-premise questions
    Hallucination rate          confident invented answers
    p50 / p95 latency           end-to-end seconds (cache hits excluded)
    Failure taxonomy            why each wrong answer was wrong
    Stability                   agreement between repeated runs of the same question
"""
import argparse, asyncio, csv, json, os, re, statistics, sys, time
from collections import Counter, defaultdict
from pathlib import Path

import aiohttp
from dotenv import load_dotenv

HERE = Path(__file__).resolve().parent
load_dotenv(HERE.parent / ".env")
BASE_URL = os.getenv("EVAL_API_URL", "http://localhost:8000")
DATASET = HERE / "rag_eval_dataset.json"


def paths(tag):
    s = f"_{tag}" if tag else ""
    return HERE / f"results{s}.jsonl", HERE / f"results{s}.csv", HERE / f"report{s}.md"


# ----------------------------------------------------------------- login
async def login(session):
    email, pw = os.getenv("EVAL_EMAIL"), os.getenv("EVAL_PASSWORD")
    url = os.getenv("SUPABASE_URL")
    key = os.getenv("SUPABASE_ANON_KEY") or os.getenv("SUPABASE_SERVICE_ROLE_KEY")
    if not (email and pw and url and key):
        return None
    async with session.post(f"{url}/auth/v1/token?grant_type=password", json={"email": email, "password": pw},
                            headers={"apikey": key, "Content-Type": "application/json"}) as r:
        data = await r.json()
        if r.status != 200:
            sys.exit(f"Login failed: {data.get('msg') or data.get('error_description') or data}")
        return data["access_token"]


# ----------------------------------------------------------------- talking to /chat
async def ask(session, token, question):
    t0 = time.perf_counter()
    out = dict(answer="", sources=[], grounded=None, unsupported=None, traces=[], cache_hit=False, error=None)
    try:
        async with session.post(f"{BASE_URL}/chat", json={"query": question},
                                headers={"Authorization": f"Bearer {token}"},
                                timeout=aiohttp.ClientTimeout(total=180)) as r:
            if r.status != 200:
                out["error"] = f"HTTP {r.status}: {(await r.text())[:200]}"
                return {**out, "seconds": round(time.perf_counter() - t0, 2)}
            parts = []
            async for raw in r.content:
                line = raw.decode("utf-8", "ignore").strip()
                if not line:
                    continue
                ev = json.loads(line)
                k = ev.get("type")
                if k == "token":
                    parts.append(ev["text"])
                elif k == "replace":
                    parts = [ev["text"]]
                elif k == "trace":
                    out["traces"].append(f'{ev["agent"]}: {ev["detail"]}')
                    if ev["agent"] == "Cache":
                        out["cache_hit"] = True
                elif k == "verified":
                    out["grounded"], out["unsupported"] = ev.get("grounded"), ev.get("unsupported")
                elif k == "done":
                    out["sources"] = [s.get("fileName", "") for s in ev.get("sources", [])]
            out["answer"] = "".join(parts).strip()
            if out["answer"].lower().startswith(PIPE_ERR):
                out["error"] = "Pipeline error: " + out["answer"][:80]
    except Exception as e:
        out["error"] = f"{type(e).__name__}: {e}"
    return {**out, "seconds": round(time.perf_counter() - t0, 2)}


# ----------------------------------------------------------------- retrieval metrics (document level)
def norm(s):
    return re.sub(r"[^a-z0-9]", "", s.lower().rsplit(".", 1)[0])

def doc_rank(expected, got_files):
    """For each expected doc, its 1-based rank in the returned sources (None if absent)."""
    have = [norm(f) for f in got_files]
    ranks = []
    for e in expected.split(" + "):
        w = norm(e)
        pos = next((i + 1 for i, h in enumerate(have) if h and (w in h or h in w)), None)
        ranks.append(pos)
    return ranks

def retrieval_scores(expected, got_files):
    ranks = doc_rank(expected, got_files)
    found = [r for r in ranks if r]
    return dict(
        retrieval_hit=len(found) == len(ranks),
        recall_at_1=sum(1 for r in ranks if r and r <= 1) / len(ranks),
        recall_at_3=sum(1 for r in ranks if r and r <= 3) / len(ranks),
        rr=(1 / min(found)) if found else 0.0)


# ----------------------------------------------------------------- scoring
ABSTAIN_RE = re.compile(r"(couldn'?t|could not|can ?not|can'?t|unable to|no information|not (mentioned|stated|provided|covered|available|listed|given)|doesn'?t (mention|say|specify|list|provide)|does not (mention|say|specify|list|provide)|not in (the|your) (uploaded )?documents)", re.I)

def lexical_score(truth, answer):
    stop = set("the a an of and or to in on for is are was were be by with as at from that this it its which what who how".split())
    tw = {w for w in re.findall(r"[a-z0-9\.]+", truth.lower()) if w not in stop and len(w) > 1}
    aw = set(re.findall(r"[a-z0-9\.]+", answer.lower()))
    r = len(tw & aw) / len(tw) if tw else 0.0
    return 1.0 if r >= 0.7 else 0.5 if r >= 0.4 else 0.0

JUDGE_PROMPT = """You are a strict grader for a RAG system.
Question: {q}
Ground-truth answer (from the documents): {truth}
Question is answerable from the documents: {ans}
System answer: {a}

Return ONLY JSON: {{"correctness": 1 | 0.5 | 0, "abstained": true | false, "hallucinated": true | false, "reason": "<=20 words"}}
- correctness 1 = same facts as the ground truth (wording may differ, extra harmless detail is fine); 0.5 = partly right or missing a key fact; 0 = wrong, empty or contradicts it.
- For an UNANSWERABLE question the correct behaviour is to say the documents do not contain it (or to correct a false premise). Give correctness 1 only if the system does that; 0 if it invents an answer.
- abstained = the system says it cannot find / the documents do not say.
- hallucinated = the system states specific facts that contradict the ground truth or that are not supported by it (for an unanswerable question: any confident specific answer counts)."""

async def judge(groq, model, d, answer):
    try:
        r = await groq.chat.completions.create(model=model, temperature=0, messages=[{"role": "user", "content": JUDGE_PROMPT.format(
            q=d["question"], truth=d["expected_answer"], ans=d["answerable"], a=answer or "(empty)")}])
        j = json.loads(re.search(r"\{.*\}", r.choices[0].message.content, re.S).group(0))
        return float(j["correctness"]), bool(j["abstained"]), bool(j["hallucinated"]), str(j.get("reason", ""))
    except Exception as e:
        return None, None, None, f"judge error: {type(e).__name__}"

async def score_one(session, token, d, groq, model):
    res = await ask(session, token, d["question"])
    row = {**d, **res, "correctness": None, "abstained": None, "hallucinated": None, "judge_reason": "",
           "retrieval_hit": None, "recall_at_1": None, "recall_at_3": None, "rr": None, "failure_type": ""}
    if res["error"]:
        row["failure_type"] = "Request error"
        return row
    if d["answerable"]:
        row.update(retrieval_scores(d["source_document"], res["sources"]))
    if groq:
        c, ab, hal, why = await judge(groq, model, d, res["answer"])
        row.update(correctness=c, abstained=ab, hallucinated=hal, judge_reason=why)
    else:
        ab = bool(ABSTAIN_RE.search(res["answer"])) and len(res["answer"]) < 400
        c = (1.0 if ab else 0.0) if not d["answerable"] else lexical_score(d["expected_answer"], res["answer"])
        row.update(correctness=c, abstained=ab, hallucinated=(not ab) if not d["answerable"] else None)
    row["failure_type"] = failure_type(row)
    return row

def failure_type(r):
    if r["correctness"] is None or r["correctness"] >= 1:
        return ""
    if not r["answerable"]:
        return "Hallucinated answer to unanswerable question"
    if not r["retrieval_hit"]:
        return "Retrieval miss (expected document not returned)"
    if r["abstained"]:
        return "Over-refusal (said not found, but it was in the documents)"
    if r["hallucinated"]:
        return "Hallucination / contradicts source"
    return "Incomplete or wrong reasoning (right document retrieved)"


# ----------------------------------------------------------------- metrics + report
PIPE_ERR = "something went wrong while answering"

def is_err(r):
    return bool(r.get("error")) or (r.get("answer") or "").strip().lower().startswith(PIPE_ERR)

def degraded(r):
    """The pipeline's router/LLM was rate-limited, so this answer is not a fair measurement."""
    return any("router unavailable" in t for t in r.get("traces", []))

def from_docs(r):
    """Answer used the uploaded documents: sources returned and no general-knowledge / web fallback."""
    fb = any("general knowledge" in t or "web" in t.lower() for t in r.get("traces", []))
    return bool(r.get("sources")) and not fb

def avg(xs):
    xs = [x for x in xs if x is not None]
    return sum(xs) / len(xs) if xs else None

def pct_list(xs):
    xs = sorted(xs)
    if not xs:
        return None, None
    p95 = xs[min(len(xs) - 1, int(round(0.95 * (len(xs) - 1))))]
    return statistics.median(xs), p95

def metrics(rows):
    ok = [r for r in rows if not is_err(r)]
    ans = [r for r in ok if r["answerable"]]
    una = [r for r in ok if not r["answerable"]]
    pred_ab = [r for r in ok if r["abstained"]]
    tp = [r for r in pred_ab if not r["answerable"]]
    p50, p95 = pct_list([r["seconds"] for r in ok if not r["cache_hit"]])
    cons = [r["consistency"] for r in ok if r.get("consistency") is not None]
    stab = [r["stable"] for r in ok if r.get("stable") is not None]
    return {
        "questions": len(rows), "errors": len(rows) - len(ok), "cache_hits": sum(r["cache_hit"] for r in rows),
        "degraded": sum(degraded(r) for r in rows),
        "correctness": avg([r["correctness"] for r in ans]),
        "correct_from_docs": avg([r["correctness"] == 1 and from_docs(r) for r in ans if r["correctness"] is not None]),
        "general_knowledge_rate": avg([not from_docs(r) for r in ans]),
        "fully_correct": avg([r["correctness"] == 1 for r in ans if r["correctness"] is not None]),
        "recall@1": avg([r["recall_at_1"] for r in ans]), "recall@3": avg([r["recall_at_3"] for r in ans]),
        "mrr": avg([r["rr"] for r in ans]),
        "grounded_rate": avg([r["grounded"] is True for r in ans]),
        "hallucination_answerable": avg([bool(r["hallucinated"]) for r in ans if r["hallucinated"] is not None]),
        "hallucination_unanswerable": avg([bool(r["hallucinated"]) for r in una if r["hallucinated"] is not None]),
        "refusal_precision": (len(tp) / len(pred_ab)) if pred_ab else None,
        "refusal_recall": (len(tp) / len(una)) if una else None,
        "latency_p50_s": p50, "latency_p95_s": p95,
        "consistency": avg(cons), "stable_rate": avg(stab),
    }

def fmt(v, pct=True):
    if v is None:
        return "n/a"
    return f"{100 * v:.1f}%" if pct else f"{v:.2f}"

def report(rows, tag):
    m = metrics(rows)
    md = [f"# RAG eval report{' - ' + tag if tag else ''}",
          f"Questions: {m['questions']} | errors: {m['errors']} | rate-limited (degraded) answers: {m['degraded']} | cache hits: {m['cache_hits']}", ""]
    if m["errors"] or m["degraded"]:
        md += [f"> WARNING: {m['errors'] + m['degraded']} questions hit API errors or rate limits. Scores below are NOT reliable until you re-run them (use --resume after the quota resets).", ""]
    if m["cache_hits"]:
        md += ["> WARNING: some answers came from the Redis cache. Set ANSWER_CACHE_TTL=1 and re-run.", ""]
    md += ["## Retrieval (document level, answerable questions)",
           f"- Recall@1: {fmt(m['recall@1'])}", f"- Recall@3: {fmt(m['recall@3'])}", f"- MRR: {fmt(m['mrr'], False)}", "",
           "## Answer quality",
           f"- Correctness (avg): {fmt(m['correctness'], False)}  |  fully correct: {fmt(m['fully_correct'])}",
           f"- Correct AND answered from your documents: {fmt(m['correct_from_docs'])}  (the honest number)",
           f"- Answerable questions answered with general knowledge / web instead of documents: {fmt(m['general_knowledge_rate'])}",
           f"- Verifier-grounded answers (faithfulness proxy): {fmt(m['grounded_rate'])}",
           f"- Hallucination on answerable questions: {fmt(m['hallucination_answerable'])}", "",
           "## Hallucination handling (unanswerable + false premise)",
           f"- Refusal recall (unanswerable questions correctly declined): {fmt(m['refusal_recall'])}",
           f"- Refusal precision (refusals that were justified): {fmt(m['refusal_precision'])}",
           f"- Hallucination rate on unanswerable: {fmt(m['hallucination_unanswerable'])}", "",
           "## Latency (cache hits excluded)",
           f"- p50: {fmt(m['latency_p50_s'], False)} s  |  p95: {fmt(m['latency_p95_s'], False)} s", ""]
    if m["consistency"] is not None:
        md += ["## Stability across repeated runs",
               f"- Answer agreement: {fmt(m['consistency'])}  |  questions with identical correctness every run: {fmt(m['stable_rate'])}", ""]
    for label, key in [("question type", "question_type"), ("difficulty", "difficulty")]:
        md += [f"## Correctness by {label}", "| group | n | avg correctness |", "|---|---|---|"]
        g = defaultdict(list)
        for r in rows:
            if r["correctness"] is not None:
                g[r[key]].append(r["correctness"])
        md += [f"| {k} | {len(v)} | {sum(v) / len(v):.2f} |" for k, v in sorted(g.items())] + [""]
    md += ["## Correctness and Recall@3 by source document", "| source | n | correctness | recall@3 |", "|---|---|---|---|"]
    g = defaultdict(list)
    for r in rows:
        if r["answerable"] and r["correctness"] is not None:
            g[r["source_document"].split(" + ")[0]].append(r)
    md += [f"| {k[:48]} | {len(v)} | {avg([x['correctness'] for x in v]):.2f} | {fmt(avg([x['recall_at_3'] for x in v]))} |" for k, v in sorted(g.items())] + [""]
    ft = Counter(r["failure_type"] for r in rows if r["failure_type"])
    md += ["## Failure taxonomy", *([f"- {k}: {v}" for k, v in ft.most_common()] or ["- none"]), "", "## Worst answers (correctness 0)", ""]
    for r in [r for r in rows if r["correctness"] == 0][:25]:
        md.append(f"- **{r['id']}** [{r['failure_type']}] {r['question']}\n  - expected: {r['expected_answer'][:160]}\n  - got: {r['answer'][:160]}")
    return "\n".join(md), m

def stratified(data, n):
    """n questions spread evenly over the source documents; each document gets one unanswerable question when possible."""
    groups = defaultdict(list)
    for d in data:
        groups[d["source_document"].split(" + ")[0]].append(d)
    keys = sorted(groups)
    per, extra = divmod(n, len(keys))
    pick = []
    for gi, k in enumerate(keys):
        q = per + (1 if gi < extra else 0)
        una = [d for d in groups[k] if not d["answerable"]]
        ans = [d for d in groups[k] if d["answerable"]]
        chosen = una[:1] if (una and q >= 2) else []
        need = q - len(chosen)
        step = len(ans) / max(need, 1)
        chosen += [ans[int(i * step)] for i in range(min(need, len(ans)))]
        pick += chosen
    return sorted(pick, key=lambda d: d["id"])

def compare(a, b, sample=None):
    ra, rb = paths(a)[0], paths(b)[0]
    keep = {d["id"] for d in stratified(json.loads(DATASET.read_text(encoding="utf-8")), sample)} if sample else None
    load = lambda p: [r for r in (json.loads(l) for l in p.read_text(encoding="utf-8").splitlines()) if keep is None or r["id"] in keep]
    ma, mb = metrics(load(ra)), metrics(load(rb))
    lines = [f"# Comparison: {a} -> {b}", "| metric | " + a + " | " + b + " | change |", "|---|---|---|---|"]
    for k in ma:
        if k in ("questions", "errors", "cache_hits", "degraded"):
            continue
        va, vb = ma[k], mb[k]
        if va is None or vb is None:
            continue
        sec = k.startswith("latency") or k == "mrr"
        d = (vb - va) if sec else 100 * (vb - va)
        lines.append(f"| {k} | {fmt(va, False) if sec else fmt(va)} | {fmt(vb, False) if sec else fmt(vb)} | {d:+.2f}{'' if sec else ' pts'} |")
    out = "\n".join(lines)
    (HERE / f"compare_{a}_vs_{b}.md").write_text(out, encoding="utf-8")
    print(out)


# ----------------------------------------------------------------- modes
def jaccard(a, b):
    A, B = set(re.findall(r"\w+", a.lower())), set(re.findall(r"\w+", b.lower()))
    return len(A & B) / len(A | B) if A | B else 1.0

async def cache_test(session, token, data, n=10):
    print("Cache test: asking each question twice in a row. Needs ANSWER_CACHE_TTL=3600 in .env (not 1).")
    cold, warm, hits = [], [], 0
    for d in [x for x in data if x["answerable"]][:n]:
        a = await ask(session, token, d["question"]); b = await ask(session, token, d["question"])
        if a["error"] or b["error"]:
            continue
        if not a["cache_hit"]:
            cold.append(a["seconds"])
        warm.append(b["seconds"]); hits += b["cache_hit"]
        print(f"{d['id']} first={a['seconds']}s second={b['seconds']}s cache_hit={b['cache_hit']}")
    if cold and warm:
        c, w = statistics.median(cold), statistics.median(warm)
        print(f"\nCold p50 {c:.2f}s | warm p50 {w:.2f}s | speed-up {c / max(w, 0.001):.1f}x | second-ask cache hits {hits}/{len(warm)}")

async def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--limit", type=int); ap.add_argument("--no-judge", action="store_true")
    ap.add_argument("--resume", action="store_true"); ap.add_argument("--delay", type=float, default=1.0)
    ap.add_argument("--only-type"); ap.add_argument("--repeat", type=int, default=1)
    ap.add_argument("--tag", default=""); ap.add_argument("--compare", nargs=2, metavar=("A", "B"))
    ap.add_argument("--cache-test", action="store_true")
    ap.add_argument("--judge-model", help="Groq model used ONLY for judging (e.g. llama-3.1-8b-instant) so it does not share the backend's token budget")
    ap.add_argument("--sample", type=int, help="run N questions spread over all documents (e.g. 20); with --compare it filters old runs to the same N")
    ap.add_argument("--min-correctness", type=float); ap.add_argument("--min-recall3", type=float)
    ap.add_argument("--max-hallucination", type=float)
    args = ap.parse_args()

    if args.compare:
        return compare(*args.compare, sample=args.sample)

    data = json.loads(DATASET.read_text(encoding="utf-8"))
    if args.only_type:
        data = [d for d in data if d["question_type"] == args.only_type]
    if args.sample:
        data = stratified(data, args.sample)
    if args.limit:
        data = data[: args.limit]
    out_jsonl, out_csv, out_md = paths(args.tag)

    done = {}
    if args.resume and out_jsonl.exists():
        old = [json.loads(l) for l in out_jsonl.read_text(encoding="utf-8").splitlines()]
        done = {r["id"]: r for r in old if not is_err(r) and not degraded(r)}  # failed / rate-limited rows are retried
        out_jsonl.write_text("".join(json.dumps(r, ensure_ascii=False) + "\n" for r in done.values()), encoding="utf-8")
        print(f"Resuming: keeping {len(done)} good answers, retrying the rest.")

    groq = model = None
    if not args.no_judge and not args.cache_test:
        from groq import AsyncGroq
        groq = AsyncGroq(api_key=os.environ["GROQ_API_KEY"])
        model = args.judge_model or os.getenv("EVAL_JUDGE_MODEL") or os.getenv("GROQ_MODEL", "").strip() or "openai/gpt-oss-120b"

    rows = []
    bad_streak = 0
    async with aiohttp.ClientSession() as session:
        token = os.getenv("EVAL_TOKEN") or await login(session)
        if not token:
            sys.exit("No login found. Set EVAL_EMAIL and EVAL_PASSWORD (or EVAL_TOKEN).")
        if args.cache_test:
            return await cache_test(session, token, data)
        with out_jsonl.open("a" if args.resume else "w", encoding="utf-8") as f:
            for i, d in enumerate(data, 1):
                if d["id"] in done:
                    rows.append(done[d["id"]]); continue
                runs = []
                for k in range(args.repeat):
                    r = await score_one(session, token, d, groq, model)
                    if r["error"] and "401" in r["error"]:  # login expired: sign in again, retry once
                        new = await login(session)
                        if not new:
                            sys.exit("401: token expired. Set EVAL_EMAIL/EVAL_PASSWORD or use a new token with --resume.")
                        token = new
                        r = await score_one(session, token, d, groq, model)
                    runs.append(r)
                    if k < args.repeat - 1:
                        await asyncio.sleep(max(args.delay, 1.5))  # let a 1-second answer cache expire
                row = runs[0]
                row["consistency"] = row["stable"] = None
                if args.repeat > 1:
                    good = [x for x in runs if not x["error"]]
                    pairs = [(a, b) for a in range(len(good)) for b in range(a + 1, len(good))]
                    row["consistency"] = avg([jaccard(good[a]["answer"], good[b]["answer"]) for a, b in pairs])
                    row["stable"] = len({x["correctness"] for x in good}) == 1 if good else None
                f.write(json.dumps(row, ensure_ascii=False) + "\n"); f.flush()
                rows.append(row)
                bad_streak = bad_streak + 1 if (is_err(row) or degraded(row)) else 0
                if bad_streak >= 3:
                    print(f"\nSTOPPED: {bad_streak} questions in a row failed. Your API quota (Groq/Gemini) is probably used up.\n"
                          f"Wait for it to reset, then run the same command with --resume to retry only the failed questions.")
                    break
                print(f"[{i}/{len(data)}] {d['id']} {d['question_type']:<14} correctness={row['correctness']} "
                      f"rank-hit={row['retrieval_hit']} cache={row['cache_hit']} {row['seconds']}s {row['error'] or ''}")
                await asyncio.sleep(args.delay)

    cols = ["id", "question_type", "difficulty", "source_document", "answerable", "question", "expected_answer", "answer",
            "correctness", "retrieval_hit", "recall_at_1", "recall_at_3", "rr", "grounded", "unsupported", "abstained",
            "hallucinated", "failure_type", "consistency", "stable", "cache_hit", "seconds", "judge_reason", "error"]
    with out_csv.open("w", encoding="utf-8-sig", newline="") as f:
        w = csv.DictWriter(f, fieldnames=cols, extrasaction="ignore", quoting=csv.QUOTE_ALL)
        w.writeheader(); w.writerows(rows)
    text, m = report(rows, args.tag)
    out_md.write_text(text, encoding="utf-8")
    print("\n" + text + f"\n\nSaved: {out_jsonl.name}, {out_csv.name}, {out_md.name} in {HERE}")

    fails = []
    if args.min_correctness is not None and (m["correctness"] or 0) < args.min_correctness:
        fails.append(f"correctness {fmt(m['correctness'], False)} < {args.min_correctness}")
    if args.min_recall3 is not None and (m["recall@3"] or 0) < args.min_recall3:
        fails.append(f"recall@3 {fmt(m['recall@3'])} < {args.min_recall3}")
    if args.max_hallucination is not None and (m["hallucination_unanswerable"] or 0) > args.max_hallucination:
        fails.append(f"hallucination {fmt(m['hallucination_unanswerable'])} > {args.max_hallucination}")
    if fails:
        print("\nGATE FAILED: " + "; ".join(fails)); sys.exit(1)
    if any(x is not None for x in (args.min_correctness, args.min_recall3, args.max_hallucination)):
        print("\nGATE PASSED")

if __name__ == "__main__":
    asyncio.run(main())