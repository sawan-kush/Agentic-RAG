-- =====================================================================================================================
-- Cognix / Agentic RAG: COMPLETE schema for the NEW Supabase project (Mumbai, ap-south-1).
-- One database now holds everything: documents, chunk text, vectors (pgvector), the keyword index (full-text search),
-- chat history and auth. Pinecone is no longer used.
--
-- Run order in Supabase -> SQL Editor (all three are safe to run more than once):
--   1. this file            (extension, documents, chunks, indexes, search functions, storage bucket)
--   2. supabase/chat_history.sql   (unchanged: conversations + messages)
--   3. supabase/tools.sql          (unchanged: read-only role for the optional SQL tool)
--
-- Reconstructed from the application code: the old repo's schema.sql was missing the `chunks` table, the
-- `search_chunks` function and several `documents` columns (they had been added by hand / by a file not in the repo).
-- =====================================================================================================================

-- ---------- 1. pgvector ----------
-- Supabase's default home for extensions is the `extensions` schema. Everything below is qualified accordingly.
create schema if not exists extensions;
create extension if not exists vector with schema extensions;

-- ---------- 2. documents (one row per uploaded file / indexed web page) ----------
create table if not exists public.documents (
  id uuid primary key default gen_random_uuid(),
  user_id uuid not null references auth.users on delete cascade,
  file_name text not null,
  storage_path text not null,
  mime text,
  size_bytes bigint,
  chunk_count int default 0,
  content text,                                   -- extracted text (kept so a failed index can be retried without re-reading the file)
  content_hash text,                              -- sha256 of the file; (user_id, content_hash) is unique: same file twice = same row
  source_url text,                                -- web pages remember their address
  ingestion_status text not null default 'processing'
    check (ingestion_status in ('processing', 'completed', 'failed')),
  ingestion_error text,
  ingestion_updated_at timestamptz default now(),
  created_at timestamptz default now()
);
-- If a table from an older script exists, make sure every column the app uses is there.
alter table public.documents add column if not exists content_hash text;
alter table public.documents add column if not exists source_url text;
alter table public.documents add column if not exists ingestion_error text;
alter table public.documents add column if not exists ingestion_updated_at timestamptz default now();
alter table public.documents add column if not exists ingestion_status text not null default 'processing';

create unique index if not exists documents_user_hash_uidx on public.documents (user_id, content_hash) where content_hash is not null;
create index if not exists documents_user_status_idx on public.documents (user_id, ingestion_status);

alter table public.documents enable row level security;
drop policy if exists "own rows" on public.documents;
create policy "own rows" on public.documents for all using (auth.uid() = user_id) with check (auth.uid() = user_id);

-- ---------- 3. chunks: text + vector + keyword index in ONE row ----------
-- id        '{doc_id}#{chunk_number}'. Same id the old Pinecone/Postgres pair used, so RRF can still tell that a dense hit and
--           a keyword hit are the same chunk.
-- embedding gemini-embedding-001 at 1536 dimensions (unchanged). It is computed from "file_name: <name>\n\n<content>", exactly
--           as before (see app/chunk_store.py), so old and new vectors are comparable.
-- fts       generated full-text column: nothing for the app to keep in sync.
create table if not exists public.chunks (
  id text primary key,
  doc_id uuid not null references public.documents (id) on delete cascade,
  user_id uuid not null,
  file_name text not null,
  chunk_index int not null,
  content text not null,
  embedding extensions.vector(1536),
  fts tsvector generated always as (to_tsvector('english', content)) stored,
  created_at timestamptz not null default now()
);
create index if not exists chunks_doc_idx  on public.chunks (doc_id);
create index if not exists chunks_user_idx on public.chunks (user_id);
create index if not exists chunks_fts_idx  on public.chunks using gin (fts);
-- Approximate nearest-neighbour index (cosine, the same metric the Pinecone index used).
create index if not exists chunks_embedding_hnsw_idx on public.chunks
  using hnsw (embedding extensions.vector_cosine_ops) with (m = 16, ef_construction = 64);

-- A logged-in browser may READ its own chunks; only the backend (service role) writes them.
alter table public.chunks enable row level security;
drop policy if exists "own chunks read" on public.chunks;
create policy "own chunks read" on public.chunks for select using (auth.uid() = user_id);

-- ---------- 4. keyword search (replaces the old, undocumented search_chunks) ----------
-- Same name, arguments and result columns the backend has always called. `p_query` is the OR-joined query built by
-- retriever.to_or_query(), e.g. 'refund | policy | damaged'. Only COMPLETED documents of this user are searched.
create or replace function public.search_chunks(p_user_id uuid, p_query text, p_limit int default 5)
returns table (id text, doc_id uuid, file_name text, content text, rank real)
language sql stable security invoker set search_path = public, extensions, pg_temp
as $$
  with q as (select to_tsquery('english', p_query) as tsq)
  select c.id, c.doc_id, c.file_name, c.content, ts_rank(c.fts, q.tsq) as rank
  from public.chunks c
  join public.documents d on d.id = c.doc_id
  cross join q
  where c.user_id = p_user_id
    and d.user_id = p_user_id
    and d.ingestion_status = 'completed'
    and c.fts @@ q.tsq
  order by rank desc, c.id
  limit least(greatest(coalesce(p_limit, 5), 1), 200)
$$;

