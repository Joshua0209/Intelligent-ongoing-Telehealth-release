-- Control store, C3: heartbeat presence, desired configuration and backfill requests
-- (cloud-design.md section 8). The Device API reads and writes only these and the registry; the
-- backfill comparison is the one job that also reads the telemetry store.

-- A configuration is immutable once created: pushing a change is creating a new version and pointing
-- a scope at it, and rolling back is pointing the scope at the old version again.
CREATE TABLE desired_config (
  config_version TEXT PRIMARY KEY,
  settings       JSONB NOT NULL CHECK (jsonb_typeof(settings) = 'object'),
  created_at     TIMESTAMPTZ NOT NULL DEFAULT now()
);

-- Which version a reporter should run. The most specific scope wins: reporter, then its group tag,
-- then the default. `target` is the reporter id, the group tag, or '' for the default.
CREATE TABLE config_assignment (
  scope          TEXT NOT NULL CHECK (scope IN ('reporter', 'group', 'default')),
  target         TEXT NOT NULL,
  config_version TEXT NOT NULL REFERENCES desired_config (config_version),
  assigned_at    TIMESTAMPTZ NOT NULL DEFAULT now(),
  PRIMARY KEY (scope, target),
  CHECK ((scope = 'default') = (target = ''))
);

-- Every reporter gets an answer even before an operator configures anything.
INSERT INTO desired_config (config_version, settings) VALUES (
  'edge-default-v1',
  '{"batch_period_s": 60, "heartbeat_period_s": 60, "backfill_records_per_min": 600}'
);
INSERT INTO config_assignment (scope, target, config_version) VALUES ('default', '', 'edge-default-v1');

-- The latest accepted heartbeat snapshot of each Pi. `last_seen_at` is the service's entry time;
-- `sent_at` only orders snapshots (it is the Pi's own time when its clock is synchronised and close to
-- ours, our entry time otherwise), so a late or concurrent older one never overwrites a newer one.
-- Low fillfactor: one row is rewritten every heartbeat, and HOT updates keep that cheap.
CREATE TABLE device_presence (
  reporter_id            TEXT PRIMARY KEY REFERENCES reporter (reporter_id),
  last_seen_at           TIMESTAMPTZ NOT NULL,
  sent_at                TIMESTAMPTZ NOT NULL,
  clock_synced           BOOLEAN NOT NULL,
  devices                JSONB NOT NULL,  -- bounded list; each UNO is judged by its own observed_at
  pending_batches        INTEGER NOT NULL,
  oldest_pending_at      TIMESTAMPTZ,
  applied_config_version TEXT,
  config_error           JSONB,           -- {config_version, reason} of the version the Pi refused
  desired_config_version TEXT NOT NULL,   -- what the answer to this snapshot told the Pi to run
  heartbeat_period_s     DOUBLE PRECISION NOT NULL,
  edge_version           TEXT NOT NULL,
  certificate_not_after  TIMESTAMPTZ
) WITH (fillfactor = 70);

-- Per stream, what the Pi says it holds and has already had accepted by the cloud, for the backfill
-- comparison. Replaced by every recorded snapshot; `mismatch_since` belongs to the comparison job.
CREATE TABLE presence_stream (
  reporter_id     TEXT NOT NULL REFERENCES reporter (reporter_id),
  device_id       TEXT NOT NULL,
  stream_id       TEXT NOT NULL,
  first_seq       BIGINT NOT NULL,
  last_seq        BIGINT NOT NULL,
  delivered_count BIGINT NOT NULL,  -- samples the cloud accepted, as the Pi counts them
  untimed_count   BIGINT NOT NULL,  -- of those, saved while the Pi clock was not trusted: not restorable
  reported_at     TIMESTAMPTZ NOT NULL,
  mismatch_since  TIMESTAMPTZ,
  PRIMARY KEY (reporter_id, device_id, stream_id)
);

-- Created by the comparison job, handed to the Pi in heartbeat answers, closed by the job when the cloud
-- holds what the Pi delivered (`matched`) or when the Pi has resent all it has and it still does not
-- (`unmatched`).
CREATE TABLE backfill_request (
  request_id         BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
  reporter_id        TEXT NOT NULL REFERENCES reporter (reporter_id),
  device_id          TEXT NOT NULL,
  stream_id          TEXT NOT NULL,
  from_seq           BIGINT NOT NULL,
  to_seq             BIGINT NOT NULL CHECK (to_seq >= from_seq),
  edge_count         BIGINT NOT NULL,  -- the counts that triggered the request
  cloud_count        BIGINT NOT NULL,
  created_at         TIMESTAMPTZ NOT NULL,
  delivered_at       TIMESTAMPTZ,      -- first heartbeat answer that carried it
  edge_state         TEXT CHECK (edge_state IN ('queued', 'done', 'failed')),
  edge_resent        BIGINT,
  edge_done_at       TIMESTAMPTZ,
  state              TEXT NOT NULL DEFAULT 'open' CHECK (state IN ('open', 'closed')),
  outcome            TEXT CHECK (outcome IN ('matched', 'unmatched')),
  closed_at          TIMESTAMPTZ,
  closed_edge_count  BIGINT,
  closed_cloud_count BIGINT,
  CHECK ((state = 'closed') = (outcome IS NOT NULL AND closed_at IS NOT NULL))
);
-- One open request per stream.
CREATE UNIQUE INDEX backfill_request_open ON backfill_request (reporter_id, device_id, stream_id) WHERE state = 'open';
CREATE INDEX backfill_request_stream ON backfill_request (reporter_id, device_id, stream_id, request_id DESC);
