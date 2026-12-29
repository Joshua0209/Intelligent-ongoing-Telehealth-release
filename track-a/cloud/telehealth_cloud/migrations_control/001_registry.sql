-- Control store: who may report what (cloud-design.md section 3). A separate database from the
-- telemetry store, so a saturated telemetry write path cannot stop registry reads or revocation.

CREATE TABLE tenant (
  tenant_id TEXT PRIMARY KEY,
  name      TEXT NOT NULL
);

-- One installation scenario. Query authorisation is per deployment.
CREATE TABLE deployment (
  deployment_id TEXT PRIMARY KEY,
  tenant_id     TEXT NOT NULL REFERENCES tenant (tenant_id),
  name          TEXT NOT NULL
);

-- One Pi. `pending` until its claim is redeemed; `disabled` is the revocation switch.
CREATE TABLE reporter (
  reporter_id TEXT PRIMARY KEY,
  tenant_id   TEXT NOT NULL REFERENCES tenant (tenant_id),
  status      TEXT NOT NULL DEFAULT 'pending' CHECK (status IN ('pending', 'active', 'disabled')),
  group_tag   TEXT,
  created_at  TIMESTAMPTZ NOT NULL DEFAULT now()
);

-- One UNO as a paired identity, never a USB port.
CREATE TABLE device (
  device_id TEXT PRIMARY KEY,
  tenant_id TEXT NOT NULL REFERENCES tenant (tenant_id)
);

-- Reassigning ends the old row and adds a new one; an old row's deployment is never rewritten.
CREATE TABLE assignment (
  assignment_id BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
  reporter_id   TEXT NOT NULL REFERENCES reporter (reporter_id),
  device_id     TEXT NOT NULL REFERENCES device (device_id),
  deployment_id TEXT NOT NULL REFERENCES deployment (deployment_id),
  valid_from    TIMESTAMPTZ NOT NULL,
  valid_to      TIMESTAMPTZ,
  CHECK (valid_to IS NULL OR valid_to > valid_from)
);
CREATE INDEX assignment_reporter ON assignment (reporter_id);
-- A UNO reports through one Pi at a time.
CREATE UNIQUE INDEX assignment_open_device ON assignment (device_id) WHERE valid_to IS NULL;

-- One-time pairing code. Only its hash is stored.
CREATE TABLE claim (
  claim_id   BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
  reporter_id TEXT NOT NULL REFERENCES reporter (reporter_id),
  token_hash TEXT NOT NULL UNIQUE,
  created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
  expires_at TIMESTAMPTZ NOT NULL,
  used_at    TIMESTAMPTZ
);

-- Every certificate the project CA issued for a reporter. Ingest looks a request up by serial number.
-- A renewal adds a row; the old one stays valid until it expires.
CREATE TABLE reporter_certificate (
  serial      TEXT PRIMARY KEY,  -- lower-case hex without leading zeros
  reporter_id TEXT NOT NULL REFERENCES reporter (reporter_id),
  not_before  TIMESTAMPTZ NOT NULL,
  not_after   TIMESTAMPTZ NOT NULL,
  issued_at   TIMESTAMPTZ NOT NULL,
  claim_id    BIGINT REFERENCES claim (claim_id)
);
CREATE INDEX reporter_certificate_reporter ON reporter_certificate (reporter_id, not_after DESC);
