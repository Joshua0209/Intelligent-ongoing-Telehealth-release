-- Insight views: one series table the comparison dashboards read, so a dashboard never repeats how a value is
-- attributed, what "usual" means, or which Pi sample times are trusted.
--
-- A series is named by (source, subject_id, metric_id). `pi` series belong to a UNO (`subject_id` is its
-- `device_id`); `watch` series belong to a participant. Nothing here pairs a person with a Pi: a dashboard user
-- picks a UNO and a participant separately, and the two are never joined by `deployment_id` (the Pis of one
-- installation share it, and a watch can carry another).
--
-- Security. The Pi branch reads `telemetry_point`, which the dashboard role already reads. Every wearable value
-- comes through `wearable_sample_attributed` and `wearable_sleep_effective`, which are security barriers (009), so a
-- condition of the caller's own never runs on a row that belongs to nobody. These views add no attribution of their
-- own, so they are plain views. A barrier here would let only leakproof conditions (a plain column against a constant)
-- reach the scans, and a time bucket or interval arithmetic on the column is not leakproof: it would then be applied
-- after reading every chunk. `test_insight_views.py` holds the property this depends on: the views below the plain
-- ones stay barriers.

-- The study runs in Taiwan (UTC+8, no daylight saving). A day in these views is a local calendar day, defined here
-- and nowhere else.
CREATE FUNCTION insight_local_day(t timestamptz) RETURNS date
LANGUAGE sql STABLE PARALLEL SAFE
AS $$ SELECT timezone('Asia/Taipei', t)::date $$;

CREATE FUNCTION insight_today() RETURNS date
LANGUAGE sql STABLE PARALLEL SAFE
AS $$ SELECT insight_local_day(now()) $$;

-- "Usual": the median of a subject's values on the previous `insight_usual_days()` calendar days, and only when at
-- least 7 of those days have a value. A day is never part of its own usual. `insight_day` and the `rhr_delta` branch of
-- `insight_series` both read the length of the stretch from `insight_usual_days` and the rule from `insight_baseline`,
-- so each is written once, and a test holds the two to the same answer.
CREATE FUNCTION insight_usual_days() RETURNS integer
LANGUAGE sql IMMUTABLE PARALLEL SAFE
AS $$ SELECT 14 $$;

CREATE FUNCTION insight_baseline(vals double precision[]) RETURNS double precision
LANGUAGE sql IMMUTABLE PARALLEL SAFE
AS $$
  SELECT CASE WHEN count(v) >= 7 THEN percentile_cont(0.5) WITHIN GROUP (ORDER BY v) END
    FROM unnest(vals) AS v
$$;

-- The catalog a metric picker lists. `comparable` says whether the absolute value means the same on every subject:
-- a Pi's ADC counts depend on its own sensor, gain and wiring, so they are compared as a change from the subject's
-- own median, not as counts. `grain` is `day` for a value that exists once per local day. `coverage_bucket_s` is
-- the bucket a coverage figure counts: a metric is covered in a bucket when it has a value there. A Pi metric that
-- has no entry in the list below still appears, under its catalog name and as not comparable.
CREATE VIEW insight_metric AS
SELECT m.*, m.label || CASE WHEN m.source = 'pi' AND NOT m.comparable THEN '（ADC，不可跨 Pi 比）' ELSE '' END AS display
  FROM (
    SELECT c.metric_id,
           'pi'::text AS source,
           COALESCE(l.label, c.name) AS label,
           COALESCE(l.unit, c.unit) AS unit,
           'avg'::text AS agg,
           'sample'::text AS grain,
           COALESCE(l.comparable, false) AS comparable,
           300 AS coverage_bucket_s,
           COALESCE(l.sort_order, 100) AS sort_order
      FROM metric_catalog c
      LEFT JOIN (VALUES
        ('temp_c', '溫度', '°C', true, 1),
        ('rh_pct', '相對濕度', '%', true, 2),
        ('light_raw', '光線', 'ADC', false, 3),
        ('dust_raw', '粉塵', 'ADC', false, 4),
        ('co_raw', '一氧化碳（MQ-7）', 'ADC', false, 5),
        ('sound_raw', '環境聲音', 'ADC', false, 6)
      ) AS l (metric_id, label, unit, comparable, sort_order) USING (metric_id)
    UNION ALL
    SELECT w.metric_id, 'watch', w.label, w.unit, w.agg, w.grain, true, w.coverage_bucket_s, w.sort_order
      FROM (VALUES
        ('hr_bpm', '心率', 'bpm', 'avg', 'sample', 300, 10),
        ('resp_bpm', '呼吸', '次/分', 'avg', 'sample', 300, 11),
        ('stress_level', '壓力', '0 到 100', 'avg', 'sample', 300, 12),
        ('body_battery', 'Body Battery', '0 到 100', 'avg', 'sample', 300, 13),
        ('spo2_pct', '血氧（全天）', '%', 'avg', 'sample', 900, 14),
        ('spo2_spot_pct', '血氧（手動量測）', '%', 'avg', 'sample', 900, 15),
        ('hrv_rmssd_ms', 'HRV（RMSSD）', 'ms', 'avg', 'sample', 900, 16),
        ('steps', '步數（每 15 分鐘）', '步', 'sum', 'sample', 900, 17),
        ('rhr_bpm', '靜息心率', 'bpm', 'avg', 'day', 86400, 20),
        ('rhr_delta', '靜息心率相對平常', 'bpm', 'avg', 'day', 86400, 21),
        ('steps_day', '每日步數', '步', 'avg', 'day', 86400, 22),
        ('sleep_h', '睡眠時數', '小時', 'avg', 'day', 86400, 23),
        ('sleep_score', '睡眠評分', '0 到 100', 'avg', 'day', 86400, 24)
      ) AS w (metric_id, label, unit, agg, grain, coverage_bucket_s, sort_order)
  ) m;

