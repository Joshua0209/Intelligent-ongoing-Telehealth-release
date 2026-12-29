"""The distribution forecast: the cloud evaluator against LightGBM, the file's validation, the class coordinates and the
explanation. The model file is fitted on synthetic data by tests/fixtures/make_risk_distribution_model.py."""

from __future__ import annotations

import copy
import dataclasses
import functools
import itertools
import json
import math
import random
import time
from datetime import date, timedelta
from pathlib import Path

import numpy as np

from telehealth_cloud.risk.distribution import (
    ARTIFACT_SCHEMA,
    DistributionForecaster,
    bpm_of_classes,
)
from telehealth_cloud.risk.features import Day, StateBehaviorFeatures
from telehealth_cloud.risk.lgbm import LgbmMulticlass

FIXTURES = Path(__file__).parent / "fixtures"
ORIGIN = date(2027, 2, 1)
NAMES = StateBehaviorFeatures.names
SECRET = "secret-marker-7731"


@functools.cache
def _artifact_text() -> str:
    return (FIXTURES / "risk_distribution_model.json").read_text()


def artifact() -> dict:
    return json.loads(_artifact_text())


@functools.cache
def parity() -> dict:
    return json.loads((FIXTURES / "risk_distribution_parity.json").read_text())


@functools.cache
def forecaster() -> DistributionForecaster:
    return DistributionForecaster.from_artifact(artifact())


def rejected(build, *, not_in_message: str = SECRET) -> str:
    """The message of the ValueError `build` raises; it never has content of the file in it."""
    try:
        build()
    except ValueError as error:
        assert not_in_message not in str(error)
        return str(error)
    raise AssertionError("expected a ValueError")


def participant_days(count: int = 130, *, rhr=None, last: date = ORIGIN) -> dict[date, Day]:
    """`count` days ending on `last`, with a little noise; `rhr(k)` is the RHR k days before `last`."""
    rng = random.Random(5)
    rhr = rhr or (lambda k: 60.0 + rng.choice([-1.0, 0.0, 0.0, 1.0]))
    return {
        last - timedelta(k): Day(rhr=rhr(k), steps=6000 + rng.gauss(0, 900), sleep_hours=7 + rng.gauss(0, 0.6), stress=30 + rng.gauss(0, 5))
        for k in range(count)
    }


def reference_bpm_distribution(probabilities: list[float], offset: int) -> tuple[float, int, int]:
    """The expected RHR, P10 and P90 as the contract says, in plain Python."""
    bpm = [offset + i - 10 for i in range(20)]
    expected = sum(p * b for p, b in zip(probabilities, bpm))
    running, p10, p90 = 0.0, None, None
    for p, b in zip(probabilities, bpm):
        running += p
        p10 = b if p10 is None and running >= 0.1 else p10
        p90 = b if p90 is None and running >= 0.9 else p90
    return expected, p10, p90


# -- a model written by hand: the rules of the trees, one at a time ---------------------------------------------------


def a_tree(klass: int, splits: list[tuple], leaves: list[float]) -> dict:
    """`splits` are (feature, threshold, default_left, left_child, right_child)."""
    return {
        "class": klass,
        "split_feature": [s[0] for s in splits], "threshold": [s[1] for s in splits], "default_left": [s[2] for s in splits],
        "left_child": [s[3] for s in splits], "right_child": [s[4] for s in splits], "leaf_value": leaves,
    }  # fmt: skip


def a_payload(trees: list[dict], features: list[str]) -> dict:
    return {"n_class": 20, "features": features, "trees": trees}


def walk(tree: dict, row: list[float]) -> float:
    """One tree by the rules of the format, one row, scalar code."""
    if not tree["split_feature"]:
        return tree["leaf_value"][0]
    node = 0
    while True:
        value = row[tree["split_feature"][node]]
        left = tree["default_left"][node] == 1 if math.isnan(value) else value <= tree["threshold"][node]
        child = tree["left_child"][node] if left else tree["right_child"][node]
        if child < 0:
            return tree["leaf_value"][-1 - child]
        node = child


def softmax_of_trees(trees: list[dict], row: list[float]) -> list[float]:
    raw = [0.0] * 20
    for tree in trees:
        raw[tree["class"]] += walk(tree, row)
    top = max(raw)
    exp = [math.exp(r - top) for r in raw]
    return [e / sum(exp) for e in exp]


