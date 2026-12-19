-- OpenOctopus v2 — PostgreSQL bootstrap (runs once on first container init).
-- Creates the two isolated databases used by the platform:
--   openoctopus_v2 : application data (Alembic-managed business tables + pgvector memory)
--   langfuse       : self-hosted Langfuse v3 observability data (OLTP side)
-- Idempotent: safe to re-run manually.

SELECT 'CREATE DATABASE openoctopus_v2'
WHERE NOT EXISTS (SELECT 1 FROM pg_database WHERE datname = 'openoctopus_v2')\gexec

SELECT 'CREATE DATABASE langfuse'
WHERE NOT EXISTS (SELECT 1 FROM pg_database WHERE datname = 'langfuse')\gexec