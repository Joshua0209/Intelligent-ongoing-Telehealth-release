"""Runtime settings shared by the collector, uplink and heartbeat processes.

They read the same environment (the systemd units load one EnvironmentFile).
"""

from __future__ import annotations

import os
import re
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Literal
from urllib.parse import urlsplit

ORIGINS = ("hardware", "simulation")
CLOCK_MODES = ("timedatectl", "synced", "unsynced")
DEVICE_ID_PATTERN = r"^[A-Za-z0-9_.-]{1,64}$"

_DEVICE_ID_RE = re.compile(DEVICE_ID_PATTERN)


# The cloud refuses a batch with more records than this.
MAX_BATCH_RECORDS = 1000
REPORTING_PERIOD_BOUNDS = (5, 3600)

Role = Literal["collect", "uplink", "heartbeat"]


@dataclass(frozen=True)
class Settings:
    db_path: Path = Path("telehealth.db")
    # Local pairing identity. Never derived from the USB port.
    device_id: str = "uno-001"
    # Stored with every stream so simulated rows cannot pass as measurements.
    origin: str = "hardware"
    # How the Pi decides its clock can be trusted for edge_received_at.
    clock_mode: str = "timedatectl"
    # Sampling interval assumed until a boot line announces the real one.
    default_interval_ms: int = 5000
    heartbeat_s: float = 10.0
    serial_port: str | None = None
    baudrate: int = 115200
    # Deployment every record is bound to when the Pi receives it. Without one, records stay local
    # and nothing is queued for the cloud.
    deployment_id: str | None = None
    # Cloud device listener base URL (mTLS), read by the uplink and heartbeat.
    cloud_url: str | None = None
    # Private key, client certificate and the CA that signs the cloud's certificates; made by `enroll`.
    identity_dir: Path = Path("identity")
    # How often unbatched records are frozen into a batch and pending batches are sent.
    batch_interval_s: float = 60.0
    batch_max_records: int = 500
    # How often the heartbeat is sent until the cloud's configuration says otherwise (read by the heartbeat only).
    heartbeat_interval_s: float = 60.0

    def __post_init__(self) -> None:
        if not _DEVICE_ID_RE.fullmatch(self.device_id):  # `$` alone would accept a trailing newline
            raise ValueError(f"device_id must match {DEVICE_ID_PATTERN}: {self.device_id!r}")
        if self.origin not in ORIGINS:
            raise ValueError(f"origin must be one of {ORIGINS}: {self.origin!r}")
        if self.clock_mode not in CLOCK_MODES:
            raise ValueError(f"clock_mode must be one of {CLOCK_MODES}: {self.clock_mode!r}")
        if self.default_interval_ms <= 0:
            raise ValueError("default_interval_ms must be positive")
        if self.deployment_id is not None and not _DEVICE_ID_RE.fullmatch(self.deployment_id):
            raise ValueError(f"deployment_id must match {DEVICE_ID_PATTERN}: {self.deployment_id!r}")
        low, high = REPORTING_PERIOD_BOUNDS
        if not low <= self.batch_interval_s <= high:
            raise ValueError(f"batch_interval_s must be from {low} to {high} seconds")
        if not 1 <= self.batch_max_records <= MAX_BATCH_RECORDS:
            raise ValueError(f"batch_max_records must be within 1..{MAX_BATCH_RECORDS}")
        if not low <= self.heartbeat_interval_s <= high:
            raise ValueError(f"heartbeat_interval_s must be from {low} to {high} seconds")
        if self.cloud_url is not None:
            parts = urlsplit(self.cloud_url)
            if parts.scheme not in ("http", "https") or not parts.netloc or parts.query or parts.fragment:
                raise ValueError(f"cloud_url must be an http:// or https:// base URL without query or fragment: {self.cloud_url!r}")

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None, *, role: Role, **overrides: object) -> Settings:
        """Environment for this process, then non-None command-line overrides, validated once.

        Each service reads only the delivery settings it uses, so typos in the shared environment file
        cannot prevent unrelated services from starting."""
        env = os.environ if env is None else env
        fields: dict[str, object] = {}
        if "TELEHEALTH_DB" in env:
            fields["db_path"] = Path(env["TELEHEALTH_DB"])
        if "TELEHEALTH_DEVICE_ID" in env:
            fields["device_id"] = env["TELEHEALTH_DEVICE_ID"]
        if "TELEHEALTH_ORIGIN" in env:
            fields["origin"] = env["TELEHEALTH_ORIGIN"]
        if "TELEHEALTH_CLOCK" in env:
            fields["clock_mode"] = env["TELEHEALTH_CLOCK"]
        if "TELEHEALTH_SERIAL_PORT" in env:
            fields["serial_port"] = env["TELEHEALTH_SERIAL_PORT"]
        if "TELEHEALTH_DEFAULT_INTERVAL_MS" in env:
            fields["default_interval_ms"] = int(env["TELEHEALTH_DEFAULT_INTERVAL_MS"])
        if "TELEHEALTH_DEPLOYMENT_ID" in env:
            fields["deployment_id"] = env["TELEHEALTH_DEPLOYMENT_ID"]
        if role in ("uplink", "heartbeat") and "TELEHEALTH_CLOUD_URL" in env:
            fields["cloud_url"] = env["TELEHEALTH_CLOUD_URL"]
        if role in ("uplink", "heartbeat") and "TELEHEALTH_IDENTITY_DIR" in env:
            fields["identity_dir"] = Path(env["TELEHEALTH_IDENTITY_DIR"])
        if role == "uplink" and "TELEHEALTH_BATCH_INTERVAL_S" in env:
            fields["batch_interval_s"] = float(env["TELEHEALTH_BATCH_INTERVAL_S"])
        if role == "uplink" and "TELEHEALTH_BATCH_MAX_RECORDS" in env:
            fields["batch_max_records"] = int(env["TELEHEALTH_BATCH_MAX_RECORDS"])
        if role == "heartbeat" and "TELEHEALTH_HEARTBEAT_INTERVAL_S" in env:
            fields["heartbeat_interval_s"] = float(env["TELEHEALTH_HEARTBEAT_INTERVAL_S"])
        fields.update({name: value for name, value in overrides.items() if value is not None})
        return cls(**fields)
