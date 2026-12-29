"""Wave 12's panel on short windows, for a model that has to work on a few days of a person's own data.

Wave 12 needs 20 of the last 28 days with an RHR before a person has a baseline (and 40 of 60 days for the behavior
anomalies), so a participant who has worn the watch for two weeks gets no forecast. Here the personal baseline is the
median of the last ``baseline_days`` (today included) with at least ``min_baseline_days`` of them present, and the
behavior baseline is the median of the ``behavior_days`` before the day with at least ``min_behavior_days``. Everything
else (the 21 ``sg-v1`` features, the 20 classes, the splits, the model) is Wave 12's.

The panel is ``panels.extended_panel`` with these windows, so every feature family (``E``, its placebos, ``EO``, the
F4 families) exists on them too; the windows reach the RHR baseline and the Garmin behavior anomalies only. The
regression check is Wave 12's: with the default windows the same code reproduces the Wave 5 panel.
"""
from __future__ import annotations

from pathlib import Path

from rhr_distribution import design, study
from rhr_distribution.design import Settings

# A moving window that works on a short history: a baseline from five days on (the lags the history does not reach are
# unknown, and so is ``dev_mean7`` below four of them), a behavior anomaly from three days on. Protocol v1.0 asked for
# one day; the model so trained forecast 1 to 2.4 bpm low on one to three days of history, see PROTOCOL.md.
SHORT_WINDOWS = {"baseline_days": 7, "min_baseline_days": 5, "behavior_days": 14, "min_behavior_days": 3}


def short_settings(**changes) -> Settings:
    """Wave 12's settings with the short windows (``changes`` override any field)."""
    return Settings(**{**SHORT_WINDOWS, **changes})


def loaded_from_inputs(inputs, settings: Settings, splits: dict = design.SPLITS) -> study.Loaded:
    return study.loaded_from_inputs(inputs, splits, settings)


def load_inputs_panel(inputs_dir: Path, settings: Settings) -> study.Loaded:
    return study.load_inputs_panel(inputs_dir, settings)


def load_real(settings: Settings):
    """A loader for ``export.build_real``: ``(inputs_dir, splits) -> (Loaded, Garmin table)``."""
    from rhr_common import panels

    def loader(inputs_dir: Path, splits: dict):
        inputs = panels.load_inputs(inputs_dir)
        return loaded_from_inputs(inputs, settings, splits), inputs.garmin

    return loader
