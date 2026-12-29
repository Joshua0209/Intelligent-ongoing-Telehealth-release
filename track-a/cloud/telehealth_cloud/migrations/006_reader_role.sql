-- Read-only role for dashboards (Grafana). A role is cluster-wide, so one server that holds both stores
-- (as in the tests) creates it once; grants are per database; `telehealth-cloud migrate` gives it a login
-- password from TELEHEALTH_READER_PASSWORD. Until then it is NOLOGIN and nothing can connect as it.
--
-- Only what a dashboard shows. Not the batch bodies (`batch_payload`), the delivery receipts
-- (`batch_receipt`), the rule queue (`rule_outbox`) or the wearable base tables: the Garmin dashboard reads the two
-- attributed views, which run with their owner's rights, so the role sees only values that lie inside a participant's
-- authorization period and never the unattributed rest.

DO $$ BEGIN
  CREATE ROLE telehealth_reader NOLOGIN;
EXCEPTION WHEN duplicate_object OR unique_violation THEN NULL;  -- the second: two stores migrating at once
END $$;

-- A dashboard user can run any SELECT, and the telemetry store also takes ingest writes: cap what one reader can cost.
-- These are defaults a session can SET away (a Grafana Viewer can send `SET statement_timeout = 0`), so they bound the
-- honest case; the guarantees are the privileges the role lacks.
ALTER ROLE telehealth_reader SET statement_timeout = '15s';
ALTER ROLE telehealth_reader SET default_transaction_read_only = on;
ALTER ROLE telehealth_reader CONNECTION LIMIT 12;
ALTER ROLE telehealth_reader SET lock_timeout = '5s';
ALTER ROLE telehealth_reader SET idle_in_transaction_session_timeout = '30s';
ALTER ROLE telehealth_reader SET idle_session_timeout = '15min';

GRANT USAGE ON SCHEMA public TO telehealth_reader;
GRANT SELECT ON metric_catalog, sample_context, telemetry_point, device_event, latest_metric, stream_watermark,
  wearable_sample_attributed, wearable_sleep_effective
  TO telehealth_reader;

-- Advisory locks are one namespace per database that PUBLIC may take, and a few thousand of them fill the lock
-- table of the whole server ("out of shared memory", even for new connections). The app takes none (it
-- coordinates on rows and tables the reader has no privilege on: 007 here, 006 in the control store), so revoking costs
-- it nothing. The privilege sits on pg_catalog functions (each database has its own copy), so only a superuser can
-- revoke it; for anyone else (an RDS master user) REVOKE only warns and the reader keeps it. Same block in the control
-- store.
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
