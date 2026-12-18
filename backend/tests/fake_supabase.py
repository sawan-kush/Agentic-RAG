"""An in-memory stand-in for the supabase-py client, good enough for the app's own queries, plus faithful Python versions of the
two SQL search functions (match_chunks / search_chunks) so retrieval can be tested end to end WITHOUT a database.

The real SQL is tested separately in test_sql_functions.py (needs Postgres + pgvector). This file only has to behave like it.
"""
import math, re, uuid
from types import SimpleNamespace


class Result(SimpleNamespace):
    pass


class Query:
    def __init__(self, db, table):
        self.db, self.name = db, table
        self._op, self._payload, self._filters, self._order, self._limit, self._range, self._count = "select", None, [], None, None, None, None
        self._on_conflict = None

    # ---- builders
    def select(self, cols="*", count=None):
        self._op, self._count = "select", count
        return self

    def insert(self, rows):
        self._op, self._payload = "insert", rows
        return self

    def upsert(self, rows, on_conflict="id"):
        self._op, self._payload, self._on_conflict = "upsert", rows, on_conflict
        return self

    def update(self, values):
        self._op, self._payload = "update", values
        return self

    def delete(self):
        self._op = "delete"
        return self

    def eq(self, col, val):
        self._filters.append(("eq", col, val)); return self

    def neq(self, col, val):
        self._filters.append(("neq", col, val)); return self

    def is_(self, col, val):
        self._filters.append(("is", col, val)); return self

    def order(self, col, desc=False):
        self._order = (col, desc); return self

    def limit(self, n):
        self._limit = n; return self

    def range(self, a, b):
        self._range = (a, b); return self

    # ---- run
    def _match(self, row):
        for op, col, val in self._filters:
            if op == "eq" and str(row.get(col)) != str(val):
                return False
            if op == "neq" and str(row.get(col)) == str(val):
                return False
            if op == "is" and (row.get(col) is None) != (val == "null"):
                return False
        return True

    def execute(self):
        rows = self.db.tables.setdefault(self.name, [])
        if self._op == "insert":
            out = []
            for r in (self._payload if isinstance(self._payload, list) else [self._payload]):
                r = dict(r)
                r.setdefault("id", self.db.next_id(self.name))
                if self.name == "documents" and self.db.unique_hash_clash(r):
                    raise RuntimeError("duplicate key value violates unique constraint documents_user_hash_uidx")
                rows.append(r); out.append(dict(r))
            return Result(data=out, count=None)
        if self._op == "upsert":
            key = self._on_conflict or "id"
            for r in (self._payload if isinstance(self._payload, list) else [self._payload]):
                r = dict(r)
                for i, old in enumerate(rows):
                    if old.get(key) == r.get(key):
                        rows[i] = {**old, **r}; break
                else:
                    rows.append(r)
            return Result(data=list(self._payload), count=None)
        hit = [r for r in rows if self._match(r)]
        if self._op == "update":
            for r in hit:
                r.update(self._payload)
            return Result(data=[dict(r) for r in hit], count=None)
        if self._op == "delete":
            self.db.tables[self.name] = [r for r in rows if r not in hit]
            if self.name == "documents":                       # ON DELETE CASCADE
                gone = {r["id"] for r in hit}
                self.db.tables["chunks"] = [c for c in self.db.tables.get("chunks", []) if c["doc_id"] not in gone]
            if self.name == "conversations":
                gone = {r["id"] for r in hit}
                self.db.tables["messages"] = [m for m in self.db.tables.get("messages", []) if m["conversation_id"] not in gone]
            return Result(data=[dict(r) for r in hit], count=None)
        if self._order:
            col, desc = self._order
            hit.sort(key=lambda r: r.get(col), reverse=desc)
        total = len(hit)
        if self._range:
            hit = hit[self._range[0]:self._range[1] + 1]
        if self._limit is not None:
            hit = hit[:self._limit]
        return Result(data=[dict(r) for r in hit], count=total if self._count else None)


class Rpc:
    def __init__(self, fn):
        self.fn = fn

    def execute(self):
        return Result(data=self.fn(), count=None)


