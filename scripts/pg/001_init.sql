-- Prismind memory store on PostgreSQL.
-- Design: spirrow-prismind/T-prismind-memory-server-url-hits-mcp-proxy
-- msg-1114 §3-2, revised by msg-1116 (Obj-54-5, Obj-54-7).
--
-- Run by a superuser, connected to the `prismind` database, with
--   psql -v ON_ERROR_STOP=1 -d prismind -f 001_init.sql
-- after the role `prismind_app` (LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE)
-- and the database exist. The table is owned by the superuser that runs
-- this file, never by prismind_app; the app role gets DML only.

BEGIN;

REVOKE ALL ON DATABASE prismind FROM PUBLIC;
GRANT CONNECT ON DATABASE prismind TO prismind_app;

REVOKE CREATE ON SCHEMA public FROM PUBLIC;
REVOKE CREATE ON SCHEMA public FROM prismind_app;
GRANT USAGE ON SCHEMA public TO prismind_app;

CREATE TABLE public.memory_kv (
  key text PRIMARY KEY,
  value jsonb NOT NULL,
  created_at timestamptz NOT NULL,
  updated_at timestamptz NOT NULL
);

REVOKE ALL ON public.memory_kv FROM PUBLIC;
GRANT SELECT, INSERT, UPDATE, DELETE ON public.memory_kv TO prismind_app;

COMMIT;
