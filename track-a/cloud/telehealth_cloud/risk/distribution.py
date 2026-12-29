"""The distribution of tomorrow's resting heart rate from a `risk-model.v2` file, and what moved it.

The model predicts which of 20 classes `k = floor(RHR_{t+1} - b_t)`, cut off at -10 and 9, tomorrow falls in (`b_t` is
the personal baseline, `class = k + 10`). With `rhr_offset = ceil(b_t)` class `i` is the absolute RHR
`rhr_offset + i - 10` bpm; the two end classes are counted at their end point. The contract of the file and of this
module's output is docs/track-a/risk-distribution.md.

The explanation is the exact interventional Shapley value of seven groups of features for the whole probability vector.
The value of a coalition of groups is the mean prediction over a background of feature rows, each with the features of
the coalition's groups replaced by the values of this forecast. There are two backgrounds: the model file's reference
rows (everybody) and the participant's own feature rows of the last 28 days (the usual of this person). All
`2^groups x rows` inputs are built as one matrix and evaluated once. The contributions of the groups add up to the
forecast minus the mean prediction on the background, for every class, and the module checks that.
"""

from __future__ import annotations

import math
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import date, timedelta
from typing import Any

import numpy as np

from telehealth_cloud.risk.features import Day, FeatureBuilder, feature_builder
from telehealth_cloud.risk.lgbm import MODEL_TYPE, N_CLASS, LgbmMulticlass

ARTIFACT_SCHEMA = "risk-model.v2"
_KEYS = {
    "schema", "model_id", "model_version", "description", "feature_set", "feature_params", "distribution", "groups",
    "reference", "model",
}  # fmt: skip
DISTRIBUTION = {"classes": N_CLASS, "low": -10, "high": 9}
LOW = DISTRIBUTION["low"]
MAX_LABEL = 128  # the text fields of a row, as the heartbeat limits its own
MAX_REFERENCE_ROWS = 50
MAX_GROUPS = 10  # 2^groups coalitions are evaluated
PERSONAL_WINDOW_DAYS = 28  # the personal background is the feature rows of this many days before the origin ...
MIN_PERSONAL_DAYS = 1  # ... as many as there are, and there is none only when there is not a single row
EFFICIENCY_TOLERANCE = 1e-9
POPULATION, PERSONAL = "population", "personal"


@dataclass(frozen=True)
class DistributionForecast:
    """Plain Python values only, so that every field can be stored as JSON."""

    origin: date
    features: dict[str, float | None]  # every feature of the feature set, None for a missing one
    probabilities: list[float]  # 20, the sum is 1
    baseline_bpm: float  # b_t
    rhr_offset: int  # ceil(b_t): class i is rhr_offset + i - 10 bpm
    expected_rhr: float
    p10_rhr: int  # the first bpm with a cumulative probability of at least 0.1 ...
    p90_rhr: int  # ... and at least 0.9
    references: dict[str, list[float] | None]  # {"population": [20], "personal": [20] | None}: the mean prediction on the background
    contributions: dict[str, dict[str, list[float]] | None]  # per reference, per group, per class, in probability
    expected_reference: dict[str, float | None]  # the expected RHR of each reference
    expected_shift: dict[str, dict[str, float] | None]  # per reference and group, the bpm it moved expected_rhr by
    personal_days: int  # the feature rows the personal background found (it is used from MIN_PERSONAL_DAYS)
    history_days: int | None = None  # the days of history the forecast rests on ...
    trained_history_days: int | None = None  # ... and the days its model was trained to need


def _label(artifact: Mapping[str, Any], key: str) -> str:
    value = artifact.get(key)
    if not isinstance(value, str) or not 0 < len(value) <= MAX_LABEL:
        raise ValueError(f"{key} must be text of 1 to {MAX_LABEL} characters")
    return value


def _is_number(value: Any) -> bool:
    if not isinstance(value, (int, float)) or isinstance(value, bool):
        return False
    try:
        return math.isfinite(value)
    except OverflowError:
        return False


def bpm_of_classes(rhr_offset: int) -> np.ndarray:
    """The absolute RHR of each of the 20 classes."""
    return rhr_offset + np.arange(N_CLASS, dtype=np.float64) + LOW


def _shapley_weights(groups: int) -> np.ndarray:
    """weights[k] = k! (groups - k - 1)! / groups!: the share of a coalition of k other groups."""
    return np.array([math.factorial(k) * math.factorial(groups - k - 1) / math.factorial(groups) for k in range(groups)])


