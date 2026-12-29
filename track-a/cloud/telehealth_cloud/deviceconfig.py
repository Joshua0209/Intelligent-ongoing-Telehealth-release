"""Desired configuration of a Pi (cloud-design.md section 8, system-design.md "在線狀態與期望配置").

A version is a complete, immutable set of settings. Which version a reporter should run is decided by
the most specific assignment: its own, then its group tag's, then the default. Rolling out is assigning
the new version to a small group first; rolling back is assigning the old version again.

The Pi applies a version only when it differs from the one it runs and reports the version it runs in
every heartbeat, so convergence is read from `device_presence`, not from any acknowledgement call.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping

import psycopg

from telehealth_cloud.batch import MAX_TEXT, Rejection

# name -> (minimum, maximum), inclusive. Every version carries all of them: a partial version would make
# the Pi merge it with whatever it ran before, and two Pis could then run different "same" versions.
SETTING_BOUNDS: Mapping[str, tuple[int, int]] = {
    "batch_period_s": (5, 3600),
    "heartbeat_period_s": (5, 3600),
    "backfill_records_per_min": (1, 100_000),
}

# The phase is a stable function of the reporter id, so it does not depend on which version is assigned.
PHASE_SPAN_S = 3600


def validate_settings(settings: object) -> dict[str, int]:
    """The settings of a version as stored, or ValueError saying what is wrong with them."""
    if not isinstance(settings, dict):
        raise ValueError("the settings must be an object")
    unknown = sorted(set(settings) - set(SETTING_BOUNDS))
    if unknown:
        raise ValueError(f"unknown settings: {', '.join(unknown)}")
    missing = sorted(set(SETTING_BOUNDS) - set(settings))
    if missing:
        raise ValueError(f"missing settings: {', '.join(missing)}")
    checked: dict[str, int] = {}
    for name, (low, high) in SETTING_BOUNDS.items():
        value = settings[name]
        if isinstance(value, bool) or not isinstance(value, int) or not low <= value <= high:
            raise ValueError(f"{name} must be an integer from {low} to {high}, got {value!r}")
        checked[name] = value
    return checked


def report_phase_s(reporter_id: str) -> int:
    """Offset within a reporting period, spread by hash so a fleet that restarts together does not report together.

    The Pi takes it modulo each of its periods."""
    return int.from_bytes(hashlib.sha256(reporter_id.encode()).digest()[:4], "big") % PHASE_SPAN_S


_RESOLVE = """
SELECT c.config_version, c.settings
  FROM reporter r
  JOIN LATERAL (
    SELECT a.config_version
      FROM config_assignment a
     WHERE (a.scope = 'reporter' AND a.target = r.reporter_id)
        OR (a.scope = 'group' AND a.target = r.group_tag)
        OR a.scope = 'default'
     ORDER BY CASE a.scope WHEN 'reporter' THEN 0 WHEN 'group' THEN 1 ELSE 2 END
     LIMIT 1
  ) chosen ON true
  JOIN desired_config c USING (config_version)
 WHERE r.reporter_id = %s
"""


def resolve(conn: psycopg.Connection, reporter_id: str) -> tuple[str, dict[str, int]]:
    """The version this reporter should run and its settings."""
    row = conn.execute(_RESOLVE, (reporter_id,)).fetchone()
    if row is None:  # the migration installs a default, so only a registry someone emptied by hand gets here
        raise Rejection(503, "no_configuration", "no configuration is assigned to this reporter and there is no default")
    return row[0], row[1]


def create(conn: psycopg.Connection, config_version: str, settings: object) -> None:
    """Add an immutable version. A version name is never reused for different settings.

    The Pi reports the version it runs in every heartbeat, and a heartbeat text field is at most `MAX_TEXT`
    characters: a longer name would make every heartbeat of the Pis that apply it fail."""
    if not config_version or len(config_version) > MAX_TEXT:
        raise ValueError(f"the version name must be 1 to {MAX_TEXT} characters, got {len(config_version)}")
    checked = validate_settings(settings)
    conn.execute(
        "INSERT INTO desired_config (config_version, settings) VALUES (%s, %s::jsonb)",
        (config_version, json.dumps(checked, sort_keys=True)),
    )


def assign(conn: psycopg.Connection, scope: str, target: str, config_version: str) -> None:
    """Point a scope ('reporter' with a reporter id, 'group' with a tag, 'default' with '') at a version."""
    if scope not in ("reporter", "group", "default"):
        raise ValueError(f"unknown scope {scope!r}")
    if (scope == "default") != (target == ""):
        raise ValueError("the default scope has no target, and the other scopes need one")
    if scope == "reporter" and conn.execute("SELECT 1 FROM reporter WHERE reporter_id = %s", (target,)).fetchone() is None:
        raise ValueError(f"unknown reporter {target!r}")
    if conn.execute("SELECT 1 FROM desired_config WHERE config_version = %s", (config_version,)).fetchone() is None:
        raise ValueError(f"unknown configuration version {config_version!r}")
    conn.execute(
        "INSERT INTO config_assignment (scope, target, config_version) VALUES (%s, %s, %s)"
        " ON CONFLICT (scope, target) DO UPDATE SET config_version = EXCLUDED.config_version, assigned_at = now()",
        (scope, target, config_version),
    )
