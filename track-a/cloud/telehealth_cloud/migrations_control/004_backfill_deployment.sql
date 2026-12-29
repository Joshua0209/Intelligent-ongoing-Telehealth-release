-- Control store, C3 follow-up: the backfill comparison is per (device, deployment, stream), the same scope the Pi
-- counts in and the telemetry store's `stream_watermark` now keeps (telemetry migration 002).
--
-- `presence_stream` is replaced by every heartbeat, so it is emptied and refills within a heartbeat period; only
-- the comparison job's `mismatch_since` mark is lost, and it starts again.
DELETE FROM presence_stream;
ALTER TABLE presence_stream ADD COLUMN deployment_id TEXT NOT NULL;
ALTER TABLE presence_stream DROP CONSTRAINT presence_stream_pkey;
ALTER TABLE presence_stream ADD PRIMARY KEY (reporter_id, device_id, deployment_id, stream_id);

-- A request the cloud withdrew: the stream left the Pi's report, or its device is no longer assigned in that
-- deployment, so there is nothing left to compare or to ask for. It frees its place in the Pi's answers.
ALTER TABLE backfill_request DROP CONSTRAINT backfill_request_outcome_check;
ALTER TABLE backfill_request
  ADD CONSTRAINT backfill_request_outcome_check CHECK (outcome IN ('matched', 'unmatched', 'withdrawn'));

-- Existing requests take the newest deployment their device had with that reporter. One that cannot be placed
-- is withdrawn: nothing in the registry says what it was for.
ALTER TABLE backfill_request ADD COLUMN deployment_id TEXT;
UPDATE backfill_request r SET deployment_id = COALESCE(
  (SELECT a.deployment_id FROM assignment a
    WHERE a.reporter_id = r.reporter_id AND a.device_id = r.device_id ORDER BY a.valid_from DESC LIMIT 1),
  ''
);
UPDATE backfill_request SET state = 'closed', outcome = 'withdrawn', closed_at = now()
 WHERE state = 'open' AND deployment_id = '';
ALTER TABLE backfill_request ALTER COLUMN deployment_id SET NOT NULL;

DROP INDEX backfill_request_open;
CREATE UNIQUE INDEX backfill_request_open
  ON backfill_request (reporter_id, device_id, deployment_id, stream_id) WHERE state = 'open';
DROP INDEX backfill_request_stream;
CREATE INDEX backfill_request_stream
  ON backfill_request (reporter_id, device_id, deployment_id, stream_id, request_id DESC);