def test_a_row_goes_left_on_equal_and_a_missing_value_goes_where_the_node_says():
    trees = [
        a_tree(0, [(0, 1.0, 1, -1, -2)], [2.0, -1.0]),  # a <= 1 goes left; a missing a goes left
        a_tree(0, [(1, 0.5, 0, -1, -2)], [0.5, 0.25]),  # a missing b goes right
        a_tree(1, [], [0.7]),  # one leaf, no node
        a_tree(5, [(0, 0.0, 0, 1, -1), (1, 1.0, 1, -2, -3)], [10.0, 20.0, 30.0]),  # leaves on two depths
    ]
    model = LgbmMulticlass.from_payload(a_payload(trees, ["a", "b"]))
    nan = math.nan
    rows = [[1.0, 0.5], [1.0000001, 0.5000001], [nan, nan], [-3.0, nan], [-3.0, 1.0], [-3.0, 1.5], [0.0, nan], [2.0, 9.0]]
    got = model.predict_proba(np.array(rows))
    for row, probabilities in zip(rows, got):
        assert np.allclose(probabilities, softmax_of_trees(trees, row), rtol=0, atol=1e-15), row
        assert math.isclose(probabilities.sum(), 1.0, abs_tol=1e-12)
    raw = model.raw_scores(np.array([[1.0, 0.5], [nan, nan]]))
    assert raw[0, 0] == 2.0 + 0.5 and raw[1, 0] == 2.0 + 0.25  # equal goes left; a missing a goes left and a missing b right
    assert raw[0, 1] == raw[1, 1] == 0.7
    assert model.used_features == {"a", "b"}


def test_random_trees_evaluate_like_the_scalar_walk():
    rng = random.Random(11)
    thresholds = [-1.0, 0.0, 0.5, 1.0]

    def random_tree(klass: int) -> dict:
        splits: list[tuple | None] = []
        leaves: list[float] = []

        def build(depth: int) -> int:
            if depth == 0 or rng.random() < 0.2:
                leaves.append(rng.uniform(-1, 1))
                return -len(leaves)
            index = len(splits)
            splits.append(None)
            left, right = build(depth - 1), build(depth - 1)
            splits[index] = (rng.randrange(4), rng.choice(thresholds), rng.randrange(2), left, right)
            return index

        build(5)
        return a_tree(klass, [s for s in splits if s], leaves)

    trees = [random_tree(rng.randrange(20)) for _ in range(300)]
    model = LgbmMulticlass.from_payload(a_payload(trees, ["a", "b", "c", "d"]))
    values = [-2.0, -1.0, 0.0, 0.5, 1.0, 2.0, math.nan]
    rows = [[rng.choice(values) for _ in range(4)] for _ in range(400)]
    got = model.predict_proba(np.array(rows))
    for row, probabilities in zip(rows, got):
        assert np.allclose(probabilities, softmax_of_trees(trees, row), rtol=0, atol=1e-12)


def test_no_rows_is_no_probabilities():
    model = LgbmMulticlass.from_payload(a_payload([a_tree(0, [], [1.0])], ["a"]))
    assert model.predict_proba(np.empty((0, 1))).shape == (0, 20)


# -- the model against LightGBM ---------------------------------------------------------------------------------------


def test_the_probabilities_are_the_boosters_to_1e_minus_9_with_missing_values_too():
    model = forecaster().model
    data = parity()
    assert tuple(data["features"]) == model.features
    matrix = np.array([[np.nan if v is None else v for v in row] for row in data["rows"]])
    assert np.isnan(matrix).any(axis=1).sum() >= 30  # most rows have a missing value
    assert np.isnan(matrix).all(axis=1).any()
    got = model.predict_proba(matrix)
    expected = np.array(data["probabilities"])
    assert got.shape == expected.shape == (len(data["rows"]), 20)
    assert np.abs(got - expected).max() <= 1e-9
    assert np.allclose(got.sum(axis=1), 1.0, rtol=0, atol=1e-12)


