-- What the reconciler takes its turn on (reconcile.py), instead of an advisory lock.
--
-- Any role can take advisory locks unless a superuser revokes them, so a dashboard reader could hold the key and
-- keep the comparison from ever running. A row lock needs UPDATE on the row, which only the app has, and
-- `telehealth_reader` is granted nothing here.
CREATE TABLE coordination_lock (
  name TEXT PRIMARY KEY
);
INSERT INTO coordination_lock (name) VALUES ('reconcile');
