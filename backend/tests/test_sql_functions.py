"""REAL database tests for supabase/schema.sql (pgvector + full-text search + RPC functions).

Everything else in tests/ is mocked. THESE run the actual SQL, so they need a Postgres with the pgvector extension:

    TEST_DATABASE_URL=postgresql://postgres@localhost:5432/ragtest python -m pytest tests/test_sql_functions.py -v

WARNING: the database is WIPED (schemas public, auth, storage, extensions are dropped and rebuilt). Use a throw-away
database, never your Supabase project. Without TEST_DATABASE_URL these tests are skipped.

The few Supabase pieces the schema depends on (roles, auth.users, auth.uid(), storage tables) are stubbed below. That
makes this a test of OUR SQL on stock Postgres + pgvector, not of Supabase itself (PostgREST, GoTrue, Storage API).
"""
import json, math, os, pathlib, random, uuid
import pytest

URL = os.getenv("TEST_DATABASE_URL")
psycopg = pytest.importorskip("psycopg")
pytestmark = pytest.mark.skipif(not URL, reason="set TEST_DATABASE_URL to a throw-away Postgres with pgvector")

from pg_helpers import install

DIM = 1536


def vec(*seed_parts, hot=None):
    """A deterministic unit vector. `hot` = {dimension: weight} makes it point mostly in chosen directions."""
    rnd = random.Random(str(seed_parts))
    v = [rnd.gauss(0, 0.01) for _ in range(DIM)]
    for k, w in (hot or {}).items():
        v[k] += w
    n = math.sqrt(sum(x * x for x in v))
    return [x / n for x in v]


def lit(v):
    return "[" + ",".join(f"{x:.8f}" for x in v) + "]"


@pytest.fixture(scope="module")
def db():
    conn = psycopg.connect(URL, autocommit=True)
    install(conn)
    yield conn
    conn.close()


@pytest.fixture
def world(db):
    """Two users. u1: doc A (completed), doc B (still 'processing'). u2: doc C (completed)."""
    for t in ("chunks", "documents"):
        db.execute(f"delete from public.{t}")
    db.execute("delete from auth.users")
    u1, u2 = str(uuid.uuid4()), str(uuid.uuid4())
    for u in (u1, u2):
        db.execute("insert into auth.users (id, email) values (%s, %s)", (u, f"{u[:4]}@x.test"))

    def doc(owner, name, status="completed"):
        did = str(uuid.uuid4())
        db.execute("insert into public.documents (id,user_id,file_name,storage_path,content_hash,ingestion_status) "
                   "values (%s,%s,%s,%s,%s,%s)", (did, owner, name, f"{owner}/{did}-{name}", did, status))
        return did

    def chunk(did, owner, name, i, text, v):
        db.execute("insert into public.chunks (id,doc_id,user_id,file_name,chunk_index,content,embedding) "
                   "values (%s,%s,%s,%s,%s,%s,%s::extensions.vector)", (f"{did}#{i}", did, owner, name, i, text, lit(v)))

    a, b, c = doc(u1, "a.pdf"), doc(u1, "b.pdf", "processing"), doc(u2, "c.pdf")
    chunk(a, u1, "a.pdf", 0, "The refund policy allows returns within thirty days.", vec("a0", hot={1: 1.0}))
    chunk(a, u1, "a.pdf", 1, "Shipping to Mumbai takes five business days.", vec("a1", hot={2: 1.0}))
    chunk(a, u1, "a.pdf", 2, "Part number XJ-9041 is the replacement valve.", vec("a2", hot={3: 1.0}))
    chunk(b, u1, "b.pdf", 0, "Half uploaded refund policy secret draft.", vec("b0", hot={1: 1.0}))
    chunk(c, u2, "c.pdf", 0, "Other user's confidential refund policy.", vec("c0", hot={1: 1.0}))
    return dict(u1=u1, u2=u2, a=a, b=b, c=c)


