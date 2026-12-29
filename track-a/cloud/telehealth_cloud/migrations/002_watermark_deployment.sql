-- The stream watermark counts per deployment as well as per device and stream (cloud-design.md section 8).
--
-- The Pi counts the samples it had accepted for the deployment it is bound to, and the backfill comparison sets
-- that against this table. A watermark that adds the deployments of one stream together lets the samples of an
-- earlier deployment hide what a later one lost. A record key (device, stream, seq) belongs to one deployment for
-- good (the unique index, and a resend that names another deployment is a conflict), so splitting the count by
-- deployment is exact for everything counted from now on.
--
-- Existing totals take the deployment of the newest point still stored for the stream, else the one named by
-- `latest_metric`. A total that cannot be placed (all its points past retention and no latest reading) is dropped:
-- the Pi then reports more than the cloud holds, a backfill is requested once and closes `unmatched`, and the
-- row counts from there. A stream that already spanned deployments keeps its whole earlier total under the newest
-- one; that is the overcount this change stops adding to.
ALTER TABLE stream_watermark ADD COLUMN deployment_id TEXT;

UPDATE stream_watermark w SET deployment_id = COALESCE(
  (SELECT p.deployment_id FROM telemetry_point p
    WHERE p.device_id = w.device_id AND p.stream_id = w.stream_id ORDER BY p.timeline_at DESC LIMIT 1),
  (SELECT l.deployment_id FROM latest_metric l
    WHERE l.device_id = w.device_id AND l.stream_id = w.stream_id ORDER BY l.timeline_at DESC LIMIT 1)
);
DELETE FROM stream_watermark WHERE deployment_id IS NULL;

ALTER TABLE stream_watermark ALTER COLUMN deployment_id SET NOT NULL;
ALTER TABLE stream_watermark DROP CONSTRAINT stream_watermark_pkey;
ALTER TABLE stream_watermark ADD PRIMARY KEY (device_id, deployment_id, stream_id);
