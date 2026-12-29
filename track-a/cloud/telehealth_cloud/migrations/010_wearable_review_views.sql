-- Four more views the dashboard role may read, so the Garmin dashboard can show what the loader holds beyond the
-- samples and the sleeps. The role still has no privilege on any wearable base table (006): every view below runs
-- with its owner's rights and names the columns it returns.
--
-- Only summary types a dashboard draws are exposed, and only after checking the live store: dailies, moveIQActivities
-- and userMetrics hold data, the other types the project collects (bodyComps, healthSnapshot, bloodPressures,
-- skinTemp, nutrition, hydration, breathingVariations, activities, activityDetails, manuallyUpdatedActivities) had
-- none when this was written. `activityDetails` and `activities` carry GPS, so a new type enters this list when a
-- dashboard shows it, not before. `epochs` hold per-activity-type records that `epoch_steps` has to reconcile before
-- any sum is meaningful; their steps are already in `wearable_sample`, so they stay out.

-- A summary is attributed like a sample (005): an instant to the period that contains it, an interval only when the
-- whole interval lies in one period, so a day that straddles a reassignment belongs to nobody. `record` is the
-- summary in use, as for `wearable_sleep_effective`. Security barrier for the reason 009 gives.
CREATE VIEW wearable_summary_attributed WITH (security_barrier = true) AS
SELECT s.source, s.source_user_id, s.summary_type, s.start_time, s.variant, s.duration_s, s.calendar_date,
       s.record, s.received_at, l.participant_id, l.deployment_id
  FROM wearable_summary s
  JOIN wearable_link l
    ON l.source = s.source AND l.source_user_id = s.source_user_id
   AND s.start_time >= l.valid_from
   AND (l.valid_to IS NULL
        OR (s.start_time < l.valid_to AND s.start_time + make_interval(secs => s.duration_s) <= l.valid_to))
 WHERE s.summary_type IN ('dailies', 'moveIQActivities', 'userMetrics');

-- Which summary types have ever arrived, how many, and when the last one came in: no participant, no user id. A type
-- missing from this view has never been pushed (a participant's account and device produce only the types they can).
CREATE VIEW wearable_summary_status AS
SELECT summary_type,
       count(*) AS summaries,
       count(DISTINCT source_user_id) AS users,
       min(start_time) AS first_start,
       max(start_time) AS last_start,
       max(received_at) AS last_received_at
  FROM wearable_summary
 GROUP BY summary_type;

-- The loader's progress without the object keys, which name Garmin user ids (`raw/garmin/user=<id>/...`), and the
-- number of conflicting versions waiting for a person (`wearable_conflict`).
CREATE VIEW wearable_loader_status AS
SELECT (SELECT count(*) FROM wearable_loaded_object) AS objects_loaded,
       (SELECT max(loaded_at) FROM wearable_loaded_object) AS last_loaded_at,
       (SELECT count(*) FROM wearable_conflict) AS conflicts;

-- The conflicts themselves without the user id or the digests: what differed in kind and when, which is what a
-- person needs to find the pair in the store.
CREATE VIEW wearable_conflict_review AS
SELECT conflict_id, summary_type, variant, start_time, adopted, old_received_at, new_received_at, detected_at
  FROM wearable_conflict;

GRANT SELECT ON wearable_summary_attributed, wearable_summary_status, wearable_loader_status, wearable_conflict_review
  TO telehealth_reader;
