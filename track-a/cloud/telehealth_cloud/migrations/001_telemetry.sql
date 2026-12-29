-- Telemetry store (cloud-design.md section 5). tenant_id and the registry
-- columns arrive with the control store in C3/C4; nothing here depends on them.

CREATE EXTENSION IF NOT EXISTS timescaledb;

CREATE TABLE metric_catalog (
  metric_id   TEXT PRIMARY KEY,
  name        TEXT NOT NULL,
  unit        TEXT NOT NULL,
  valid_min   DOUBLE PRECISION,
  valid_max   DOUBLE PRECISION,
  aggregation TEXT[] NOT NULL
);

-- ADC counts stay raw counts: light_raw is never relabelled as lux.
INSERT INTO metric_catalog (metric_id, name, unit, valid_min, valid_max, aggregation) VALUES
  ('temp_c',    'Temperature',       'degC',      -40,  80,   ARRAY['min','max','avg']),
  ('rh_pct',    'Relative humidity', 'percent',     0, 100,   ARRAY['min','max','avg']),
  ('light_raw', 'Light (ADC count)', 'raw_count',   0, 1023,  ARRAY['min','max','avg']);

CREATE TABLE sample_context (
  context_id       BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
  firmware_version TEXT NOT NULL,
  sensor_revision  TEXT NOT NULL,
  config_version   TEXT NOT NULL,
  UNIQUE (firmware_version, sensor_revision, config_version)
);

CREATE TABLE telemetry_point (
  device_id        TEXT NOT NULL,
  deployment_id    TEXT NOT NULL,
  time_basis       TEXT NOT NULL CHECK (time_basis IN ('edge_received', 'cloud_received')),
  timeline_at      TIMESTAMPTZ NOT NULL,
  stream_id        TEXT NOT NULL,
  seq              BIGINT NOT NULL,
  metric_id        TEXT NOT NULL REFERENCES metric_catalog (metric_id),
  value            DOUBLE PRECISION,
  quality          TEXT NOT NULL CHECK (quality IN ('valid', 'invalid', 'missing')),
  error_code       TEXT,
  edge_received_at TIMESTAMPTZ,
  received_at      TIMESTAMPTZ NOT NULL,
  uptime_ms        BIGINT NOT NULL,
  context_id       BIGINT NOT NULL,
  batch_id         TEXT NOT NULL
);
SELECT create_hypertable('telemetry_point', 'timeline_at', chunk_time_interval => INTERVAL '1 day');
CREATE UNIQUE INDEX telemetry_point_key
  ON telemetry_point (device_id, stream_id, seq, metric_id, timeline_at);
CREATE INDEX telemetry_point_query
  ON telemetry_point (device_id, deployment_id, time_basis, timeline_at DESC, stream_id DESC, seq DESC);

ALTER TABLE telemetry_point SET (
  timescaledb.compress,
  timescaledb.compress_segmentby = 'device_id, metric_id',
  timescaledb.compress_orderby = 'timeline_at DESC'
);
SELECT add_compression_policy('telemetry_point', INTERVAL '10 days');
SELECT add_retention_policy('telemetry_point', INTERVAL '30 days');

CREATE TABLE device_event (
  device_id     TEXT NOT NULL,
  deployment_id TEXT NOT NULL,
  event_id      TEXT NOT NULL,
  event_type    TEXT NOT NULL,
  stream_id     TEXT,
  time_basis    TEXT NOT NULL CHECK (time_basis IN ('edge_received', 'cloud_received')),
  timeline_at   TIMESTAMPTZ NOT NULL,
  observed_at   TIMESTAMPTZ,
  time_quality  TEXT NOT NULL CHECK (time_quality IN ('synced', 'unsynced')),
  detail        JSONB NOT NULL,
  received_at   TIMESTAMPTZ NOT NULL,
  batch_id      TEXT NOT NULL
);
SELECT create_hypertable('device_event', 'timeline_at', chunk_time_interval => INTERVAL '7 days');
CREATE UNIQUE INDEX device_event_key ON device_event (device_id, event_id, timeline_at);
CREATE INDEX device_event_query ON device_event (device_id, deployment_id, timeline_at DESC);

CREATE TABLE batch_receipt (
  device_id        TEXT NOT NULL,
  deployment_id    TEXT NOT NULL,
  batch_id         TEXT NOT NULL,
  batch_created_at TIMESTAMPTZ NOT NULL,
  batch_digest     TEXT NOT NULL,
  status           TEXT NOT NULL CHECK (status = 'accepted'),
  record_count     INTEGER NOT NULL,
  accepted_at      TIMESTAMPTZ NOT NULL
);
SELECT create_hypertable('batch_receipt', 'batch_created_at', chunk_time_interval => INTERVAL '1 day');
CREATE UNIQUE INDEX batch_receipt_key
  ON batch_receipt (device_id, deployment_id, batch_id, batch_created_at);
-- The receipt is keyed by (device, deployment, batch_id) alone; a resend carrying another
-- batch_created_at is a different body and must find the original.
CREATE INDEX batch_receipt_lookup ON batch_receipt (device_id, deployment_id, batch_id);
SELECT add_retention_policy('batch_receipt', INTERVAL '14 days');

CREATE TABLE batch_payload (
  received_at   TIMESTAMPTZ NOT NULL,
  device_id     TEXT NOT NULL,
  deployment_id TEXT NOT NULL,
  batch_id      TEXT NOT NULL,
  batch_digest  TEXT NOT NULL,
  payload_gzip  BYTEA NOT NULL
);
SELECT create_hypertable('batch_payload', 'received_at', chunk_time_interval => INTERVAL '1 hour');
CREATE INDEX batch_payload_batch ON batch_payload (device_id, deployment_id, batch_id);

CREATE TABLE latest_metric (
  device_id        TEXT NOT NULL,
  deployment_id    TEXT NOT NULL,
  metric_id        TEXT NOT NULL REFERENCES metric_catalog (metric_id),
  timeline_at      TIMESTAMPTZ NOT NULL,
  stream_id        TEXT NOT NULL,
  seq              BIGINT NOT NULL,
  value            DOUBLE PRECISION NOT NULL,
  PRIMARY KEY (device_id, deployment_id, metric_id)
);

CREATE TABLE stream_watermark (
  device_id    TEXT NOT NULL,
  stream_id    TEXT NOT NULL,
  sample_count BIGINT NOT NULL,
  min_seq      BIGINT NOT NULL,
  max_seq      BIGINT NOT NULL,
  PRIMARY KEY (device_id, stream_id)
);

CREATE TABLE rule_outbox (
  outbox_id     BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
  device_id     TEXT NOT NULL,
  deployment_id TEXT NOT NULL,
  batch_id      TEXT NOT NULL,
  received_at   TIMESTAMPTZ NOT NULL
);
