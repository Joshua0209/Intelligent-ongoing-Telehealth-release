"""Runtime settings for the ingest service, read from the environment."""

from __future__ import annotations

import os
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path

# An upper bound that also keeps `timedelta` from overflowing and a typo from granting years of backlog.
MAX_BACKFILL_WINDOW_S = 365 * 86400.0


@dataclass(frozen=True)
class Settings:
    database_url: str = "postgresql://telehealth:telehealth@localhost:5432/telehealth"
    # Registry of reporters, certificates and assignments: a separate database from the telemetry store.
    control_database_url: str = "postgresql://telehealth:telehealth@localhost:5433/telehealth_control"
    # How long a registry answer is reused. A disabled reporter is refused within this time; with the
    # control store down, an expired answer is not reused and the request gets 503.
    auth_cache_ttl_s: float = 60.0
    # How long after an assignment ends the Pi may still deliver the records made during it. The Pi gives up
    # on a batch 7 days after creating it, so a day more covers a batch frozen at the last moment. Later
    # batches of the ended assignment are refused with 403 `backfill_expired`.
    backfill_window_s: float = 8 * 86400.0
    # The project CA, used by the provisioning service only.
    ca_url: str = "https://ca:9000"
    ca_root_path: Path | None = None
    ca_provisioner: str = "pi-provisioning"
    ca_provisioner_key_path: Path | None = None
    # Requests handled at once by this replica. Above it the answer is 429, so the Pi backs off
    # instead of queueing behind the database.
    max_inflight: int = 32
    pool_max: int = 10
    # How long a request waits for a database connection before the answer is 503.
    pool_timeout_s: float = 2.0
    retry_after_s: int = 5
    # Query API admission. A tenant may have this many requests in flight (and `max_inflight` all together, whichever is reached first), so
    # one client cannot take every worker.
    query_tenant_inflight: int = 8
    # Token lookups in flight, a pool of their own: a flood of wrong tokens can hold only this many control-store
    # connections, whatever `max_inflight` is.
    query_verify_inflight: int = 4
    # A source that sends this many bad tokens within the window is refused with 429 until the window ends. At most
    # `query_auth_max_sources` sources are remembered, so the map cannot grow with the number of attackers.
    query_auth_failures: int = 20
    query_auth_window_s: float = 60.0
    query_auth_max_sources: int = 10_000
    # Proxies in front of the Query API that each append the peer they saw to X-Forwarded-For (the ALB: 1). The
    # client address is the entry that many from the right. 0 when clients connect directly.
    trusted_proxy_hops: int = 1
    # Login password of the read-only `telehealth_reader` role (dashboards). `migrate` sets it; unset leaves the
    # role without a login.
    reader_password: str | None = field(default=None, repr=False)

    def __post_init__(self) -> None:
        if self.max_inflight <= 0 or self.pool_max <= 0 or self.retry_after_s <= 0 or self.pool_timeout_s <= 0:
            raise ValueError("max_inflight, pool_max, pool_timeout_s and retry_after_s must be positive")
        if min(self.query_tenant_inflight, self.query_verify_inflight, self.query_auth_failures, self.query_auth_max_sources) <= 0:
            raise ValueError(
                "query_tenant_inflight, query_verify_inflight, query_auth_failures and query_auth_max_sources must be positive"
            )
        if not self.query_auth_window_s > 0:
            raise ValueError("query_auth_window_s must be positive")
        if self.trusted_proxy_hops < 0:
            raise ValueError("trusted_proxy_hops must not be negative")
        if self.reader_password == "":
            raise ValueError("reader_password must not be empty")
        if not self.auth_cache_ttl_s > 0:
            raise ValueError("auth_cache_ttl_s must be positive")
        if not 0 < self.backfill_window_s < MAX_BACKFILL_WINDOW_S:
            raise ValueError(f"backfill_window_s must be positive and below {MAX_BACKFILL_WINDOW_S:g}")

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None, **overrides: object) -> Settings:
        """Environment first, then non-None overrides (command-line options), validated once."""
        env = os.environ if env is None else env
        fields: dict[str, object] = {}
        if "TELEHEALTH_DATABASE_URL" in env:
            fields["database_url"] = env["TELEHEALTH_DATABASE_URL"]
        if "TELEHEALTH_MAX_INFLIGHT" in env:
            fields["max_inflight"] = int(env["TELEHEALTH_MAX_INFLIGHT"])
        if "TELEHEALTH_POOL_MAX" in env:
            fields["pool_max"] = int(env["TELEHEALTH_POOL_MAX"])
        if "TELEHEALTH_POOL_TIMEOUT_S" in env:
            fields["pool_timeout_s"] = float(env["TELEHEALTH_POOL_TIMEOUT_S"])
        if "TELEHEALTH_RETRY_AFTER_S" in env:
            fields["retry_after_s"] = int(env["TELEHEALTH_RETRY_AFTER_S"])
        if "TELEHEALTH_QUERY_TENANT_INFLIGHT" in env:
            fields["query_tenant_inflight"] = int(env["TELEHEALTH_QUERY_TENANT_INFLIGHT"])
        if "TELEHEALTH_QUERY_VERIFY_INFLIGHT" in env:
            fields["query_verify_inflight"] = int(env["TELEHEALTH_QUERY_VERIFY_INFLIGHT"])
        if "TELEHEALTH_QUERY_AUTH_FAILURES" in env:
            fields["query_auth_failures"] = int(env["TELEHEALTH_QUERY_AUTH_FAILURES"])
        if "TELEHEALTH_QUERY_AUTH_WINDOW_S" in env:
            fields["query_auth_window_s"] = float(env["TELEHEALTH_QUERY_AUTH_WINDOW_S"])
        if "TELEHEALTH_QUERY_AUTH_MAX_SOURCES" in env:
            fields["query_auth_max_sources"] = int(env["TELEHEALTH_QUERY_AUTH_MAX_SOURCES"])
        if "TELEHEALTH_TRUSTED_PROXY_HOPS" in env:
            fields["trusted_proxy_hops"] = int(env["TELEHEALTH_TRUSTED_PROXY_HOPS"])
        if "TELEHEALTH_READER_PASSWORD" in env:
            fields["reader_password"] = env["TELEHEALTH_READER_PASSWORD"]
        if "TELEHEALTH_CONTROL_DATABASE_URL" in env:
            fields["control_database_url"] = env["TELEHEALTH_CONTROL_DATABASE_URL"]
        if "TELEHEALTH_AUTH_CACHE_TTL_S" in env:
            fields["auth_cache_ttl_s"] = float(env["TELEHEALTH_AUTH_CACHE_TTL_S"])
        if "TELEHEALTH_BACKFILL_WINDOW_S" in env:
            fields["backfill_window_s"] = float(env["TELEHEALTH_BACKFILL_WINDOW_S"])
        if "TELEHEALTH_CA_URL" in env:
            fields["ca_url"] = env["TELEHEALTH_CA_URL"]
        if "TELEHEALTH_CA_ROOT" in env:
            fields["ca_root_path"] = Path(env["TELEHEALTH_CA_ROOT"])
        if "TELEHEALTH_CA_PROVISIONER" in env:
            fields["ca_provisioner"] = env["TELEHEALTH_CA_PROVISIONER"]
        if "TELEHEALTH_CA_PROVISIONER_KEY" in env:
            fields["ca_provisioner_key_path"] = Path(env["TELEHEALTH_CA_PROVISIONER_KEY"])
        fields.update({name: value for name, value in overrides.items() if value is not None})
        return cls(**fields)
