"""Features of the next-day risk model from one participant's daily values. Pure Python: no pandas, no numpy.

A forecast made on day `t` uses only data up to the end of `t` and is about day `t + 1`. The definitions are those of
the research pipeline (track-b: rhr_common/panels.py and rhr_common/garmin.py);
tests/test_risk_features.py compares this code with that pipeline on a synthetic series.

The windows are parameters (`FeatureSpec`) because a model has to be served with the windows it was trained with, so
the model artifact carries them. A feature set is a named, ordered list of features. `build` returns every feature
by name and a model takes the names it was trained on; how a model groups the features to explain a forecast is the
model's own (its artifact lists the groups). A window of days for a sequence model is more names (`rhr_l0` ... `rhr_l13`); a new feature set is another class
registered in `FEATURE_SETS`.
"""

from __future__ import annotations

import math
import statistics
from collections.abc import Callable, Mapping
from dataclasses import asdict, dataclass, fields, replace
from datetime import date, timedelta
from typing import Any, Protocol

MAD_TO_SIGMA = 1.4826  # the robust scale of a median absolute deviation, as in the research
SCALE_FLOOR_BPM = 1.0  # the scale is never smaller than this: an engineering floor, not a medical limit
LAGS = 7  # dev0 ... dev6: the last seven days against the personal baseline
MIN_LAGS_FOR_MEAN = 4
SMOOTHING_DAYS, MIN_SMOOTHING_DAYS = 3, 2
BEHAVIOR = ("steps", "sleep_hours", "stress")

STATE_FEATURES = (
    *(f"dev{k}" for k in range(LAGS)),
    "dev_mean7",
    "scale",
    *(f"wd{d}" for d in range(1, 7)),
)
BEHAVIOR_FEATURES = tuple(name for variable in BEHAVIOR for name in (f"g_{variable}", f"g_{variable}_3d"))


@dataclass(frozen=True)
class Day:
    """One calendar day of a participant. `None` is unknown, never zero."""

    rhr: float | None = None
    steps: float | None = None
    sleep_hours: float | None = None
    stress: float | None = None


def _finite(value: float | None) -> float | None:
    return None if value is None or not math.isfinite(value) else float(value)


def day_from_garmin(*, rhr: float | None, steps: float | None, sleep_hours: float | None, stress: float | None) -> Day:
    """A day with the wear check of the research applied: the resting heart rate counts only on a day with steps > 0.

    Without a wear proxy the RHR becomes unknown, so it is never used as a baseline value or taken for a normal day.
    The behavior values keep what the watch reported, as in the research."""
    rhr, steps, sleep_hours, stress = _finite(rhr), _finite(steps), _finite(sleep_hours), _finite(stress)
    worn = steps is not None and steps > 0
    return Day(rhr if worn else None, steps, sleep_hours, stress)


@dataclass(frozen=True)
class FeatureSpec:
    """The windows. The defaults are the research's; a smaller cohort or a shorter history can use shorter ones, but
    then the model must have been trained with them."""

    baseline_days: int = 28  # the personal baseline is the median RHR of this many days, today included
    min_baseline_days: int = 20  # days with a value needed before there is a baseline at all
    behavior_days: int = 60  # the behavior baseline is the median of this many days before the day itself
    min_behavior_days: int = 40

    def __post_init__(self) -> None:
        for window, minimum in (("baseline_days", "min_baseline_days"), ("behavior_days", "min_behavior_days")):
            if not 0 < getattr(self, minimum) <= getattr(self, window):
                raise ValueError(f"{minimum} must be between 1 and {window}")

    @classmethod
    def from_mapping(cls, raw: Mapping[str, Any]) -> FeatureSpec:
        unknown = set(raw) - {field.name for field in fields(cls)}
        if unknown:
            raise ValueError(f"unknown feature spec keys: {sorted(unknown)}")
        return cls(**raw)

    def to_mapping(self) -> dict[str, int]:
        return asdict(self)


class FeatureBuilder(Protocol):
    feature_set: str
    names: tuple[str, ...]
    trained_history_days: int | None  # the days of history the model was trained to need; None if the set has no such rule

    @property
    def lookback_days(self) -> int:
        """How many days before the origin `build` can read: the caller has to load at least that many."""
        ...

    @property
    def params(self) -> dict[str, Any]: ...

    def build(self, days: Mapping[date, Day], origin: date) -> dict[str, float | None] | None:
        """Every feature by name for the forecast made on `origin`, or None when there is not enough to forecast."""
        ...

    def history_days(self, days: Mapping[date, Day], origin: date) -> int | None:
        """How many days of history the forecast on `origin` rests on, for a set that has such a rule."""
        ...

    def baseline(self, days: Mapping[date, Day], origin: date) -> float | None:
        """The personal RHR baseline of the forecast on `origin` (what the deviations are against), or None."""
        ...

    def with_min_history(self, days: int) -> FeatureBuilder:
        """The same features forecasting on a shorter history, for a proof of concept. What the model was trained to
        need stays in `trained_history_days`, so a forecast made on less can be told apart."""
        ...


def _value(days: Mapping[date, Day], on: date, attribute: str) -> float | None:
    day = days.get(on)
    return None if day is None else getattr(day, attribute)


def _present(days: Mapping[date, Day], last: date, count: int, attribute: str) -> list[float]:
    """The values of the `count` days that end on `last` (included) and have one."""
    values = (_value(days, last - timedelta(k), attribute) for k in range(count))
    return [value for value in values if value is not None]