-- ---------- 5. semantic search ----------
-- Returns the p_limit nearest chunks of this user's COMPLETED documents. similarity = 1 - cosine distance (the number
-- Pinecone's cosine index returned).
--
-- Two strategies, picked per user, because an HNSW index is global (all users' vectors) and the user filter is applied
-- AFTER the index scan, which can silently return fewer rows than asked for:
--   * the user has <= p_exact_max chunks (the normal case: 20 documents per user): scan only THIS user's rows and rank them
--     exactly. Exact results, no recall loss, a few milliseconds.
--   * a very large library: use the HNSW index (with iterative scan where the pgvector version supports it).
create or replace function public.match_chunks(
  p_user_id uuid, p_embedding extensions.vector, p_limit int default 5, p_exact_max int default 20000)
returns table (id text, doc_id uuid, file_name text, content text, similarity double precision)
language plpgsql security invoker set search_path = public, extensions, pg_temp
as $$
declare
  v_limit int := least(greatest(coalesce(p_limit, 5), 1), 200);
  v_rows bigint;
begin
  select count(*) into v_rows from public.chunks c where c.user_id = p_user_id;

  if v_rows <= p_exact_max then
    return query
    with mine as materialized (          -- MATERIALIZED: filter by user first, so the planner can't pick the global HNSW index
      select c.id, c.doc_id, c.file_name, c.content, c.embedding
      from public.chunks c
      join public.documents d on d.id = c.doc_id
      where c.user_id = p_user_id and d.user_id = p_user_id
        and d.ingestion_status = 'completed' and c.embedding is not null
    )
    select m.id, m.doc_id, m.file_name, m.content, (1 - (m.embedding <=> p_embedding))::double precision
    from mine m
    order by m.embedding <=> p_embedding, m.id
    limit v_limit;
  else
    perform set_config('hnsw.ef_search', least(1000, greatest(40, v_limit * 4))::text, true);
    begin                                 -- pgvector >= 0.8 only; older versions simply skip it
      perform set_config('hnsw.iterative_scan', 'relaxed_order', true);
    exception when others then null;
    end;
    return query
    select * from (
      select c.id, c.doc_id, c.file_name, c.content, (1 - (c.embedding <=> p_embedding))::double precision as sim
      from public.chunks c
      where c.user_id = p_user_id and c.embedding is not null
        and exists (select 1 from public.documents d
                    where d.id = c.doc_id and d.user_id = p_user_id and d.ingestion_status = 'completed')
      order by c.embedding <=> p_embedding
      limit v_limit
    ) t
    order by t.sim desc, t.id;
  end if;
end
$$;

-- ---------- 6. hybrid search in ONE round trip (optional convenience) ----------
-- Dense + keyword fused with Reciprocal Rank Fusion, k = 60: score = sum of 1 / (k + rank), rank starting at 1. This is the
-- same formula as retriever.rrf(). The application itself keeps fusing in Python because it fuses the lists of ALL
-- rewritten sub-queries at once; this function is for one query (SQL-editor checks, smoke tests, other clients).
create or replace function public.hybrid_search_chunks(
  p_user_id uuid, p_query text, p_embedding extensions.vector, p_limit int default 5, p_rrf_k int default 60)
returns table (id text, doc_id uuid, file_name text, content text, score double precision)
language sql security invoker set search_path = public, extensions, pg_temp
as $$
  with dense as (
    select m.id, row_number() over (order by m.similarity desc, m.id) as rn
    from public.match_chunks(p_user_id, p_embedding, p_limit) m
  ), kw as (
    select s.id, row_number() over (order by s.rank desc, s.id) as rn
    from public.search_chunks(p_user_id, p_query, p_limit) s
  ), fused as (
    select coalesce(d.id, k.id) as id,
           coalesce(1.0 / (p_rrf_k + d.rn), 0) + coalesce(1.0 / (p_rrf_k + k.rn), 0) as score
    from dense d full join kw k on k.id = d.id
  )
  select c.id, c.doc_id, c.file_name, c.content, f.score::double precision
  from fused f join public.chunks c on c.id = f.id
  order by f.score desc, c.id
  limit least(greatest(coalesce(p_limit, 5), 1), 200)
$$;

-- Only the backend (service role) may call the search functions. Browsers (anon / logged-in) cannot, even though
-- row-level security would already limit them to their own rows.
revoke all on function public.search_chunks(uuid, text, int) from public, anon, authenticated;
revoke all on function public.match_chunks(uuid, extensions.vector, int, int) from public, anon, authenticated;
revoke all on function public.hybrid_search_chunks(uuid, text, extensions.vector, int, int) from public, anon, authenticated;
grant execute on function public.search_chunks(uuid, text, int) to service_role;
grant execute on function public.match_chunks(uuid, extensions.vector, int, int) to service_role;
grant execute on function public.hybrid_search_chunks(uuid, text, extensions.vector, int, int) to service_role;

-- ---------- 7. private storage bucket for the original files ----------
insert into storage.buckets (id, name, public) values ('documents', 'documents', false) on conflict (id) do nothing;
drop policy if exists "own files read" on storage.objects;
create policy "own files read" on storage.objects for select
  using (bucket_id = 'documents' and (storage.foldername(name))[1] = auth.uid()::text);
drop policy if exists "own files write" on storage.objects;
create policy "own files write" on storage.objects for insert
  with check (bucket_id = 'documents' and (storage.foldername(name))[1] = auth.uid()::text);