def test_a_batch_in_chunks_is_the_same_as_row_by_row():
    model = forecaster().model
    matrix = np.array([[np.nan if v is None else v for v in row] for row in parity()["rows"]])
    one_by_one = np.vstack([model.predict_proba(row[None, :]) for row in matrix])
    assert np.array_equal(model.predict_proba(matrix), one_by_one)


def test_a_matrix_with_the_wrong_number_of_columns_is_refused():
    assert "columns" in rejected(lambda: forecaster().model.predict_proba(np.zeros((3, 5))))


def test_the_speed_of_a_forecast_and_of_a_big_batch():
    started = time.perf_counter()
    assert forecaster().forecast(participant_days(), ORIGIN) is not None
    assert time.perf_counter() - started < 5.0

    payload = copy.deepcopy(artifact()["model"]["payload"])
    payload["trees"] *= 9  # 2160 trees
    model = LgbmMulticlass.from_payload(payload)
    matrix = np.tile(np.array([[np.nan if v is None else v for v in row] for row in parity()["rows"]]), (120, 1))[:7000]
    started = time.perf_counter()
    assert model.predict_proba(matrix).shape == (7000, 20)
    assert time.perf_counter() - started < 15.0  # about a second on a laptop


# -- what a model file may not say --------------------------------------------------------------------------------------


def with_payload(mutate) -> dict:
    changed = artifact()
    mutate(changed["model"]["payload"])
    return changed


def test_a_payload_with_a_broken_tree_is_refused_without_quoting_it():
    first = lambda payload: payload["trees"][0]  # noqa: E731
    first_split = lambda payload: next(t for t in payload["trees"] if t["split_feature"])  # noqa: E731

    def set_key(selector, key, value):
        def mutate(payload):
            selector(payload)[key] = value

        return mutate

    def renamed(payload):
        payload["features"][0] = SECRET
        payload["features"][1] = SECRET

    mutations = {
        "wrong class count": lambda p: p.update(n_class=19),
        "class of a tree out of range": set_key(first, "class", 20),
        "feature index out of range": lambda p: first_split(p)["split_feature"].__setitem__(0, len(p["features"])),
        "negative feature index": lambda p: first_split(p)["split_feature"].__setitem__(0, -1),
        "threshold not finite": lambda p: first_split(p)["threshold"].__setitem__(0, float("nan")),
        "leaf not finite": lambda p: first_split(p)["leaf_value"].__setitem__(0, float("inf")),
        "default_left not 0 or 1": lambda p: first_split(p)["default_left"].__setitem__(0, 2),
        "a leaf too few": lambda p: first_split(p)["leaf_value"].pop(),
        "a node array too short": lambda p: first_split(p)["threshold"].pop(),
        "a child outside the tree": lambda p: first_split(p)["left_child"].__setitem__(0, 999),
        "a child used twice": lambda p: first_split(p)["right_child"].__setitem__(0, first_split(p)["left_child"][0]),
        "an unknown key in a tree": set_key(first, "gain", [1.0]),
        "no trees": lambda p: p.update(trees=[]),
        "duplicate feature names": renamed,
        "an extra key": lambda p: p.update(extra=1),
    }
    for what, mutate in mutations.items():
        broken = with_payload(mutate)
        try:
            DistributionForecaster.from_artifact(broken)
        except ValueError as error:
            assert SECRET not in str(error), what
        else:
            raise AssertionError(f"accepted: {what}")


def test_children_that_loop_or_leave_a_node_out_are_refused():
    cycle = a_tree(0, [(0, 0.0, 0, -1, 2), (0, 1.0, 0, -2, 1), (0, 2.0, 0, -3, 1)], [1.0, 2.0, 3.0, 4.0])
    detached = a_tree(0, [(0, 0.0, 0, -1, -2), (0, 1.0, 0, 2, -3), (0, 2.0, 0, 1, -4)], [1.0, 2.0, 3.0, 4.0])
    for tree in (cycle, detached):
        rejected(lambda tree=tree: LgbmMulticlass.from_payload(a_payload([tree], ["a"])))


