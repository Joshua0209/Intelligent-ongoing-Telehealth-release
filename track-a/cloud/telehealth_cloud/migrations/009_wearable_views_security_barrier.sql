-- The attributed wearable views keep what lies outside a participant's authorization period from the dashboard
-- role, but as plain views they let the reader's own WHERE clause run on a row before the attribution join drops it:
-- `WHERE 1 / (value - 72) > 0` raises an error for a stored value of 72 that the view never returns, so a Grafana
-- user could read unattributed values one probe at a time. A security barrier view applies its own join and filters
-- first, and a caller's condition only sees the rows the view returns. The index-friendly conditions on the time
-- and the metric still reach the table scan, because their operators are leakproof.
ALTER VIEW wearable_sample_attributed SET (security_barrier = true);
ALTER VIEW wearable_sleep_effective SET (security_barrier = true);
