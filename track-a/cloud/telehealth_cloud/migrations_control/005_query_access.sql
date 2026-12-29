-- Control store: read access for dashboards and bearer tokens for the Query API.
--
-- `telehealth_reader` is cluster-wide and shared with the telemetry store (telemetry migration 006); the block
-- below creates it when this store is migrated first or lives on its own server. `telehealth-cloud migrate` gives
-- it a login password from TELEHEALTH_READER_PASSWORD.
--
-- The reader sees the registry and presence, never what authenticates anyone: not `claim` (pairing codes),
-- `reporter_certificate` or `query_token`.

DO $$ BEGIN
  CREATE ROLE telehealth_reader NOLOGIN;
EXCEPTION WHEN duplicate_object OR unique_violation THEN NULL;  -- the second: two stores migrating at once
END $$;

-- A dashboard user can run any SELECT: cap what one reader can cost. These are defaults a session can SET away
-- (a Grafana Viewer can send `SET statement_timeout = 0`), so they bound the honest case; the guarantees are the
-- privileges the role lacks.
ALTER ROLE telehealth_reader SET statement_timeout = '15s';
ALTER ROLE telehealth_reader SET default_transaction_read_only = on;
ALTER ROLE telehealth_reader CONNECTION LIMIT 12;
ALTER ROLE telehealth_reader SET lock_timeout = '5s';
ALTER ROLE telehealth_reader SET idle_in_transaction_session_timeout = '30s';
ALTER ROLE telehealth_reader SET idle_session_timeout = '15min';

-- A read-only token for the Query API, scoped to one tenant. Only its hash is stored; revoking sets
-- `revoked_at` and takes effect on the next request (the Query API caches nothing). `expires_at` is required, so no
-- token lives until someone remembers to revoke it.
CREATE TABLE query_token (
  token_id   BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
  tenant_id  TEXT NOT NULL REFERENCES tenant (tenant_id),
  label      TEXT NOT NULL CHECK (char_length(label) BETWEEN 1 AND 128),
  token_hash TEXT NOT NULL UNIQUE,
  created_at TIMESTAMPTZ NOT NULL,
  expires_at TIMESTAMPTZ NOT NULL,
  revoked_at TIMESTAMPTZ,
  CONSTRAINT query_token_expires_after_created CHECK (expires_at > created_at)
);

GRANT USAGE ON SCHEMA public TO telehealth_reader;
GRANT SELECT ON tenant, deployment, device, reporter, assignment, device_presence, presence_stream,
  backfill_request, desired_config, config_assignment TO telehealth_reader;

-- Advisory locks are one namespace per database that PUBLIC may take, and a few thousand of them fill the lock
-- table of the whole server ("out of shared memory", even for new connections). The app takes none (it
-- coordinates on rows and tables the reader has no privilege on: 006 here, 007 in the telemetry store), so revoking
-- costs it nothing. The privilege sits on pg_catalog functions (each database has its own copy), so only a superuser
-- can revoke it; for anyone else (an RDS master user) REVOKE only warns and the reader keeps it. Same block in the
-- telemetry store.
DO $$
DECLARE lock_function regprocedure;
BEGIN
  IF NOT (SELECT rolsuper FROM pg_roles WHERE rolname = current_user) THEN
    RAISE WARNING '% is not a superuser: telehealth_reader can still take advisory locks', current_user;
    RETURN;
  END IF;
  FOR lock_function IN
    SELECT oid::regprocedure FROM pg_proc
     WHERE pronamespace = 'pg_catalog'::regnamespace AND proname ~ '^pg_(try_)?advisory_(xact_)?lock(_shared)?$'
  LOOP
    EXECUTE format('REVOKE EXECUTE ON FUNCTION %s FROM PUBLIC', lock_function);
  END LOOP;
END $$;
