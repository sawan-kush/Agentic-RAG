"""Shared helpers for the tests that run against a REAL Postgres (set TEST_DATABASE_URL to a throw-away database).

STUB recreates, on stock Postgres, the few Supabase pieces our SQL depends on (API roles, auth.users, auth.uid(), storage tables
and Supabase's default table privileges). The database is WIPED each time (schemas public, auth, storage, extensions).
"""
import pathlib

SQL_DIR = pathlib.Path(__file__).resolve().parents[2] / "supabase"

STUB = """
drop schema if exists public cascade; create schema public;
drop schema if exists auth cascade; drop schema if exists storage cascade; drop schema if exists extensions cascade;
do $$ begin
  if not exists (select 1 from pg_roles where rolname='anon') then create role anon nologin; end if;
  if not exists (select 1 from pg_roles where rolname='authenticated') then create role authenticated nologin; end if;
  if not exists (select 1 from pg_roles where rolname='service_role') then create role service_role nologin bypassrls; end if;
end $$;
grant usage on schema public to anon, authenticated, service_role;
-- what Supabase does for every project: new tables/functions in public are usable by its API roles (RLS then gates rows)
alter default privileges in schema public grant all on tables to anon, authenticated, service_role;
alter default privileges in schema public grant all on functions to anon, authenticated, service_role;
create schema auth;
create table auth.users (id uuid primary key default gen_random_uuid(), email text);
create function auth.uid() returns uuid language sql stable as
  $f$ select nullif(coalesce(current_setting('request.jwt.claim.sub', true), ''), '')::uuid $f$;
create schema storage;
create table storage.buckets (id text primary key, name text, public boolean);
create table storage.objects (id uuid primary key default gen_random_uuid(), bucket_id text, name text);
alter table storage.objects enable row level security;
create function storage.foldername(name text) returns text[] language sql immutable as $f$ select string_to_array(name, '/') $f$;
grant usage on schema auth to anon, authenticated, service_role;
grant usage on schema storage to anon, authenticated, service_role;
grant select, insert, update, delete on all tables in schema storage to authenticated, service_role;
"""


def install(conn, files=("schema.sql", "chat_history.sql", "tools.sql", "grants.sql")):
    """Wipe and rebuild: stub -> the given SQL files from supabase/, in order."""
    conn.execute("create schema if not exists extensions")
    conn.execute("drop extension if exists vector cascade")
    conn.execute(STUB)
    for name in files:
        conn.execute((SQL_DIR / name).read_text())