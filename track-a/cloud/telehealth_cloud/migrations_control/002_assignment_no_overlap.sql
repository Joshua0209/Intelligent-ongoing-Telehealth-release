-- A device reports through one Pi at a time, in every period and not just now: the assignments of one
-- device never overlap. Periods are half open ([valid_from, valid_to)), so one that starts when the
-- previous one ended is fine. A device's open assignment has no end, so two open ones overlap: this
-- also covers what the partial unique index `assignment_open_device` guarded.
--
-- btree_gist lets the constraint compare device_id by equality inside a GiST index.
--
-- The ALTER fails with "conflicting key value violates exclusion constraint" when rows written before
-- this migration already overlap (the old index only guarded open rows). Find them, then end or
-- delete the wrong ones by hand and run `migrate` again:
--   SELECT a.assignment_id, b.assignment_id, a.device_id
--     FROM assignment a JOIN assignment b
--       ON a.device_id = b.device_id AND a.assignment_id < b.assignment_id
--      AND tstzrange(a.valid_from, a.valid_to, '[)') && tstzrange(b.valid_from, b.valid_to, '[)');
CREATE EXTENSION IF NOT EXISTS btree_gist;

ALTER TABLE assignment
  ADD CONSTRAINT assignment_device_no_overlap
  EXCLUDE USING gist (device_id WITH =, tstzrange(valid_from, valid_to, '[)') WITH &&);

DROP INDEX assignment_open_device;
