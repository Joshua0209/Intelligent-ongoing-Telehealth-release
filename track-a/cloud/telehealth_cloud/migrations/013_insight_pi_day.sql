-- A Pi's daily values, kept apart from the samples. `insight_day` (012) aggregated `telemetry_point` on every call:
-- a UNO sampling every few seconds writes about two million rows a day, and a day plus its 14-day usual is far more
-- than the dashboard role's 15 s statement timeout allows, whatever the window. The dashboards now read one row per
-- device, metric and local day, which a background job keeps current.
--
-- The row is the day's sum, the count of its non-null values and the count of its samples (`insight_day`'s `n`), so a
-- mean, a sum or a count come out the same as aggregating the samples. Only what `insight_series` trusts is counted
-- (the Pi's own clock, valid samples). Days outlive the raw samples: the table is not under the 30-day retention.
--
-- A day is as old as the last job run: today and yesterday every 10 minutes, the last nine days once a day (the cloud
-- accepts a Pi's backfill up to 8 days late). `CALL insight_refresh_pi_day(0, '{"days": N}')` recomputes the last N local
-- days by hand. It replaces those days from the samples, so a day whose samples retention has already dropped is
-- emptied: N must not reach past the oldest sample.

CREATE TABLE insight_pi_day (
  device_id  TEXT NOT NULL,
  metric_id  TEXT NOT NULL,
  day        DATE NOT NULL,
  value_sum  DOUBLE PRECISION,
  value_n    BIGINT NOT NULL,
  n          BIGINT NOT NULL,
  PRIMARY KEY (device_id, metric_id, day)
);

CREATE PROCEDURE insight_refresh_pi_day(job_id integer, config jsonb)
LANGUAGE plpgsql
AS $$
DECLARE
  first_day date := insight_today() - (COALESCE((config ->> 'days')::integer, 2) - 1);
BEGIN
  DELETE FROM insight_pi_day WHERE day >= first_day;
  INSERT INTO insight_pi_day (device_id, metric_id, day, value_sum, value_n, n)
  SELECT device_id, metric_id, insight_local_day(timeline_at), sum(value), count(value), count(*)
    FROM telemetry_point
   WHERE time_basis = 'edge_received' AND quality = 'valid'
     AND timeline_at >= timezone('Asia/Taipei', first_day::timestamp)
   GROUP BY device_id, metric_id, insight_local_day(timeline_at);
END
$$;

-- The days the raw samples still hold, once, so the dashboards work from the first minute.
CALL insight_refresh_pi_day(0, '{"days": 31}');

SELECT add_job('insight_refresh_pi_day', '10 minutes', config => '{"days": 2}', initial_start => now() + interval '10 minutes');
SELECT add_job('insight_refresh_pi_day', '1 day', config => '{"days": 9}', initial_start => now() + interval '1 hour');

CREATE OR REPLACE FUNCTION insight_day(p_source text, p_subjects text[], p_since date)
RETURNS TABLE (subject_id text, metric_id text, day date, value double precision, n bigint,
               baseline double precision, delta double precision)
LANGUAGE sql STABLE
AS $$
  WITH daily AS (
    SELECT p.device_id AS subject_id, p.metric_id, p.day,
           CASE WHEN m.agg = 'sum' THEN p.value_sum ELSE p.value_sum / NULLIF(p.value_n, 0) END AS value,
           p.n
      FROM insight_pi_day p
      JOIN insight_metric m ON m.source = 'pi' AND m.metric_id = p.metric_id
     WHERE p_source = 'pi'
       AND p.device_id = ANY (p_subjects)
       AND p.day >= p_since - insight_usual_days()
    UNION ALL
    SELECT s.subject_id, s.metric_id, insight_local_day(s.at) AS day,
           CASE WHEN m.agg = 'sum' THEN sum(s.value) ELSE avg(s.value) END AS value,
           count(*) AS n
      FROM insight_series s
      JOIN insight_metric m ON m.source = s.source AND m.metric_id = s.metric_id
     WHERE s.source = p_source
       AND s.source <> 'pi'
       AND s.subject_id = ANY (p_subjects)
       AND s.metric_id <> 'rhr_delta'
       AND s.at >= timezone('Asia/Taipei', (p_since - insight_usual_days())::timestamp)
     GROUP BY s.subject_id, s.metric_id, insight_local_day(s.at), m.agg
  ), based AS (
    SELECT d.*,
           insight_baseline(array_agg(d.value) OVER (
             PARTITION BY d.subject_id, d.metric_id
             ORDER BY d.day - DATE '2000-01-01'
             RANGE BETWEEN insight_usual_days() PRECEDING AND 1 PRECEDING)) AS baseline
      FROM daily d
  )
  SELECT b.subject_id, b.metric_id, b.day, b.value, b.n, b.baseline, b.value - b.baseline
    FROM based b
   WHERE b.day >= p_since
$$;

GRANT SELECT ON insight_pi_day TO telehealth_reader;
