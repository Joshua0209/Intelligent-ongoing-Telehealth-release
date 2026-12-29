-- A Pi's values in five-minute buckets, for the panels that need a window of hours rather than days. The sleep and
-- daytime environment of a night averaged raw samples over fourteen nights and timed out on the 15 s limit (about two
-- million samples a day per UNO). The bucket is the one `insight_metric.coverage_bucket_s` already counts a Pi metric
-- covered in. A bucket belongs to the window that holds its start, so a window edge is exact only to five minutes.
--
-- The same job fills it (013): the day table is now summed from these buckets, so the samples are read once. Rows
-- start at the oldest sample, and retention does not remove them.

CREATE TABLE insight_pi_5m (
  device_id  TEXT NOT NULL,
  metric_id  TEXT NOT NULL,
  bucket     TIMESTAMPTZ NOT NULL,
  value_sum  DOUBLE PRECISION,
  value_n    BIGINT NOT NULL,
  n          BIGINT NOT NULL,
  PRIMARY KEY (device_id, metric_id, bucket)
);

CREATE OR REPLACE PROCEDURE insight_refresh_pi_day(job_id integer, config jsonb)
LANGUAGE plpgsql
AS $$
DECLARE
  first_day date := insight_today() - (COALESCE((config ->> 'days')::integer, 2) - 1);
  first_at timestamptz := timezone('Asia/Taipei', first_day::timestamp);
BEGIN
  DELETE FROM insight_pi_5m WHERE bucket >= first_at;
  INSERT INTO insight_pi_5m (device_id, metric_id, bucket, value_sum, value_n, n)
  SELECT device_id, metric_id, time_bucket(interval '5 minutes', timeline_at), sum(value), count(value), count(*)
    FROM telemetry_point
   WHERE time_basis = 'edge_received' AND quality = 'valid' AND timeline_at >= first_at
   GROUP BY device_id, metric_id, time_bucket(interval '5 minutes', timeline_at);

  DELETE FROM insight_pi_day WHERE day >= first_day;
  INSERT INTO insight_pi_day (device_id, metric_id, day, value_sum, value_n, n)
  SELECT device_id, metric_id, insight_local_day(bucket), sum(value_sum), sum(value_n), sum(n)
    FROM insight_pi_5m
   WHERE bucket >= first_at
   GROUP BY device_id, metric_id, insight_local_day(bucket);
END
$$;

-- What the days before this migration hold, once.
CALL insight_refresh_pi_day(0, '{"days": 31}');

GRANT SELECT ON insight_pi_5m TO telehealth_reader;
