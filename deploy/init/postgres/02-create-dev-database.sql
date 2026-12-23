-- OpenOctopus v2 — dev environment database (runs once on first container init).
-- Creates the isolated `openoctopus_dev` database used by the app-dev container
-- (deploy/docker-compose.dev.yml). Idempotent: safe to re-run manually on an
-- existing volume:
--
--   docker compose -f docker-compose.yml -f docker-compose.prod.yml exec -T postgres \
--     psql -U ovo -d postgres -c "SELECT 'CREATE DATABASE openoctopus_dev'
--       WHERE NOT EXISTS (SELECT 1 FROM pg_database WHERE datname = 'openoctopus_dev')\gexec"

SELECT 'CREATE DATABASE openoctopus_dev'
WHERE NOT EXISTS (SELECT 1 FROM pg_database WHERE datname = 'openoctopus_dev')\gexec
