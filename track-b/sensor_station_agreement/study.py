"""The frozen analysis (PROTOCOL.md): align each UNO with the reference stations and summarise the differences.

``analyze`` returns ``(private, public)``. ``private`` keeps the hourly pairs for the researcher and never leaves
``.private/``; ``public`` holds only aggregates that passed the disclosure gates.
"""
from __future__ import annotations

import math
import warnings
from datetime import date

import numpy as np

from . import agreement as ag
from . import sensor, station

PROTOCOL_VERSION = "1.1"
FIRST_DAY = date(2026, 12, 14)
LAST_DAY = date(2026, 12, 20)
DEVICES = ("uno-01", "uno-002")
VARIABLES = ("temp_c", "rh_pct", "dew_point_c")
WINDOWS = ("primary", "s1", "s2")
MEDIAN_REFERENCE = "median5"
MIN_STATIONS_FOR_MEDIAN = 3
UTC_OFFSET_S = 8 * 3600


def day_ids(stamps: list[int]) -> np.ndarray:
    """Report day of each stamp (the 00:00 stamp belongs to the day that just ended)."""
    return np.array([(s - 60 + UTC_OFFSET_S) // 86400 for s in stamps])


def local_hours(stamps: list[int]) -> np.ndarray:
    return np.array([((s + UTC_OFFSET_S) // 3600) % 24 for s in stamps])


def _median_of(arrays: list[np.ndarray]) -> np.ndarray:
    stack = np.vstack(arrays)
    present = np.isfinite(stack).sum(axis=0)
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", RuntimeWarning)  # all-NaN columns are masked below
        median = np.nanmedian(stack, axis=0)
    return np.where(present >= MIN_STATIONS_FOR_MEDIAN, median, np.nan)


def _with_dew_point(series: dict[str, np.ndarray]) -> dict[str, np.ndarray]:
    return {**series, "dew_point_c": ag.dew_point(series["temp_c"], series["rh_pct"])}


def _station_references(station_payloads: dict, grid: list[int]) -> tuple[dict, dict, bool]:
    """Per-station series, the quality-gated reference set (plus the regional median) and a station report."""
    raw = {sid: _with_dew_point(station.station_arrays(station_payloads[sid], sid, grid)) for sid in station.STATIONS}
    report, used = {}, []
    for sid, series in raw.items():
        temp_share = float(np.isfinite(series["temp_c"]).mean())
        report[sid] = {"valid_temp_share": round(temp_share, 4),
                       "valid_rh_share": round(float(np.isfinite(series["rh_pct"]).mean()), 4),
                       "used": temp_share >= station.MIN_VALID_SHARE}
        if report[sid]["used"]:
            used.append(sid)
    references = {sid: raw[sid] for sid in used}
    if len(used) >= MIN_STATIONS_FOR_MEDIAN:
        references[MEDIAN_REFERENCE] = {v: _median_of([raw[s][v] for s in used]) for v in VARIABLES}
    else:
        references[MEDIAN_REFERENCE] = {v: np.full(len(grid), np.nan) for v in VARIABLES}
    # PROTOCOL 4.9: the spread is over all reference stations, not only the ones that passed the pairing gate
    spread = {v: ag.station_spread({s: raw[s][v] for s in raw}, station.PRIMARY_STATION) for v in ("temp_c", "rh_pct")}
    return references, {"stations": report, "spread": spread}, station.PRIMARY_STATION in used


def sensor_window() -> tuple[int, int]:
    """The ``[start, end)`` epochs the sensor snapshot must cover: the station grid plus an hour (S1 reaches 30 min out)."""
    grid = station.stamp_grid(FIRST_DAY, LAST_DAY)
    margin = station.HOUR_S
    return grid[0] - margin, grid[-1] + margin


def _check_snapshot(payload: dict, devices: tuple[str, ...]) -> None:
    """A snapshot that does not match the protocol's devices, metrics and window is an input error, not a thin cell."""
    start, end = sensor_window()
    listed = set(payload.get("devices", ()))
    first, last = payload.get("start_epoch"), payload.get("end_epoch")
    if (payload.get("metrics") != list(sensor.METRICS) or not set(devices) <= listed
            or not isinstance(first, int) or not isinstance(last, int) or first > start or last < end):
        raise ValueError("Sensor snapshot does not match the protocol's devices, metrics or window")
    if any(row[0] not in listed for row in payload["rows"]):
        raise ValueError("Sensor snapshot holds rows for a device it did not request")


def _sensor_windows(device_buckets: dict, grid: list[int]) -> tuple[dict, dict]:
    """Sensor series per window definition on the station grid, and notes."""
    temp_b, rh_b = device_buckets.get("temp_c", {}), device_buckets.get("rh_pct", {})
    temp_primary, _ = sensor.window_series(temp_b, grid, sensor.PRIMARY)
    rh_primary, _ = sensor.window_series(rh_b, grid, sensor.PRIMARY)
    temp_hourly, totals = sensor.window_series(temp_b, grid, sensor.HOURLY)
    rh_hourly, _ = sensor.window_series(rh_b, grid, sensor.HOURLY)
    burst = totals > sensor.BURST_SAMPLES_PER_HOUR
    windows = {
        "primary": {"temp_c": temp_primary, "rh_pct": rh_primary},
        "s1": {"temp_c": temp_hourly, "rh_pct": rh_hourly},
        "s2": {"temp_c": np.where(burst, np.nan, temp_primary), "rh_pct": np.where(burst, np.nan, rh_primary)},
    }
    notes = {"burst_hours": int(burst.sum()), "primary_temp_hours": int(np.isfinite(temp_primary).sum()),
             "primary_rh_hours": int(np.isfinite(rh_primary).sum())}
    return {name: _with_dew_point(series) for name, series in windows.items()}, notes


def _cell(device, reference, variable, window, sensor_values, ref_series, day, hour) -> dict:
    pairs = ag.make_pairs(sensor_values, ref_series[variable], day, hour)
    head = {"device": device, "variable": variable, "reference": reference, "window": window,
            "primary": reference == station.PRIMARY_STATION and window == "primary"}
    if pairs.n < ag.MIN_PAIRS:
        return {**head, "n": pairs.n, "withheld": f"n<{ag.MIN_PAIRS}"}
    rng = np.random.default_rng(ag.cell_seed(device, reference, variable, window))
    cell = {**head, **ag.point_stats(pairs, variable), "ci": ag.day_block_ci(pairs, rng), "bands": ag.band_stats(pairs)}
    if variable == "temp_c" and window == "primary":
        cell["daily_range"] = ag.daily_range_stats(pairs)
    return cell


def _jsonable(value):
    if isinstance(value, dict):
        return {str(k): _jsonable(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_jsonable(v) for v in value]
    if isinstance(value, np.ndarray):
        return [_jsonable(v) for v in value.tolist()]
    if isinstance(value, (np.floating, float)):
        return None if not math.isfinite(value) else round(float(value), 4)
    if isinstance(value, np.integer):
        return int(value)
    return value


def analyze(sensor_payload: dict, station_payloads: dict, devices: tuple[str, ...] = DEVICES) -> tuple[dict, dict]:
    grid = station.stamp_grid(FIRST_DAY, LAST_DAY)
    day, hour = day_ids(grid), local_hours(grid)
    _check_snapshot(sensor_payload, devices)
    buckets = sensor.load_buckets(sensor_payload)
    references, station_report, primary_used = _station_references(station_payloads, grid)

    cells, device_notes, hourly = [], {}, {}
    for device in devices:
        windows, device_notes[device] = _sensor_windows(buckets.get(device, {}), grid)
        hourly[device] = {name: windows["primary"][name] for name in VARIABLES}
        for reference, ref_series in references.items():
            for variable in VARIABLES:
                for window in WINDOWS:
                    cells.append(_cell(device, reference, variable, window, windows[window][variable], ref_series,
                                       day, hour))

    primary_cells = [c for c in cells if c["primary"]]
    releasable = [c for c in primary_cells if "withheld" not in c]
    status = "complete" if primary_used and releasable else "withheld"
    public = _jsonable({
        "protocol_version": PROTOCOL_VERSION,
        "status": status,
        "exploratory": not primary_used,
        "window": {"first_day": FIRST_DAY.isoformat(), "last_day": LAST_DAY.isoformat(), "stamps": len(grid)},
        "devices": device_notes,
        "stations": station_report["stations"],
        "station_spread": station_report["spread"],
        "primary_cells_released": len(releasable),
        "primary_cells_total": len(devices) * len(VARIABLES),
        "cells": cells,
    })
    private = _jsonable({
        "stamps_epoch": grid,
        "sensor_primary": hourly,
        "references": {ref: {v: series[v] for v in VARIABLES} for ref, series in references.items()},
    })
    return private, public
