-- What the ingest path serialises the resends of one batch on (store.py), instead of an advisory lock.
--
-- Any role can take advisory locks unless a superuser revokes them, so a dashboard reader could hold the key
-- of a batch and keep its resends waiting. A row lock needs UPDATE on the row, which only the app has, and
-- `telehealth_reader` is granted nothing here. A batch maps to one of these rows by its key's hash: two batches
-- that share a row wait for each other for the length of one transaction, which is harmless, and a transaction
-- never holds two of them, so they cannot deadlock.
CREATE TABLE batch_lock (
  slot INTEGER PRIMARY KEY CHECK (slot BETWEEN 0 AND 1023)
);
INSERT INTO batch_lock SELECT slot FROM generate_series(0, 1023) AS slot;