def test_a_file_that_is_not_the_format_is_refused():
    def changed(mutate):
        value = artifact()
        mutate(value)
        return value

    cases = {
        "another schema": changed(lambda a: a.update(schema="other-model")),
        "an unknown key": changed(lambda a: a.update(extra={})),
        "no groups": changed(lambda a: a.pop("groups")),
        "another model type": changed(lambda a: a["model"].update(type="logit")),
        "another class count": changed(lambda a: a["distribution"].update(classes=19)),
        "another range": changed(lambda a: a["distribution"].update(low=-9)),
        "an empty model id": changed(lambda a: a.update(model_id="")),
        "a long version": changed(lambda a: a.update(model_version="v" * 129)),
        "an unknown feature set": changed(lambda a: a.update(feature_set="nope")),
        "a feature the set does not make": changed(lambda a: a["model"]["payload"]["features"].__setitem__(0, "dev99")),
        "no reference rows": changed(lambda a: a["reference"].update(rows=[])),
        "too many reference rows": changed(lambda a: a["reference"].update(rows=a["reference"]["rows"] * 2)),
        "a reference row of a feature the model lacks": changed(lambda a: a["reference"]["rows"][0].update(dev99=1.0)),
        "a reference value that is text": changed(lambda a: a["reference"]["rows"][0].update(dev0=SECRET)),
        "a reference value that is infinite": changed(lambda a: a["reference"]["rows"][0].update(dev0=float("inf"))),
        "a group of nothing": changed(lambda a: a["groups"].update(today=[])),
        "a feature in two groups": changed(lambda a: a["groups"]["today"].append("scale")),
        "a feature in no group": changed(lambda a: a["groups"]["weekday"].remove("wd1")),
        "a group of a feature the model lacks": changed(lambda a: a["groups"]["today"].append(SECRET)),
        "behavior scales that are not positive": changed(lambda a: a["feature_params"]["behavior_scales"].update(steps=-1.0)),
    }
    for what, broken in cases.items():
        try:
            DistributionForecaster.from_artifact(broken)
        except ValueError as error:
            assert SECRET not in str(error), what
        else:
            raise AssertionError(f"accepted: {what}")
    assert DistributionForecaster.from_artifact(artifact()).model_id == "lgbm-d1-synthetic"
    assert ARTIFACT_SCHEMA == artifact()["schema"]


def test_a_file_that_is_not_an_object_is_refused():
    for value in (None, [], "risk-model.v2"):
        rejected(lambda value=value: DistributionForecaster.from_artifact(value))


# -- the distribution -------------------------------------------------------------------------------------------------


def test_the_forecast_is_a_distribution_over_absolute_bpm_with_the_contracts_summaries():
    made = forecaster().forecast(participant_days(), ORIGIN)
    assert made is not None and made.origin == ORIGIN
    assert len(made.probabilities) == 20 and math.isclose(sum(made.probabilities), 1.0, abs_tol=1e-12)
    assert all(0.0 <= p <= 1.0 for p in made.probabilities)
    assert made.rhr_offset == math.ceil(made.baseline_bpm)
    expected, p10, p90 = reference_bpm_distribution(made.probabilities, made.rhr_offset)
    assert math.isclose(made.expected_rhr, expected, abs_tol=1e-9)
    assert (made.p10_rhr, made.p90_rhr) == (p10, p90)
    assert made.rhr_offset - 10 <= made.p10_rhr <= made.p90_rhr <= made.rhr_offset + 9
    assert made.rhr_offset - 10 <= made.expected_rhr <= made.rhr_offset + 9
    assert made.history_days == 28 and made.trained_history_days == 20
    assert set(made.features) == set(NAMES)


def test_a_baseline_of_a_whole_or_half_bpm_gives_the_offset_of_the_contract():
    def baseline_of(rhr):
        made = forecaster().forecast(participant_days(rhr=rhr), ORIGIN)
        assert made is not None
        return made

    whole = baseline_of(lambda k: 60.0)
    assert (whole.baseline_bpm, whole.rhr_offset) == (60.0, 60)
    assert bpm_of_classes(whole.rhr_offset)[[0, 10, 19]].tolist() == [50.0, 60.0, 69.0]
    half = baseline_of(lambda k: 60.0 + k % 2)  # 14 days of 60 and 14 of 61 in the window
    assert (half.baseline_bpm, half.rhr_offset) == (60.5, 61)
    assert bpm_of_classes(half.rhr_offset)[[0, 9, 10, 19]].tolist() == [51.0, 60.0, 61.0, 70.0]
    odd = baseline_of(lambda k: 59.0 if k % 28 < 8 else 60.0 if k % 28 < 16 else 62.0)
    assert odd.rhr_offset == math.ceil(odd.baseline_bpm)


