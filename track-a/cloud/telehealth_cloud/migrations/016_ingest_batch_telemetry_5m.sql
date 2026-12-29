-- Two small tables so no dashboard has to read `telemetry_point` for more than a day.
--
-- `telemetry_point` holds about two million rows a day per UNO, six metrics deep. A panel that averages one metric of
-- one UNO over a week reads that UNO's rows of all six metrics (the index leads with the device, not the metric) and
-- takes time in proportion to them, so a UNO that has been sending for weeks is slow where a newly added one is not.
-- The "database and ingest" dashboard was worse: it filtered on `received_at`, which no index and no chunk boundary
-- follows, so every panel read every chunk of the retention period whatever range was picked.
--
-- `ingest_batch` is what the ingest wrote, one row per accepted batch and UNO, on the clock the ingest dashboard uses
-- (`received_at`). `telemetry_5m` is every point in five-minute buckets with its quality, the rows the metric, device
-- and fleet dashboards average once the range is longer than a day. Both are small enough that the dashboard role's
-- 15 s timeout is never in question, and neither is under the retention of the points: they age out with them
-- (`ingest_batch`) or stay (`telemetry_5m`, a few thousand rows a UNO a day).

CREATE TABLE ingest_batch (
  received_at   TIMESTAMPTZ NOT NULL,
  device_id     TEXT NOT NULL,
  deployment_id TEXT NOT NULL,
  point_count   INTEGER NOT NULL,
  invalid_count INTEGER NOT NULL,   -- invalid or missing readings, as the dashboard counts them
  latency_n     INTEGER NOT NULL,   -- points that carry the Pi's receive time
  latency_sum_s DOUBLE PRECISION NOT NULL,
  latency_max_s DOUBLE PRECISION
);
SELECT create_hypertable('ingest_batch', 'received_at', chunk_time_interval => INTERVAL '1 day');
CREATE INDEX ingest_batch_device ON ingest_batch (device_id, received_at DESC);
SELECT add_retention_policy('ingest_batch', INTERVAL '30 days');

-- The points still stored, once: one row per batch, from the points that batch inserted.
INSERT INTO ingest_batch
SELECT received_at, device_id, deployment_id,
       count(*), count(*) FILTER (WHERE quality <> 'valid'),
       count(edge_received_at),
       COALESCE(sum(extract(epoch FROM received_at - edge_received_at)), 0),
       max(extract(epoch FROM received_at - edge_received_at))
  FROM telemetry_point
 GROUP BY received_at, device_id, deployment_id, batch_id;

GRANT SELECT ON ingest_batch TO telehealth_reader;

-- Every point in five-minute buckets, by what a dashboard picks a series on. `n` counts rows, `value_n` the ones with a
-- value (a missing reading has none), so a mean over buckets is `sum(value_sum) / sum(value_n)`. A bucket sits at its
-- start. The same job fills it as `insight_pi_5m` and `insight_pi_day`, which are now summed from it, so the points
-- are read once (see `insight_refresh_pi_day` below).
CREATE TABLE telemetry_5m (
  device_id      TEXT NOT NULL,
  deployment_id  TEXT NOT NULL,
  time_basis     TEXT NOT NULL,
  metric_id      TEXT NOT NULL,
  quality        TEXT NOT NULL,
  bucket         TIMESTAMPTZ NOT NULL,
  n              BIGINT NOT NULL,
  value_n        BIGINT NOT NULL,
  value_sum      DOUBLE PRECISION,
  value_min      DOUBLE PRECISION,
  value_max      DOUBLE PRECISION,
  uptime_max_ms  BIGINT NOT NULL,
  PRIMARY KEY (device_id, deployment_id, time_basis, metric_id, quality, bucket)
);
-- The fleet dashboard reads a whole deployment, not one UNO.
CREATE INDEX telemetry_5m_deployment ON telemetry_5m (deployment_id, time_basis, bucket);

-- 013 and 014 name this job: the name stays so the two scheduled jobs keep running it, and it now also fills
-- `telemetry_5m` from the points, then `insight_pi_5m` and `insight_pi_day` from that.
CREATE OR REPLACE PROCEDURE insight_refresh_pi_day(job_id integer, config jsonb)
LANGUAGE plpgsql
AS $$
DECLARE
  first_day date := insight_today() - (COALESCE((config ->> 'days')::integer, 2) - 1);
  first_at timestamptz := timezone('Asia/Taipei', first_day::timestamp);
BEGIN
  DELETE FROM telemetry_5m WHERE bucket >= first_at;
  INSERT INTO telemetry_5m (device_id, deployment_id, time_basis, metric_id, quality, bucket,
                            n, value_n, value_sum, value_min, value_max, uptime_max_ms)
  SELECT device_id, deployment_id, time_basis, metric_id, quality, time_bucket(interval '5 minutes', timeline_at),
         count(*), count(value), sum(value), min(value), max(value), max(uptime_ms)
    FROM telemetry_point
   WHERE timeline_at >= first_at
   GROUP BY device_id, deployment_id, time_basis, metric_id, quality, time_bucket(interval '5 minutes', timeline_at);

  DELETE FROM insight_pi_5m WHERE bucket >= first_at;
  INSERT INTO insight_pi_5m (device_id, metric_id, bucket, value_sum, value_n, n)
  SELECT device_id, metric_id, bucket, sum(value_sum), sum(value_n), sum(n)
    FROM telemetry_5m
   WHERE time_basis = 'edge_received' AND quality = 'valid' AND bucket >= first_at
   GROUP BY device_id, metric_id, bucket;

  DELETE FROM insight_pi_day WHERE day >= first_day;
  INSERT INTO insight_pi_day (device_id, metric_id, day, value_sum, value_n, n)
  SELECT device_id, metric_id, insight_local_day(bucket), sum(value_sum), sum(value_n), sum(n)
    FROM insight_pi_5m
   WHERE bucket >= first_at
   GROUP BY device_id, metric_id, insight_local_day(bucket);
END
$$;

-- What the points still stored hold, once (this reads every chunk of the retention period).
CALL insight_refresh_pi_day(0, '{"days": 31}');

GRANT SELECT ON telemetry_5m TO telehealth_reader;