-- Each participant's night as the Garmin store holds it (the version in use, attributed as 005 does): `day` is the
-- calendar date the night ends on, the one Garmin gives it.
CREATE VIEW insight_sleep AS
SELECT participant_id,
       calendar_date AS day,
       start_time AS sleep_start,
       start_time + make_interval(secs => duration_s) AS sleep_end,
       (duration_s / 3600.0)::double precision AS sleep_h,
       CASE WHEN jsonb_typeof(record -> 'overallSleepScore' -> 'value') = 'number'
            THEN (record -> 'overallSleepScore' ->> 'value')::double precision END AS sleep_score
  FROM wearable_sleep_effective
 WHERE duration_s > 0;

-- Every value of every series, at the time it was measured. Pi samples keep the Pi's `edge_received` clock only:
-- `cloud_received` is the time the cloud saw the sample, not when it was taken (a Pi without a clock after an offline
-- reboot), so it never lines up with a watch. A wearable value that Garmin marks invalid or missing is left out.
-- `sleep_h`, `sleep_score` and `rhr_delta` are values of a local day, placed at that day's local midnight.
-- `rhr_delta` is the day's resting heart rate minus its usual (`insight_baseline`), per local day.
CREATE VIEW insight_series AS
SELECT timeline_at AS at, 'pi'::text AS source, device_id AS subject_id, metric_id, value
  FROM telemetry_point
 WHERE time_basis = 'edge_received' AND quality = 'valid'
UNION ALL
SELECT sample_at, 'watch', participant_id, metric_id, value
  FROM wearable_sample_attributed
 WHERE quality = 'valid'
UNION ALL
SELECT timezone('Asia/Taipei', day::timestamp), 'watch', participant_id, 'sleep_h', sleep_h
  FROM insight_sleep
UNION ALL
SELECT timezone('Asia/Taipei', day::timestamp), 'watch', participant_id, 'sleep_score', sleep_score
  FROM insight_sleep
 WHERE sleep_score IS NOT NULL
UNION ALL
SELECT timezone('Asia/Taipei', r.day::timestamp), 'watch', r.participant_id, 'rhr_delta', r.value - r.baseline
  FROM (
    SELECT d.participant_id, d.day, d.value,
           insight_baseline(array_agg(d.value) OVER (
             PARTITION BY d.participant_id
             ORDER BY d.day - DATE '2000-01-01'
             RANGE BETWEEN insight_usual_days() PRECEDING AND 1 PRECEDING)) AS baseline
      FROM (
        SELECT participant_id, insight_local_day(sample_at) AS day, avg(value) AS value
          FROM wearable_sample_attributed
         WHERE metric_id = 'rhr_bpm' AND quality = 'valid'
         GROUP BY participant_id, insight_local_day(sample_at)
      ) d
  ) r
 WHERE r.baseline IS NOT NULL;

-- One value per subject, metric and local day, from `p_since` on, with the subject's usual (`insight_baseline`) and
-- the difference from it. A day's value is the mean of its samples, or the sum for a metric whose catalog `agg` is
-- `sum`; `n` counts the samples. The days of a subject's usual are read from `insight_usual_days()` days before
-- `p_since`, so the first day returned has its own. It is a function so the scan is limited to the subjects asked for before anything is
-- aggregated. `rhr_delta` is not a row here: it is the `delta` of the `rhr_bpm` row.
CREATE FUNCTION insight_day(p_source text, p_subjects text[], p_since date)
RETURNS TABLE (subject_id text, metric_id text, day date, value double precision, n bigint,
               baseline double precision, delta double precision)
LANGUAGE sql STABLE
AS $$
  WITH daily AS (
    SELECT s.subject_id, s.metric_id, insight_local_day(s.at) AS day,
           CASE WHEN m.agg = 'sum' THEN sum(s.value) ELSE avg(s.value) END AS value,
           count(*) AS n
      FROM insight_series s
      JOIN insight_metric m ON m.source = s.source AND m.metric_id = s.metric_id
     WHERE s.source = p_source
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

GRANT SELECT ON insight_metric, insight_sleep, insight_series TO telehealth_reader;
GRANT EXECUTE ON FUNCTION insight_local_day(timestamptz), insight_today(), insight_usual_days(),
  insight_baseline(double precision[]), insight_day(text, text[], date) TO telehealth_reader;