def rows(db, sql, *args):
    return db.execute(sql, args).fetchall()


# ------------------------------------------------------------------ schema objects
def test_extension_columns_and_indexes_exist(db):
    assert rows(db, "select extname from pg_extension where extname='vector'")
    cols = dict(rows(db, "select column_name, udt_name from information_schema.columns where table_name='chunks'"))
    assert cols["embedding"] == "vector" and cols["fts"] == "tsvector"
    dim = rows(db, "select atttypmod from pg_attribute where attrelid='public.chunks'::regclass and attname='embedding'")[0][0]
    assert dim == 1536
    idx = {r[0]: r[1] for r in rows(db, "select indexname, indexdef from pg_indexes where tablename='chunks'")}
    assert "USING hnsw" in idx["chunks_embedding_hnsw_idx"] and "vector_cosine_ops" in idx["chunks_embedding_hnsw_idx"]
    assert "USING gin" in idx["chunks_fts_idx"]
    dcols = {r[0] for r in rows(db, "select column_name from information_schema.columns where table_name='documents'")}
    assert {"content_hash", "ingestion_status", "ingestion_error", "ingestion_updated_at", "source_url", "content"} <= dcols


def test_wrong_vector_dimension_is_rejected(db, world):
    with pytest.raises(Exception):
        db.execute("insert into public.chunks (id,doc_id,user_id,file_name,chunk_index,content,embedding) "
                   "values ('x#0',%s,%s,'a',0,'t','[1,2,3]'::extensions.vector)", (world["a"], world["u1"]))


# ------------------------------------------------------------------ semantic search
def test_vector_search_returns_the_nearest_chunk_first_with_cosine_similarity(db, world):
    q = lit(vec("a1", hot={2: 1.0}))
    r = rows(db, "select id, similarity from public.match_chunks(%s, %s::extensions.vector, 3)", world["u1"], q)
    assert r[0][0] == f"{world['a']}#1" and r[0][1] > 0.999
    assert [x[1] for x in r] == sorted((x[1] for x in r), reverse=True)


def test_vector_search_never_returns_another_users_or_unfinished_documents(db, world):
    q = lit(vec("zzz", hot={1: 1.0}))               # closest to the "refund policy" chunks of ALL three documents
    ids = {r[0] for r in rows(db, "select id from public.match_chunks(%s, %s::extensions.vector, 50)", world["u1"], q)}
    assert ids == {f"{world['a']}#{i}" for i in range(3)}      # not b (processing), not c (other user)
    ids2 = {r[0] for r in rows(db, "select id from public.match_chunks(%s, %s::extensions.vector, 50)", world["u2"], q)}
    assert ids2 == {f"{world['c']}#0"}


def test_hnsw_path_gives_the_same_ranking_as_the_exact_path(db, world):
    q = lit(vec("a2", hot={3: 1.0}))
    exact = rows(db, "select id from public.match_chunks(%s, %s::extensions.vector, 3, 20000)", world["u1"], q)
    approx = rows(db, "select id from public.match_chunks(%s, %s::extensions.vector, 3, 0)", world["u1"], q)   # p_exact_max = 0 forces HNSW
    assert exact == approx and exact[0][0] == f"{world['a']}#2"


def test_hnsw_path_also_respects_user_and_status_filters(db, world):
    q = lit(vec("zzz", hot={1: 1.0}))
    ids = {r[0] for r in rows(db, "select id from public.match_chunks(%s, %s::extensions.vector, 50, 0)", world["u1"], q)}
    assert ids == {f"{world['a']}#{i}" for i in range(3)}


# ------------------------------------------------------------------ keyword search
def test_keyword_search_finds_exact_terms_and_filters_like_vector_search(db, world):
    r = rows(db, "select id, rank from public.search_chunks(%s, %s, 5)", world["u1"], "xj | 9041")
    assert [x[0] for x in r] == [f"{world['a']}#2"]
    r = rows(db, "select id from public.search_chunks(%s, %s, 5)", world["u1"], "refund | policy")
    assert [x[0] for x in r] == [f"{world['a']}#0"]          # b is 'processing', c belongs to u2