def censored_artifact(klass: int) -> dict:
    """A model that puts (almost) everything on one class, whatever the features."""
    changed = artifact()
    changed["model"]["payload"]["trees"] = [a_tree(klass, [], [40.0])]
    return changed


def test_the_ends_are_counted_at_their_end_points():
    low = DistributionForecaster.from_artifact(censored_artifact(0)).forecast(participant_days(rhr=lambda k: 60.0), ORIGIN)
    high = DistributionForecaster.from_artifact(censored_artifact(19)).forecast(participant_days(rhr=lambda k: 60.0), ORIGIN)
    assert (low.p10_rhr, low.p90_rhr) == (50, 50) and math.isclose(low.expected_rhr, 50.0, abs_tol=1e-9)
    assert (high.p10_rhr, high.p90_rhr) == (69, 69) and math.isclose(high.expected_rhr, 69.0, abs_tol=1e-9)


def test_the_quantiles_are_the_first_bpm_that_reaches_the_level():
    changed = artifact()
    # Class 12 and 13 with a half each: the cumulative probability is 0.5 at class 12 and 1 at class 13.
    changed["model"]["payload"]["trees"] = [a_tree(c, [], [0.0 if c in (12, 13) else -60.0]) for c in range(20)]
    made = DistributionForecaster.from_artifact(changed).forecast(participant_days(rhr=lambda k: 60.0), ORIGIN)
    assert (made.p10_rhr, made.p90_rhr) == (62, 63) and math.isclose(made.expected_rhr, 62.5, abs_tol=1e-9)
    assert made.probabilities[12] == made.probabilities[13]


def test_there_is_no_forecast_without_a_baseline_or_today():
    assert forecaster().forecast(participant_days(19), ORIGIN) is None
    no_today = participant_days()
    no_today[ORIGIN] = Day(rhr=None, steps=5000.0)
    assert forecaster().forecast(no_today, ORIGIN) is None
    assert forecaster().forecast({}, ORIGIN) is None


def test_a_model_file_with_short_windows_forecasts_from_five_days_and_can_be_relaxed_below_that():
    short = {"baseline_days": 7, "min_baseline_days": 5, "behavior_days": 14, "min_behavior_days": 3}
    thin = {**artifact(), "feature_params": {"spec": short, "behavior_scales": {"steps": 1000.0, "sleep_hours": 1.0, "stress": 10.0}}}
    short_forecaster = DistributionForecaster.from_artifact(thin)
    days = {ORIGIN - timedelta(k): Day(rhr=60.0 + k, steps=5000.0) for k in range(5)}

    made = short_forecaster.forecast(days, ORIGIN)

    assert made is not None
    assert (made.history_days, made.trained_history_days) == (5, 5)
    assert made.baseline_bpm == 62.0 and made.features["dev0"] == -2.0 and made.features["dev5"] is None
    three = {on: day for on, day in days.items() if on > ORIGIN - timedelta(3)}
    assert short_forecaster.forecast(three, ORIGIN) is None  # three days are not enough for this model ...
    assert forecaster().forecast(days, ORIGIN) is None  # ... nor were five for the 28/20 model of the same file format
    relaxed = DistributionForecaster.from_artifact(thin, min_history_days=3).forecast(three, ORIGIN)
    assert relaxed is not None and (relaxed.history_days, relaxed.trained_history_days) == (3, 5)  # marked as short
    rejected(lambda: DistributionForecaster.from_artifact(thin, min_history_days=5))  # nothing is shorter than what it needs


def test_the_forecast_is_plain_json():
    made = forecaster().forecast(participant_days(), ORIGIN)
    fields = dataclasses.asdict(made)
    fields["origin"] = made.origin.isoformat()
    text = json.dumps(fields, allow_nan=False)
    assert set(json.loads(text)["references"]) == {"population", "personal"}
    assert {type(v) for v in made.probabilities} == {float}
    assert type(made.rhr_offset) is int and type(made.p10_rhr) is int and type(made.p90_rhr) is int


