-- What the distribution model said about a participant's next day: one row per person, origin day and model, holding the
-- whole forecast distribution of the day after (docs/track-a/risk-distribution.md).
--
-- It is derived from health values, so it is treated like them: attributed to the participant whose authorization
-- period covers the data it came from, shown to the dashboard role only through an attributed view, and deleted when the
-- participant withdraws with their data (`wearable_store.delete_users`). `origin_date` is the Garmin calendar date of
-- the day the forecast was made from (it is about the day after); `origin_start_time` and `origin_duration_s` are the
-- interval of that day's daily summary, which is what the view attributes by.
--
-- `probabilities` is the 20 class probabilities. Class `i` is the absolute resting heart rate `rhr_offset + i - 10` bpm,
-- and the two end classes hold everything beyond them (`<=` and `>=`); `rhr_offset` is `ceil(baseline_bpm)`, the median of
-- the last 28 days up to and including the origin day. `expected_rhr`, `p10_rhr` and `p90_rhr` are computed from those
-- probabilities by the writer, and stored so a panel need not.
--
-- The other columns say what moved the forecast away from a reference distribution. There are two references: `population`
-- (the model's reference rows) and `personal` (this participant's own last 28 days, null when fewer than 14 days of
-- features exist). `"references"` is `{"population": [20 probabilities], "personal": [20] | null}`; `contributions` is
-- `{"population": {group: [20 contributions to the class probability]}, "personal": {...} | null}`, summing over groups to
-- the probability minus the reference's for every class; `expected_reference` is each reference's expected RHR in bpm
-- and `expected_shift` is `{"population": {group: bpm}, "personal": ... | null}`, the group's contribution as bpm of the
-- expected RHR. Which groups exist is the model file's choice, not the schema's, so a model with other features needs no
-- migration. `"references"` is a reserved word in SQL, so it is quoted wherever it is named.
--
-- `features` is the input the model saw, by name, for tracing a surprising forecast; the dashboard role cannot read it.
-- `personal_days` is how many days of features the personal reference rests on. `history_days` and
-- `trained_history_days` are the days of RHR history the forecast rests on and the days its model was trained to need (a
-- proof of concept may forecast on fewer; the two columns say so). A model that is run again for the same origin day replaces that day's row.

CREATE TABLE risk_distribution (
  source               TEXT NOT NULL,
  source_user_id       TEXT NOT NULL,
  origin_date          DATE NOT NULL,
  origin_start_time    TIMESTAMPTZ NOT NULL,
  origin_duration_s    INTEGER NOT NULL CHECK (origin_duration_s >= 0),
  baseline_bpm         DOUBLE PRECISION NOT NULL,
  rhr_offset           SMALLINT NOT NULL,
  probabilities        DOUBLE PRECISION[] NOT NULL CHECK (cardinality(probabilities) = 20),
  expected_rhr         DOUBLE PRECISION NOT NULL,
  p10_rhr              SMALLINT NOT NULL,
  p90_rhr              SMALLINT NOT NULL,
  "references"         JSONB NOT NULL,
  contributions        JSONB NOT NULL,
  expected_reference   JSONB NOT NULL,
  expected_shift       JSONB NOT NULL,
  personal_days        SMALLINT,
  features             JSONB NOT NULL DEFAULT '{}',
  model_id             TEXT NOT NULL,
  model_version        TEXT NOT NULL,
  feature_set          TEXT NOT NULL,
  history_days         SMALLINT CHECK (history_days >= 0),
  trained_history_days SMALLINT CHECK (trained_history_days > 0),
  generated_at         TIMESTAMPTZ NOT NULL DEFAULT now(),
  PRIMARY KEY (source, source_user_id, origin_date, model_id)
);

-- A forecast belongs to a participant when the origin day's daily summary lies inside one of their authorization periods:
-- it starts at or after the period's start and, when the period has ended, starts before its end and also ends by it. One
-- that straddles the end of a period is nobody's. Names its columns and leaves out the Garmin user id, the interval the
-- attribution used and the model input. A security barrier for the reason 009 gives: a condition of the reader's own must
-- not run on a row the join drops.
CREATE VIEW risk_distribution_attributed WITH (security_barrier = true) AS
SELECT d.origin_date, d.baseline_bpm, d.rhr_offset, d.probabilities, d.expected_rhr, d.p10_rhr, d.p90_rhr,
       d."references", d.contributions, d.expected_reference, d.expected_shift, d.personal_days,
       d.model_id, d.model_version, d.feature_set, d.history_days, d.trained_history_days, d.generated_at,
       l.participant_id, l.deployment_id
  FROM risk_distribution d
  JOIN wearable_link l
    ON l.source = d.source AND l.source_user_id = d.source_user_id
   AND d.origin_start_time >= l.valid_from
   AND (l.valid_to IS NULL
        OR (d.origin_start_time < l.valid_to
            AND d.origin_start_time + make_interval(secs => d.origin_duration_s) <= l.valid_to));

GRANT SELECT ON risk_distribution_attributed TO telehealth_reader;