def test_keyword_search_with_only_stop_words_returns_nothing_instead_of_failing(db, world):
    assert rows(db, "select id from public.search_chunks(%s, %s, 5)", world["u1"], "the | is | a") == []


def test_or_query_builder_output_is_accepted_by_postgres(db, world):
    from app.agents.retriever import to_or_query
    q = to_or_query("What is the refund policy for damaged items? ¿Envío a Bombay?")
    assert rows(db, "select count(*) from public.search_chunks(%s, %s, 5)", world["u1"], q)[0][0] >= 1


# ------------------------------------------------------------------ hybrid == python RRF
def test_sql_hybrid_matches_the_python_rrf_ranking_and_scores(db, world):
    from app.agents.retriever import rrf, Chunk
    qv, qt = lit(vec("a0", hot={1: 1.0})), "refund | policy | valve"
    dense = rows(db, "select id, similarity from public.match_chunks(%s, %s::extensions.vector, 3)", world["u1"], qv)
    kw = rows(db, "select id, rank from public.search_chunks(%s, %s, 3)", world["u1"], qt)
    assert len(dense) == 3 and len(kw) == 2                               # both lists contribute
    as_ranked = lambda lst: [(r[0], Chunk(r[0], world["a"], "a.pdf", float(r[1]))) for r in lst]   # text = id, so we can read the order back
    py = rrf([as_ranked(dense), as_ranked(kw)])
    sql = rows(db, "select id, score from public.hybrid_search_chunks(%s, %s, %s::extensions.vector, 3)", world["u1"], qt, qv)
    assert [r[0] for r in sql] == [c.text for c in py]
    assert [round(r[1], 9) for r in sql] == [round(c.score, 9) for c in py]
    assert sql[0][0] == f"{world['a']}#0"                                  # found by BOTH searches, so it wins


# ------------------------------------------------------------------ cascade + RLS + privileges
def test_deleting_a_document_deletes_its_chunks(db, world):
    db.execute("delete from public.documents where id=%s", (world["a"],))
    assert rows(db, "select count(*) from public.chunks where doc_id=%s", world["a"])[0][0] == 0
    assert rows(db, "select count(*) from public.chunks")[0][0] == 2


def test_row_level_security_limits_a_logged_in_user_to_their_own_rows(db, world):
    with db.transaction():
        db.execute("set local role authenticated")
        db.execute("select set_config('request.jwt.claim.sub', %s, true)", (world["u1"],))
        mine = {r[0] for r in db.execute("select doc_id::text from public.chunks").fetchall()}
        docs = {r[0] for r in db.execute("select id::text from public.documents").fetchall()}
        with pytest.raises(Exception):
            db.execute("insert into public.chunks (id,doc_id,user_id,file_name,chunk_index,content) values ('h#0',%s,%s,'a',0,'x')",
                       (world["a"], world["u1"]))
    assert mine == {world["a"], world["b"]} and docs == {world["a"], world["b"]}


def test_browsers_cannot_call_the_search_functions(db, world):
    for role in ("anon", "authenticated"):
        with db.transaction():
            db.execute(f"set local role {role}")
            with pytest.raises(Exception):
                db.execute("select * from public.search_chunks(%s, 'refund', 5)", (world["u1"],)).fetchall()
    with db.transaction():
        db.execute("set local role service_role")
        db.execute("select * from public.search_chunks(%s, 'refund', 5)", (world["u1"],)).fetchall()


def test_rag_reader_role_cannot_read_chunks(db):
    with db.transaction():
        db.execute("set local role rag_reader")
        with pytest.raises(Exception):
            db.execute("select * from public.chunks").fetchall()