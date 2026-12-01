-- Setup for the OPTIONAL tools. Run this in Supabase -> SQL Editor. Safe to run more than once.
-- Only needed for: the SQL tool (ENABLE_SQL_TOOL=true) and remembering the address of web pages you index.

-- 1. Web pages you add to the knowledge base remember their address (shown in the knowledge base, used to avoid duplicates).
alter table documents add column if not exists source_url text;

-- 2. A read-only database role for the SQL tool. It can do NOTHING except SELECT what is granted to it below.
--    It has no login, so nobody can connect as it: the function in step 3 switches to it for one query at a time.
do $$ begin
  if not exists (select 1 from pg_roles where rolname = 'rag_reader') then
    create role rag_reader nologin;
  end if;
end $$;
grant rag_reader to service_role;      -- lets the backend's function switch to it (SET ROLE)
grant usage on schema public to rag_reader;
-- Row-level-security policies call auth.uid(), so the role must be allowed to call it.
-- (If these two lines say "permission denied", run this file as the project owner. As a last resort, replace `rag_reader` with
--  `authenticated` inside rag_run_select below: you keep RLS and the Python-side allow-list, but lose the database-side table list.)
grant usage on schema auth to rag_reader;
grant execute on function auth.uid() to rag_reader;

-- 3. WHAT THE SQL TOOL MAY READ. Column-level grants: the model can't even see the other columns.
--    Do NOT grant `chunks`, `messages`, or anything you wouldn't want an AI-written query to read.
--    Every table granted here MUST have row-level security with an "auth.uid() = user_id" policy (documents and conversations
--    already do). That policy is what keeps each user's query inside their own rows.
grant select (id, user_id, file_name, mime, size_bytes, chunk_count, created_at, source_url) on documents to rag_reader;
grant select (id, user_id, title, created_at, updated_at) on conversations to rag_reader;

-- To expose one of YOUR OWN tables (example; replace `orders`):
--   alter table orders enable row level security;
--   create policy "own rows" on orders for select using (auth.uid() = user_id);
--   grant select on orders to rag_reader;
-- ...then add it to SQL_ALLOWED_TABLES in .env. A table that is not granted here, or has no RLS, is never queryable.

-- 4. Which columns may the tool see? (the model is shown exactly this list)
create or replace function public.rag_get_schema(p_tables text[])
returns table(table_name text, column_name text, data_type text, rls_enabled boolean)
language sql stable security invoker set search_path = public, pg_temp
as $$
  select c.relname::text, a.attname::text, format_type(a.atttypid, a.atttypmod), c.relrowsecurity
  from pg_class c
  join pg_namespace n on n.oid = c.relnamespace
  join pg_attribute a on a.attrelid = c.oid and a.attnum > 0 and not a.attisdropped
  where n.nspname = 'public' and c.relkind in ('r', 'v', 'm', 'p') and c.relname = any (p_tables)
    and has_column_privilege('rag_reader', c.oid, a.attnum, 'SELECT')
  order by c.relname, a.attnum
$$;

-- 5. Run ONE already-validated SELECT as the read-only role, as the given user.
--    SECURITY INVOKER on purpose: SET ROLE is not allowed inside SECURITY DEFINER functions.
--    The two set_config lines make auth.uid() return p_user_id, so your existing row-level-security policies apply.
--    The Python backend has already parsed and rebuilt the query (sql_guard.py); the checks below are a second layer.
create or replace function public.rag_run_select(p_user_id uuid, p_sql text, p_max_rows int default 201)
returns jsonb
language plpgsql security invoker set search_path = public, pg_temp
as $$
declare result jsonb;
begin
  if p_user_id is null or p_sql is null or length(p_sql) > 8000 or position(';' in p_sql) > 0 then
    raise exception 'query not allowed';
  end if;
  if p_max_rows is null or p_max_rows < 1 or p_max_rows > 1001 then p_max_rows := 201; end if;
  perform set_config('request.jwt.claims', json_build_object('sub', p_user_id::text, 'role', 'authenticated')::text, true);
  perform set_config('request.jwt.claim.sub', p_user_id::text, true);
  perform set_config('transaction_read_only', 'on', true);
  set local role rag_reader;
  execute format('select coalesce(jsonb_agg(q), ''[]''::jsonb) from (select * from (%s) as _sub limit %s) as q', p_sql, p_max_rows)
    into result;
  return result;
end
$$;

-- 6. Only the backend (service role) may call these two functions. The public (anon) and logged-in keys cannot.
revoke all on function public.rag_get_schema(text[]) from public, anon, authenticated;
revoke all on function public.rag_run_select(uuid, text, int) from public, anon, authenticated;
grant execute on function public.rag_get_schema(text[]) to service_role;
grant execute on function public.rag_run_select(uuid, text, int) to service_role;