# -- the explanation --------------------------------------------------------------------------------------------------


def brute_force_shapley(fc: DistributionForecaster, features: dict, background: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
    """The Shapley values from their definition: the mean over the orderings of the groups of what each one adds."""
    x = np.array([np.nan if features[n] is None else features[n] for n in fc.model.features])
    names = list(fc.groups)
    index = {name: i for i, name in enumerate(fc.model.features)}
    cache: dict[frozenset, np.ndarray] = {}

    def value(coalition: frozenset) -> np.ndarray:
        if coalition not in cache:
            rows = background.copy()
            for group in coalition:
                for feature in fc.groups[group]:
                    rows[:, index[feature]] = x[index[feature]]
            cache[coalition] = fc.model.predict_proba(rows).mean(axis=0)
        return cache[coalition]

    phi = {name: np.zeros(20) for name in names}
    orderings = list(itertools.permutations(names))
    for ordering in orderings:
        so_far: frozenset = frozenset()
        for name in ordering:
            phi[name] += value(so_far | {name}) - value(so_far)
            so_far |= {name}
    return value(frozenset()), np.array([phi[name] / len(orderings) for name in names])


def test_the_contributions_are_the_shapley_values_of_the_groups():
    fc = forecaster()
    made = fc.forecast(participant_days(), ORIGIN)
    assert made.personal_days == 28
    personal = np.array([fc._vector(fc.builder.build(participant_days(), ORIGIN - timedelta(k))) for k in range(1, 29)])
    for name, background in (("population", fc.reference_rows), ("personal", personal)):
        reference, phi = brute_force_shapley(fc, made.features, background)
        assert np.allclose(made.references[name], reference, rtol=0, atol=1e-12)
        assert list(made.contributions[name]) == list(fc.groups)
        for g, group in enumerate(fc.groups):
            assert np.allclose(made.contributions[name][group], phi[g], rtol=0, atol=1e-12), (name, group)


def test_the_contributions_add_up_to_the_forecast_minus_the_reference_and_in_bpm_too():
    made = forecaster().forecast(participant_days(), ORIGIN)
    bpm = bpm_of_classes(made.rhr_offset)
    for name in ("population", "personal"):
        reference = np.array(made.references[name])
        assert math.isclose(reference.sum(), 1.0, abs_tol=1e-12)
        total = sum(np.array(c) for c in made.contributions[name].values())
        assert np.abs(total - (np.array(made.probabilities) - reference)).max() <= 1e-9
        assert math.isclose(made.expected_reference[name], float(reference @ bpm), abs_tol=1e-9)
        assert set(made.expected_shift[name]) == set(made.contributions[name])
        for group, contribution in made.contributions[name].items():
            assert math.isclose(made.expected_shift[name][group], float(np.array(contribution) @ bpm), abs_tol=1e-9)
        assert math.isclose(sum(made.expected_shift[name].values()), made.expected_rhr - made.expected_reference[name], abs_tol=1e-9)


def test_the_population_reference_is_the_mean_prediction_on_the_files_rows():
    fc = forecaster()
    made = fc.forecast(participant_days(), ORIGIN)
    assert np.allclose(made.references["population"], fc.model.predict_proba(fc.reference_rows).mean(axis=0), rtol=0, atol=1e-12)
    assert fc.reference_rows.shape == (50, 21) and np.isnan(fc.reference_rows).any()


def test_the_personal_reference_is_the_participants_28_days_before_the_origin():
    fc = forecaster()
    days = participant_days()
    rows = [fc.builder.build(days, ORIGIN - timedelta(k)) for k in range(1, 29)]
    assert all(row is not None for row in rows)
    made = fc.forecast(days, ORIGIN)
    expected = fc.model.predict_proba(np.array([fc._vector(row) for row in rows])).mean(axis=0)
    assert np.allclose(made.references["personal"], expected, rtol=0, atol=1e-12)
    # The origin day is not part of it: moving its values changes the forecast and not the personal background.
    moved = dict(days)
    moved[ORIGIN] = Day(rhr=days[ORIGIN].rhr + 1.0, steps=days[ORIGIN].steps, sleep_hours=days[ORIGIN].sleep_hours, stress=days[ORIGIN].stress)
    again = fc.forecast(moved, ORIGIN)
    assert again.probabilities != made.probabilities
    assert again.references["personal"] == made.references["personal"]
    # The caller can name the origins itself.
    some = fc.forecast(days, ORIGIN, personal_origins=[ORIGIN - timedelta(k) for k in range(1, 15)])
    assert some.personal_days == 14 and some.references["personal"] != made.references["personal"]


def test_the_personal_reference_uses_the_rows_there_are_and_only_a_missing_one_makes_it_unavailable():
    fc = forecaster()
    # A window of 28 days needs 20 with an RHR: n days of history make n - 20 rows before the origin, at most 28.
    none = fc.forecast(participant_days(20), ORIGIN)
    assert none.personal_days == 0 and none.references["personal"] is None and none.contributions["personal"] is None
    assert none.expected_reference["personal"] is None and none.expected_shift["personal"] is None
    assert none.references["population"] is not None and none.contributions["population"] is not None
    assert math.isclose(sum(none.probabilities), 1.0, abs_tol=1e-12)
    for rows in (1, 5, 13, 14):
        few = fc.forecast(participant_days(20 + rows), ORIGIN)
        assert few.personal_days == rows and few.references["personal"] is not None
        assert few.contributions["personal"] is not None and few.expected_shift["personal"] is not None
    # With one row the personal background is that row's own prediction.
    one_day = participant_days(21)
    row = fc.builder.build(one_day, ORIGIN - timedelta(1))
    one = fc.forecast(one_day, ORIGIN)
    assert np.allclose(one.references["personal"], fc.model.predict_proba(np.array([fc._vector(row)]))[0], rtol=0, atol=1e-12)


def test_a_day_without_a_forecast_is_not_in_the_personal_rows():
    days = participant_days()
    for k in (3, 4, 5):  # three days without a value: their windows still hold 25 of 28 days
        days[ORIGIN - timedelta(k)] = Day(rhr=None, steps=100.0)
    days[ORIGIN - timedelta(2)] = Day(rhr=None, steps=100.0)  # a day with no RHR makes no forecast of its own
    made = forecaster().forecast(days, ORIGIN)
    assert made.personal_days == 28 - 4


def a_model_that_reads_two_features() -> DistributionForecaster:
    changed = artifact()
    changed["model"]["payload"]["trees"] = [
        a_tree(7, [(0, 0.0, 1, -1, -2)], [-1.5, 1.5]),  # dev0
        a_tree(12, [(0, 1.0, 1, -1, -2)], [-0.5, 2.0]),  # dev0
        a_tree(9, [(NAMES.index("g_steps"), 0.2, 0, -1, -2)], [1.0, -1.0]),  # g_steps
        a_tree(3, [], [0.3]),
    ]
    return DistributionForecaster.from_artifact(changed)


def test_a_group_the_model_never_reads_contributes_nothing():
    fc = a_model_that_reads_two_features()
    assert fc.model.used_features == {"dev0", "g_steps"}
    days = participant_days(rhr=lambda k: 60.0)
    days[ORIGIN] = Day(rhr=63.0, steps=6000.0, sleep_hours=7.0, stress=30.0)
    made = fc.forecast(days, ORIGIN)
    for name in ("population", "personal"):
        for group, contribution in made.contributions[name].items():
            if group in ("today", "steps"):
                assert max(abs(c) for c in contribution) > 1e-3, (name, group)
            else:
                assert contribution == [0.0] * 20, (name, group)
            if group not in ("today", "steps"):
                assert made.expected_shift[name][group] == 0.0
        total = sum(np.array(c) for c in made.contributions[name].values())
        assert np.abs(total - (np.array(made.probabilities) - np.array(made.references[name]))).max() <= 1e-9


def test_the_forecast_does_not_depend_on_the_order_of_the_groups_in_the_file():
    changed = artifact()
    changed["groups"] = dict(reversed(list(changed["groups"].items())))
    a, b = forecaster().forecast(participant_days(), ORIGIN), DistributionForecaster.from_artifact(changed).forecast(participant_days(), ORIGIN)
    assert a.probabilities == b.probabilities
    for name in a.contributions["population"]:
        assert np.allclose(a.contributions["population"][name], b.contributions["population"][name], rtol=0, atol=1e-12)
