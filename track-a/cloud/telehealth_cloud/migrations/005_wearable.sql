-- Wearable store (docs/track-a/garmin-design.md, 2.3 and 2.7).
--
-- It shares this database with the Pi telemetry but not its rules: a Garmin summary is sent again, with the
-- same or a longer duration, every time the phone syncs, and the newest replaces the old one (2.4). Every
-- table carries `source`, so the Personal API or a Labfront export can write the same tables later.
-- Times are what the watch measured (`device_measured`), in UTC.

-- The authorization periods, a copy the loader replaces from the DynamoDB registry on every run. A query
-- joins it by measurement time, so correcting a period or a withdrawal needs no rewrite of the samples.
CREATE TABLE wearable_link (
  source         TEXT NOT NULL,
  source_user_id TEXT NOT NULL,
  participant_id TEXT NOT NULL,
  deployment_id  TEXT NOT NULL,
  valid_from     TIMESTAMPTZ NOT NULL,
  valid_to       TIMESTAMPTZ,
  PRIMARY KEY (source, source_user_id, valid_from),
  CHECK (valid_to IS NULL OR valid_to >= valid_from)
);

-- One row per Garmin record: the version in use. `variant` keeps records that share a start time apart: the
-- activity type of an epoch, `all_day` or `on_demand` for pulse ox, empty for the rest.
CREATE TABLE wearable_summary (
  source         TEXT NOT NULL,
  source_user_id TEXT NOT NULL,
  summary_type   TEXT NOT NULL,
  start_time     TIMESTAMPTZ NOT NULL,
  variant        TEXT NOT NULL,
  duration_s     INTEGER NOT NULL CHECK (duration_s >= 0),
  calendar_date  DATE,
  record         JSONB NOT NULL,
  record_digest  TEXT NOT NULL,
  received_at    TIMESTAMPTZ NOT NULL,
  PRIMARY KEY (source, source_user_id, summary_type, start_time, variant)
);

-- Values taken out of the summaries. `span_s` is the length of an interval value (an epoch's steps, a day's
-- resting heart rate) and 0 for an instant. `summary_*` name the summary a row came from, so replacing that
-- summary replaces exactly its rows. An invalid or missing reading keeps no value and says why.
CREATE TABLE wearable_sample (
  source          TEXT NOT NULL,
  source_user_id  TEXT NOT NULL,
  metric_id       TEXT NOT NULL,
  sample_at       TIMESTAMPTZ NOT NULL,
  time_basis      TEXT NOT NULL DEFAULT 'device_measured' CHECK (time_basis = 'device_measured'),
  value           DOUBLE PRECISION,
  quality         TEXT NOT NULL CHECK (quality IN ('valid', 'invalid', 'missing')),
  error_code      TEXT,
  span_s          INTEGER NOT NULL DEFAULT 0 CHECK (span_s >= 0),
  summary_type    TEXT NOT NULL,
  summary_start   TIMESTAMPTZ NOT NULL,
  summary_variant TEXT NOT NULL,
  CHECK ((quality = 'valid') = (value IS NOT NULL))
);
SELECT create_hypertable('wearable_sample', 'sample_at', chunk_time_interval => INTERVAL '7 days');
CREATE UNIQUE INDEX wearable_sample_key ON wearable_sample (source, source_user_id, metric_id, sample_at);
CREATE INDEX wearable_sample_summary
  ON wearable_sample (source, source_user_id, summary_type, summary_start, summary_variant);

-- Two versions of one record with the same duration and different content (2.4, rule 4): the newer by
-- reception was adopted, and the pair is kept for a person to check.
CREATE TABLE wearable_conflict (
  conflict_id     BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
  source          TEXT NOT NULL,
  source_user_id  TEXT NOT NULL,
  summary_type    TEXT NOT NULL,
  start_time      TIMESTAMPTZ NOT NULL,
  variant         TEXT NOT NULL,
  old_digest      TEXT NOT NULL,
  old_received_at TIMESTAMPTZ NOT NULL,
  new_digest      TEXT NOT NULL,
  new_received_at TIMESTAMPTZ NOT NULL,
  adopted         TEXT NOT NULL CHECK (adopted IN ('old', 'new')),
  detected_at     TIMESTAMPTZ NOT NULL DEFAULT now()
);

-- The same pair of versions is recorded once, whichever is read first and however often a run is repeated.
CREATE UNIQUE INDEX wearable_conflict_pair ON wearable_conflict (
  source, source_user_id, summary_type, start_time, variant,
  least(old_digest, new_digest), greatest(old_digest, new_digest)
);

-- Raw objects the loader finished: listing S3 is cheap, reading every object again each run is not.
CREATE TABLE wearable_loaded_object (
  object_key TEXT PRIMARY KEY,
  loaded_at  TIMESTAMPTZ NOT NULL DEFAULT now()
);

-- A value is attributed to the participant whose period holds it. An instant belongs to the period that
-- contains it; an interval value only when the whole interval does, so one that straddles a reassignment
-- belongs to nobody. A sample outside every period is not returned.
CREATE VIEW wearable_sample_attributed AS
SELECT s.*, l.participant_id, l.deployment_id
  FROM wearable_sample s
  JOIN wearable_link l
    ON l.source = s.source AND l.source_user_id = s.source_user_id
   AND s.sample_at >= l.valid_from
   AND (l.valid_to IS NULL
        OR (s.sample_at < l.valid_to AND s.sample_at + make_interval(secs => s.span_s) <= l.valid_to));

-- One sleep per night and user (2.4): a person may move the start or end, which changes the record's start
-- time, so the old and new versions are different rows. The manual version wins; otherwise the latest received.
-- The winner is chosen first and attributed after: a night whose current version does not lie inside one period
-- belongs to nobody, and does not fall back to the version it replaced.
CREATE VIEW wearable_sleep_effective AS
WITH winner AS (
  SELECT DISTINCT ON (source, source_user_id, calendar_date) *
    FROM wearable_summary
   WHERE summary_type = 'sleeps' AND calendar_date IS NOT NULL
   ORDER BY source, source_user_id, calendar_date,
            COALESCE(record ->> 'validation' IN ('MANUAL', 'AUTO_MANUAL'), false) DESC,
            received_at DESC
)
SELECT w.*, l.participant_id, l.deployment_id
  FROM winner w
  JOIN wearable_link l
    ON l.source = w.source AND l.source_user_id = w.source_user_id
   AND w.start_time >= l.valid_from
   AND (l.valid_to IS NULL
        OR (w.start_time < l.valid_to AND w.start_time + make_interval(secs => w.duration_s) <= l.valid_to));
