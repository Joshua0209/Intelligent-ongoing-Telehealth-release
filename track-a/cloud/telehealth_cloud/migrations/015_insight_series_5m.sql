-- The series the free comparison reads: the Pi in five-minute buckets (`insight_pi_5m`), everything else as
-- `insight_series` has it. A range of days over raw Pi samples (about two million a day per UNO) does not fit the
-- dashboard role's 15 s timeout; the buckets do, at any range the Pi's retention and the job cover.
--
-- A row is a value at a time with the weight it carries: `w` is how many samples the value is the mean of (a watch
-- value is one), `n` how many samples it stands for, so a mean over rows is `sum(value * w) / sum(w)` and a sample count
-- is `sum(n)`, as over the samples themselves. A Pi bucket sits at its start, which is also where
-- `insight_metric.coverage_bucket_s` (300 s) counts a Pi metric covered.

CREATE VIEW insight_series_5m AS
SELECT bucket AS at, 'pi'::text AS source, device_id AS subject_id, metric_id,
       value_sum / value_n AS value, value_n AS w, n
  FROM insight_pi_5m
 WHERE value_n > 0
UNION ALL
SELECT at, source, subject_id, metric_id, value, (value IS NOT NULL)::int::bigint, 1::bigint
  FROM insight_series
 WHERE source <> 'pi';

GRANT SELECT ON insight_series_5m TO telehealth_reader;
