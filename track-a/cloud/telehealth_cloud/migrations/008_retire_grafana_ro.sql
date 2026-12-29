-- The first AWS Grafana read the telemetry store as `grafana_ro`, a role a script created by hand (and no longer
-- exists). `telehealth_reader` (006) replaces it, so a leftover login with read access to the telemetry and the
-- attributed Garmin views goes: its privileges in this database first, then the role. A store that never had it
-- does nothing.
DO $$ BEGIN
  IF EXISTS (SELECT FROM pg_roles WHERE rolname = 'grafana_ro') THEN
    DROP OWNED BY grafana_ro;
    DROP ROLE grafana_ro;
  END IF;
END $$;
