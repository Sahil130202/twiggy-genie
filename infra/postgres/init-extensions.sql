-- Enable required PostgreSQL extensions on initial container bootstrap.
-- Alembic initial migration also ensures pg_trgm idempotently.
CREATE EXTENSION IF NOT EXISTS pg_trgm;