class Bucket:
    def __init__(self, files):
        self.files = files

    def upload(self, path, data, opts=None):
        self.files[path] = data

    def download(self, path):
        if path not in self.files:
            raise RuntimeError(f"Object not found: {path}")
        return self.files[path]

    def remove(self, paths):
        for p in paths:
            self.files.pop(p, None)


class FakeSupabase:
    def __init__(self):
        self.tables, self.files, self._n, self.rpc_calls = {}, {}, 0, []
        self.users = {}                       # token -> user id (for auth.get_user)
        self.storage = SimpleNamespace(from_=lambda bucket: Bucket(self.files))
        self.auth_users = []                  # [SimpleNamespace(id, email)] for auth.admin.list_users
        self.auth = SimpleNamespace(get_user=self._get_user, admin=SimpleNamespace(
            list_users=lambda page=1, per_page=1000: self.auth_users[(page - 1) * per_page:page * per_page]))

    def _get_user(self, token):
        if token not in self.users:
            raise RuntimeError("invalid JWT")
        return SimpleNamespace(user=SimpleNamespace(id=self.users[token]))

    def next_id(self, table):
        if table == "messages":
            self._n += 1
            return self._n
        return str(uuid.uuid4())

    def unique_hash_clash(self, r):
        return any(d.get("user_id") == r.get("user_id") and r.get("content_hash") and d.get("content_hash") == r["content_hash"]
                   for d in self.tables.get("documents", []))

    def table(self, name):
        return Query(self, name)

    # ---- the two SQL functions, same semantics as supabase/schema.sql
    def _completed(self, user_id):
        return {d["id"] for d in self.tables.get("documents", [])
                if d["user_id"] == user_id and d.get("ingestion_status") == "completed"}

    def rpc(self, name, params):
        self.rpc_calls.append((name, params))
        if name == "match_chunks":
            return Rpc(lambda: self._match(params["p_user_id"], params["p_embedding"], params.get("p_limit", 5)))
        if name == "search_chunks":
            return Rpc(lambda: self._search(params["p_user_id"], params["p_query"], params.get("p_limit", 5)))
        raise RuntimeError(f"function public.{name} does not exist")

    def _match(self, user_id, emb, limit):
        ok = self._completed(user_id)
        norm = lambda v: math.sqrt(sum(x * x for x in v)) or 1.0
        scored = []
        for c in self.tables.get("chunks", []):
            if c["user_id"] != user_id or c["doc_id"] not in ok or c.get("embedding") is None:
                continue
            sim = sum(a * b for a, b in zip(c["embedding"], emb)) / (norm(c["embedding"]) * norm(emb))
            scored.append((sim, c))
        scored.sort(key=lambda t: (-t[0], t[1]["id"]))
        return [{"id": c["id"], "doc_id": c["doc_id"], "file_name": c["file_name"], "content": c["content"], "similarity": s}
                for s, c in scored[:limit]]

    def _search(self, user_id, tsq, limit):
        ok = self._completed(user_id)
        terms = {t.strip() for t in tsq.split("|") if t.strip()}
        scored = []
        for c in self.tables.get("chunks", []):
            if c["user_id"] != user_id or c["doc_id"] not in ok:
                continue
            words = re.findall(r"[^\W_]+", c["content"].lower())
            hits = sum(words.count(t) for t in terms)
            if hits:
                scored.append((hits / (len(words) or 1), c))
        scored.sort(key=lambda t: (-t[0], t[1]["id"]))
        return [{"id": c["id"], "doc_id": c["doc_id"], "file_name": c["file_name"], "content": c["content"], "rank": r}
                for r, c in scored[:limit]]


class HashEmbed:
    """Deterministic 1536-d bag-of-words embedding: texts that share words are close. Stands in for Gemini."""
    DIM = 1536

    def __init__(self):
        self.document_inputs = []

    def _vec(self, text):
        v = [0.0] * self.DIM
        for w in re.findall(r"[^\W_]+", text.lower()):
            v[hash(w) % self.DIM] += 1.0
        n = math.sqrt(sum(x * x for x in v)) or 1.0
        return [x / n for x in v]

    def get_text_embedding_batch(self, texts, show_progress=False):
        self.document_inputs.extend(texts)
        return [self._vec(t) for t in texts]

    async def aget_query_embedding(self, q):
        return self._vec(q)