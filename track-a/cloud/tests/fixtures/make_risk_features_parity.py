"""Regenerate risk_features_parity.json and risk_features_parity_short.json: what the research pipeline computes on a
synthetic series, with Wave 12's windows (28/20 days, 60/40) and with the short windows of rhr_distribution_short.

Run from the repository root (it needs pandas, which the cloud package does not):

    PYTHONPATH=track-b uv run --no-project --with numpy --with pandas --with scipy --with scikit-learn \
        python track-a/cloud/tests/fixtures/make_risk_features_parity.py

The data is made up here; no participant data is read. tests/test_risk_features.py feeds the same days to
telehealth_cloud.risk.features and compares every feature.
"""

from __future__ import annotations

import json
from pathlib import Path

import numpy as np
import pandas as pd
from rhr_common import panels
from rhr_common.garmin import personal_anomalies

# file -> (baseline_days, min_baseline_days, behavior_days, min_behavior_days)
VARIANTS = {"risk_features_parity.json": (28, 20, 60, 40), "risk_features_parity_short.json": (7, 5, 14, 3)}
START = pd.Timestamp("2021-03-01")
DAYS = 100


def synthetic() -> pd.DataFrame:
    """Two people with the irregularities the definitions have to handle: days the watch sent nothing, a twelve day gap,
    days with no steps (the wear check turns their RHR into unknown), missing sleep and stress, and a raised stretch."""
    rng = np.random.default_rng(20261216)
    rows = []
    for participant, level in (("A", 58), ("B", 66)):
        for i in range(DAYS):
            if (participant == "B" and 40 <= i < 52) or rng.random() < 0.08:
                continue
            rhr = level + 3 * np.sin(i / 9) + rng.normal(0, 1.5) + (6 if i in (70, 71) else 0)
            rows.append(
                {
                    "participant_id": participant,
                    "date": START + pd.Timedelta(days=i),
                    "rhr": np.nan if rng.random() < 0.05 else float(round(rhr)),
                    "steps": 0.0 if rng.random() < 0.06 else float(rng.integers(1500, 14000)),
                    "sleep_hours": np.nan if rng.random() < 0.15 else round(float(rng.normal(7, 1)), 1),
                    "stress": np.nan if rng.random() < 0.2 else float(rng.integers(15, 60)),
                }
            )
    return pd.DataFrame(rows)


def number(value: float) -> float | None:
    return None if pd.isna(value) else float(value)


def build(garmin: pd.DataFrame, windows: tuple[int, int, int, int]) -> dict:
    baseline_days, min_baseline, behavior_days, min_behavior = windows
    panel = panels.add_weekday_dummies(panels.rhr_panel(garmin, baseline_days, min_baseline))
    panel = panel.merge(
        panels.behavior_features(garmin, panels.TRAIN_END, behavior_days, min_behavior),
        on=["participant_id", "date"],
        how="left",
    )
    sets = panels.feature_sets(panel)
    names = [*sets["S"], *sets["G"]]
    _, scales = personal_anomalies(garmin, panels.TRAIN_END, behavior_days, min_behavior)
    spec = {"baseline_days": baseline_days, "min_baseline_days": min_baseline, "behavior_days": behavior_days,
            "min_behavior_days": min_behavior}
    out = {"spec": spec, "behavior_scales": scales, "feature_names": names, "participants": {}}
    for participant, group in garmin.groupby("participant_id"):
        days = [{"date": row.date.date().isoformat(), **{c: number(getattr(row, c)) for c in ("rhr", "steps", "sleep_hours", "stress")}}
                for row in group.itertuples()]
        expected = []
        for row in panel[panel["participant_id"] == participant].itertuples():
            eligible = bool(pd.notna(row.rhr) and pd.notna(row.baseline))
            expected.append({"date": row.date.date().isoformat(), "eligible": eligible,
                             "features": {n: number(getattr(row, n)) for n in names} if eligible else None})
        out["participants"][participant] = {"days": days, "expected": expected}
    return out


def main() -> None:
    garmin = synthetic()
    for name, windows in VARIANTS.items():
        out = build(garmin, windows)
        path = Path(__file__).with_name(name)
        path.write_text(json.dumps(out, indent=None, separators=(",", ":")) + "\n")
        eligible = sum(item["eligible"] for p in out["participants"].values() for item in p["expected"])
        print(f"wrote {name}: {eligible} eligible forecasts, behavior scales {out['behavior_scales']}")


if __name__ == "__main__":
    main()