class DistributionForecaster:
    def __init__(
        self,
        *,
        model_id: str,
        model_version: str,
        builder: FeatureBuilder,
        model: LgbmMulticlass,
        groups: Mapping[str, tuple[str, ...]],
        reference_rows: np.ndarray,
    ) -> None:
        unknown = set(model.features) - set(builder.names)
        if unknown:
            raise ValueError(f"the model reads {len(unknown)} features that feature set {builder.feature_set!r} does not make")
        if not 0 < len(groups) <= MAX_GROUPS:
            raise ValueError(f"there must be 1 to {MAX_GROUPS} groups")
        grouped = [name for names in groups.values() for name in names]
        if len(grouped) != len(set(grouped)) or set(grouped) != set(model.features):
            raise ValueError("the groups must be disjoint and cover exactly the features of the model")
        if reference_rows.ndim != 2 or not 0 < reference_rows.shape[0] <= MAX_REFERENCE_ROWS or reference_rows.shape[1] != len(model.features):
            raise ValueError(f"the reference must be 1 to {MAX_REFERENCE_ROWS} rows with one value per model feature")
        self.model_id, self.model_version = model_id, model_version
        self.builder, self.model, self.groups = builder, model, {name: tuple(names) for name, names in groups.items()}
        self.reference_rows = reference_rows
        self._group_of_feature = np.array([next(g for g, names in enumerate(self.groups.values()) if feature in names) for feature in model.features])
        count = len(self.groups)
        coalitions = np.arange(1 << count)
        member = ((coalitions[:, None] >> np.arange(count)[None, :]) & 1).astype(bool)  # (coalitions, groups)
        self._coalition_features = member[:, self._group_of_feature]  # (coalitions, features): the feature is taken from x
        self._coalition_size = member.sum(axis=1)
        self._weights = _shapley_weights(count)

    @property
    def feature_set(self) -> str:
        return self.builder.feature_set

    @property
    def lookback_days(self) -> int:
        """How many days before the origin the caller has to load: the personal background builds rows from the
        28 days before the origin, each of which reads `builder.lookback_days` further back."""
        return self.builder.lookback_days + PERSONAL_WINDOW_DAYS

    @classmethod
    def from_artifact(cls, artifact: Mapping[str, Any], *, min_history_days: int | None = None) -> DistributionForecaster:
        """The forecaster of a `risk-model.v2` file. The file is restricted, so no error quotes its content.

        `min_history_days` lets a proof of concept forecast on fewer days than the model was trained to need."""
        if not isinstance(artifact, Mapping) or artifact.get("schema") != ARTIFACT_SCHEMA:
            raise ValueError(f"not a {ARTIFACT_SCHEMA} model file")
        if set(artifact) - _KEYS:
            raise ValueError("the model file has keys that the format does not")
        missing = {"model_id", "model_version", "feature_set", "distribution", "groups", "reference", "model"} - set(artifact)
        if missing:
            raise ValueError("the model file lacks keys that the format needs")
        description = artifact.get("description", "")
        if not isinstance(description, str) or len(description) > 2000:
            raise ValueError("description must be text of at most 2000 characters")
        if artifact["distribution"] != DISTRIBUTION or not all(isinstance(v, int) and not isinstance(v, bool) for v in artifact["distribution"].values()):
            raise ValueError(f"distribution must be {DISTRIBUTION}")
        spec = artifact["model"]
        if not isinstance(spec, Mapping) or set(spec) != {"type", "payload"} or spec["type"] != MODEL_TYPE:
            raise ValueError(f"model must be {{type: {MODEL_TYPE!r}, payload}}")
        params = artifact.get("feature_params", {})
        if not isinstance(params, Mapping):
            raise ValueError("feature_params must be an object")
        builder = feature_builder(_label(artifact, "feature_set"), params)
        if min_history_days is not None:
            builder = builder.with_min_history(min_history_days)
        model = LgbmMulticlass.from_payload(spec["payload"])
        groups = cls._groups(artifact["groups"])
        reference_rows = cls._reference_rows(artifact["reference"], model.features)
        return cls(
            model_id=_label(artifact, "model_id"),
            model_version=_label(artifact, "model_version"),
            builder=builder,
            model=model,
            groups=groups,
            reference_rows=reference_rows,
        )

    @staticmethod
    def _groups(raw: Any) -> dict[str, tuple[str, ...]]:
        if not isinstance(raw, Mapping) or not raw:
            raise ValueError("groups must map a group to its features")
        groups: dict[str, tuple[str, ...]] = {}
        for key, names in raw.items():
            if not isinstance(key, str) or not 0 < len(key) <= MAX_LABEL:
                raise ValueError(f"group names must be text of 1 to {MAX_LABEL} characters")
            if not isinstance(names, list) or not names or not all(isinstance(n, str) for n in names):
                raise ValueError("a group must be a non-empty list of feature names")
            groups[key] = tuple(names)
        return groups

    @staticmethod
    def _reference_rows(raw: Any, features: tuple[str, ...]) -> np.ndarray:
        rows = raw.get("rows") if isinstance(raw, Mapping) and set(raw) == {"rows"} else None
        if not isinstance(rows, list) or not 0 < len(rows) <= MAX_REFERENCE_ROWS:
            raise ValueError(f"reference must be {{rows}} with 1 to {MAX_REFERENCE_ROWS} rows")
        index = {name: i for i, name in enumerate(features)}
        matrix = np.full((len(rows), len(features)), np.nan)
        for r, row in enumerate(rows):
            if not isinstance(row, Mapping) or not set(row) <= set(index):
                raise ValueError("a reference row must map model features to values")
            for name, value in row.items():
                if value is None:
                    continue
                if not _is_number(value):
                    raise ValueError("a reference value must be a finite number or null")
                matrix[r, index[name]] = value
        return matrix

    def _vector(self, features: Mapping[str, float | None]) -> np.ndarray:
        return np.array([np.nan if features.get(name) is None else features[name] for name in self.model.features], dtype=np.float64)

    def forecast(
        self, days: Mapping[date, Day], origin: date, personal_origins: Iterable[date] | None = None
    ) -> DistributionForecast | None:
        """The forecast made on `origin` about the day after, or None when the days do not allow one.

        The personal background is built from `days` at `personal_origins`, by default the 28 days before `origin`
        (`origin` itself not included); the origins that make no feature row are skipped."""
        features = self.builder.build(days, origin)
        baseline = self.builder.baseline(days, origin) if features is not None else None
        if features is None or baseline is None:
            return None
        x = self._vector(features)
        probabilities = self.model.predict_proba(x[None, :])[0]
        offset = math.ceil(baseline)
        bpm = bpm_of_classes(offset)

        if personal_origins is None:
            personal_origins = (origin - timedelta(k) for k in range(1, PERSONAL_WINDOW_DAYS + 1))
        rows = [row for on in personal_origins if (row := self.builder.build(days, on)) is not None]
        personal = np.array([self._vector(row) for row in rows]).reshape(len(rows), len(self.model.features))

        backgrounds = {POPULATION: self.reference_rows, PERSONAL: personal if len(rows) >= MIN_PERSONAL_DAYS else None}
        references: dict[str, list[float] | None] = {}
        contributions: dict[str, dict[str, list[float]] | None] = {}
        expected_reference: dict[str, float | None] = {}
        expected_shift: dict[str, dict[str, float] | None] = {}
        for name, background in backgrounds.items():
            if background is None:
                references[name], contributions[name], expected_reference[name], expected_shift[name] = None, None, None, None
                continue
            reference, phi = self._shapley(x, probabilities, background)  # (20,), (groups, 20)
            references[name] = reference.tolist()
            contributions[name] = {group: phi[g].tolist() for g, group in enumerate(self.groups)}
            expected_reference[name] = float(reference @ bpm)
            expected_shift[name] = {group: float(phi[g] @ bpm) for g, group in enumerate(self.groups)}

        cumulative = np.cumsum(probabilities)
        result = DistributionForecast(
            origin=origin,
            features={name: None if value is None else float(value) for name, value in features.items()},
            probabilities=probabilities.tolist(),
            baseline_bpm=float(baseline),
            rhr_offset=offset,
            expected_rhr=float(probabilities @ bpm),
            p10_rhr=int(bpm[min(int(np.searchsorted(cumulative, 0.1, side="left")), N_CLASS - 1)]),
            p90_rhr=int(bpm[min(int(np.searchsorted(cumulative, 0.9, side="left")), N_CLASS - 1)]),
            references=references,
            contributions=contributions,
            expected_reference=expected_reference,
            expected_shift=expected_shift,
            personal_days=len(rows),
            history_days=self.builder.history_days(days, origin),
            trained_history_days=self.builder.trained_history_days,
        )
        _check_finite(result)
        return result

    def _shapley(self, x: np.ndarray, probabilities: np.ndarray, background: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
        """The mean prediction on `background` and the Shapley value of every group, shape (20,) and (groups, 20)."""
        coalitions, rows = self._coalition_features.shape[0], background.shape[0]
        inputs = np.where(self._coalition_features[:, None, :], x[None, None, :], background[None, :, :])
        value = self.model.predict_proba(inputs.reshape(coalitions * rows, -1)).reshape(coalitions, rows, N_CLASS).mean(axis=1)
        groups = len(self.groups)
        phi = np.empty((groups, N_CLASS))
        for g in range(groups):
            without = np.flatnonzero(((np.arange(coalitions) >> g) & 1) == 0)
            gain = value[without | (1 << g)] - value[without]
            phi[g] = self._weights[self._coalition_size[without]] @ gain
        reference = value[0]
        if not np.allclose(phi.sum(axis=0), probabilities - reference, rtol=0.0, atol=EFFICIENCY_TOLERANCE):
            raise ValueError("the contributions do not add up to the forecast minus its reference")
        return reference, phi


def _check_finite(result: DistributionForecast) -> None:
    values: list[float] = [*result.probabilities, result.baseline_bpm, result.expected_rhr]
    for reference in result.references.values():
        values += reference or []
    for by_group in result.contributions.values():
        for contribution in (by_group or {}).values():
            values += contribution
    values += [v for v in result.expected_reference.values() if v is not None]
    for shift in result.expected_shift.values():
        values += (shift or {}).values()
    if not all(math.isfinite(v) for v in values):
        raise ValueError("the forecast has a value that is not finite")