class StateBehaviorFeatures:
    """Feature set `sg-v1`: the personal RHR state (S) and the Garmin behavior anomalies (G) of the research.

    S: the last seven days of RHR against the median of the last `baseline_days`, their mean, the robust scale of that
    window and the weekday of the day forecast. G: steps, sleep and stress against the personal median of the
    `behavior_days` before the day, divided by the training IQR of those differences (`behavior_scales`), and the mean
    of the last three of them. A day needs an RHR and a baseline to be forecast; a missing G value stays unknown and
    the model fills it in the way it did in training."""

    feature_set = "sg-v1"
    names = (*STATE_FEATURES, *BEHAVIOR_FEATURES)

    def __init__(
        self,
        spec: FeatureSpec | None = None,
        behavior_scales: Mapping[str, float] | None = None,
        trained_history_days: int | None = None,
    ) -> None:
        self.spec = spec or FeatureSpec()
        self.trained_history_days = trained_history_days or self.spec.min_baseline_days
        scales = dict(behavior_scales or {})
        invalid = sorted(name for name, scale in scales.items() if name not in BEHAVIOR or not scale > 0)
        if invalid:
            raise ValueError(f"behavior scales must be positive and for {BEHAVIOR}: {invalid}")
        self.behavior_scales = scales

    @classmethod
    def from_params(cls, params: Mapping[str, Any]) -> StateBehaviorFeatures:
        return cls(FeatureSpec.from_mapping(params.get("spec", {})), params.get("behavior_scales"))

    @property
    def params(self) -> dict[str, Any]:
        return {"spec": self.spec.to_mapping(), "behavior_scales": dict(self.behavior_scales)}

    @property
    def lookback_days(self) -> int:
        # The oldest day read is the start of the behavior window of the day two days back, or of the baseline.
        return max(self.spec.baseline_days - 1, LAGS - 1, self.spec.behavior_days + SMOOTHING_DAYS - 1)

    def history_days(self, days: Mapping[date, Day], origin: date) -> int:
        return len(_present(days, origin, self.spec.baseline_days, "rhr"))

    def baseline(self, days: Mapping[date, Day], origin: date) -> float | None:
        """The median RHR of the last `baseline_days` (`origin` included) when at least `min_baseline_days` of them
        have one: the value `build` takes its deviations against."""
        window = _present(days, origin, self.spec.baseline_days, "rhr")
        return statistics.median(window) if len(window) >= self.spec.min_baseline_days else None

    def with_min_history(self, days: int) -> StateBehaviorFeatures:
        """Forecast with fewer days of RHR in the baseline window than the model was trained to need.

        Only real days count: nothing is filled in. The lags of the days that are missing stay unknown, and the model
        fills them in the way it did in training, with its missing-value indicators set."""
        if not 1 <= days < self.trained_history_days:
            raise ValueError(
                f"the minimum history must be 1 to {self.trained_history_days - 1} days: the model was trained on {self.trained_history_days}"
            )
        return StateBehaviorFeatures(replace(self.spec, min_baseline_days=days), self.behavior_scales, self.trained_history_days)

    def build(self, days: Mapping[date, Day], origin: date) -> dict[str, float | None] | None:
        today = _value(days, origin, "rhr")
        window = _present(days, origin, self.spec.baseline_days, "rhr")
        if today is None or len(window) < self.spec.min_baseline_days:
            return None
        baseline = statistics.median(window)
        mad = statistics.median(abs(value - baseline) for value in window)
        out: dict[str, float | None] = {}
        deviations = []
        for k in range(LAGS):
            value = _value(days, origin - timedelta(k), "rhr")
            deviations.append(None if value is None else value - baseline)
            out[f"dev{k}"] = deviations[-1]
        known = [value for value in deviations if value is not None]
        out["dev_mean7"] = statistics.fmean(known) if len(known) >= MIN_LAGS_FOR_MEAN else None
        out["scale"] = max(SCALE_FLOOR_BPM, MAD_TO_SIGMA * mad)
        target_weekday = (origin + timedelta(1)).weekday()  # Monday is 0 and the dummy-less reference
        for weekday in range(1, 7):
            out[f"wd{weekday}"] = 1.0 if target_weekday == weekday else 0.0
        for variable in BEHAVIOR:
            recent = [self._anomaly(days, variable, origin - timedelta(k)) for k in range(SMOOTHING_DAYS)]
            smoothed = [value for value in recent if value is not None]
            out[f"g_{variable}"] = recent[0]
            out[f"g_{variable}_3d"] = statistics.fmean(smoothed) if len(smoothed) >= MIN_SMOOTHING_DAYS else None
        return out

    def _anomaly(self, days: Mapping[date, Day], variable: str, on: date) -> float | None:
        """The day's value minus the median of the days before it, in units of the training IQR."""
        scale, value = self.behavior_scales.get(variable), _value(days, on, variable)
        if scale is None or value is None:
            return None
        before = _present(days, on - timedelta(1), self.spec.behavior_days, variable)
        if len(before) < self.spec.min_behavior_days:
            return None
        return (value - statistics.median(before)) / scale


FEATURE_SETS: dict[str, Callable[[Mapping[str, Any]], FeatureBuilder]] = {
    StateBehaviorFeatures.feature_set: StateBehaviorFeatures.from_params,
}


def feature_builder(feature_set: str, params: Mapping[str, Any]) -> FeatureBuilder:
    try:
        factory = FEATURE_SETS[feature_set]
    except KeyError:
        raise ValueError(f"unknown feature set {feature_set!r}; known: {sorted(FEATURE_SETS)}") from None
    return factory(params)
