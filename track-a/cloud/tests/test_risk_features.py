"""The risk model's features: the same numbers as the research pipeline, and the rules that keep a forecast honest."""

from __future__ import annotations

import json
from datetime import date, timedelta
from pathlib import Path

import pytest

from telehealth_cloud.risk.features import (
    BEHAVIOR_FEATURES,
    FEATURE_SETS,
    STATE_FEATURES,
    Day,
    FeatureSpec,
    StateBehaviorFeatures,
    day_from_garmin,
    feature_builder,
)

PARITY = json.loads((Path(__file__).parent / "fixtures" / "risk_features_parity.json").read_text())
PARITY_SHORT = json.loads((Path(__file__).parent / "fixtures" / "risk_features_parity_short.json").read_text())
ORIGIN = date(2027, 2, 1)  # a Monday


def run_of(values: list[float | None], last: date = ORIGIN, **others) -> dict[date, Day]:
    """Days that end on `last`, one value of RHR per day (None for no value), every other field the same for all days."""
    return {last - timedelta(len(values) - 1 - i): Day(rhr=value, **others) for i, value in enumerate(values)}


def research_days(participant: str, parity: dict = PARITY) -> dict[date, Day]:
    return {
        date.fromisoformat(row["date"]): day_from_garmin(
            rhr=row["rhr"], steps=row["steps"], sleep_hours=row["sleep_hours"], stress=row["stress"]
        )
        for row in parity["participants"][participant]["days"]
    }


def research_builder(parity: dict = PARITY) -> StateBehaviorFeatures:
    return StateBehaviorFeatures(FeatureSpec.from_mapping(parity["spec"]), parity["behavior_scales"])


@pytest.mark.parametrize("participant", sorted(PARITY["participants"]))
def test_every_feature_equals_what_the_research_pipeline_computed_on_the_same_days(participant):
    assert_parity(PARITY, participant)


@pytest.mark.parametrize("participant", sorted(PARITY_SHORT["participants"]))
def test_the_short_windows_of_a_model_trained_on_a_thin_history_give_the_same_numbers_as_the_research(participant):
    """A baseline of the last seven days with five needed, and behavior anomalies from the third day on."""
    assert PARITY_SHORT["spec"] == {"baseline_days": 7, "min_baseline_days": 5, "behavior_days": 14, "min_behavior_days": 3}
    assert_parity(PARITY_SHORT, participant)
    expected = PARITY_SHORT["participants"][participant]["expected"]
    assert not any(row["eligible"] for row in expected[:4])  # four days of history never make a baseline of five
    assert any(row["eligible"] for row in expected[4:8])


def test_a_model_with_short_windows_forecasts_from_five_days_and_the_proof_of_concept_relaxation_marks_less():
    builder = research_builder(PARITY_SHORT)
    five = run_of([62.0, 60.0, 64.0, 63.0, 61.0])

    assert builder.build(run_of([62.0, 60.0, 64.0, 63.0]), ORIGIN) is None  # four days: not yet
    made = builder.build(five, ORIGIN)
    assert made is not None and made["dev0"] == -1.0 and made["dev4"] == 0.0 and made["dev5"] is None
    assert made["dev_mean7"] == pytest.approx(0.0)  # five known deviations, -1 +1 +2 -2 0 against the median 62
    assert builder.history_days(five, ORIGIN) == 5 and builder.trained_history_days == 5

    relaxed = builder.with_min_history(3)  # a proof of concept: less than the model was trained on, and marked as such
    assert relaxed.build(run_of([62.0, 60.0, 64.0]), ORIGIN) is not None
    assert relaxed.trained_history_days == 5 and relaxed.history_days(run_of([62.0, 60.0, 64.0]), ORIGIN) == 3
    assert builder.build(run_of([62.0, 60.0, 64.0, 63.0, None]), ORIGIN) is None  # never without the RHR of the day itself


def assert_parity(parity: dict, participant: str) -> None:
    builder, days = research_builder(parity), research_days(participant, parity)
    assert builder.names == tuple(parity["feature_names"])

    for row in parity["participants"][participant]["expected"]:
        got = builder.build(days, date.fromisoformat(row["date"]))
        if not row["eligible"]:
            assert got is None, row["date"]  # no RHR that day, or no baseline yet: the research drops the origin too
            continue
        assert got is not None, row["date"]
        for name, expected in row["features"].items():
            assert (got[name] is None) == (expected is None), (row["date"], name)
            if expected is not None:
                assert got[name] == pytest.approx(expected, abs=1e-9), (row["date"], name)


@pytest.mark.parametrize("participant", sorted(PARITY["participants"]))
def test_nothing_after_the_origin_day_reaches_a_feature(participant):
    builder, days = research_builder(), research_days(participant)
    for row in PARITY["participants"][participant]["expected"][::7]:
        origin = date.fromisoformat(row["date"])
        past = {on: day for on, day in days.items() if on <= origin}
        scrambled = {**past, **{origin + timedelta(k): Day(rhr=200, steps=1, sleep_hours=24, stress=100) for k in range(1, 10)}}
        assert builder.build(scrambled, origin) == builder.build(past, origin)


@pytest.mark.parametrize("participant", sorted(PARITY["participants"]))
def test_the_days_the_builder_says_it_reads_are_all_it_reads(participant):
    builder, days = research_builder(), research_days(participant)
    assert builder.lookback_days == 62  # the behavior baseline of the day two days back starts sixty days before it
    for row in PARITY["participants"][participant]["expected"]:
        origin = date.fromisoformat(row["date"])
        recent = {on: day for on, day in days.items() if origin - timedelta(builder.lookback_days) <= on <= origin}
        assert builder.build(recent, origin) == builder.build(days, origin), row["date"]


def test_the_wear_check_makes_the_rhr_of_a_day_without_steps_unknown_and_leaves_the_behavior_values():
    unworn = day_from_garmin(rhr=61, steps=0, sleep_hours=7, stress=30)
    assert (unworn.rhr, unworn.steps, unworn.sleep_hours, unworn.stress) == (None, 0.0, 7.0, 30.0)
    assert day_from_garmin(rhr=61, steps=None, sleep_hours=None, stress=None).rhr is None
    assert day_from_garmin(rhr=61, steps=1, sleep_hours=None, stress=None).rhr == 61.0
    assert day_from_garmin(rhr=float("nan"), steps=1, sleep_hours=None, stress=None).rhr is None


def test_a_forecast_needs_the_rhr_of_its_own_day_and_enough_days_for_a_baseline():
    spec = FeatureSpec(baseline_days=10, min_baseline_days=5, behavior_days=10, min_behavior_days=5)
    builder = StateBehaviorFeatures(spec)

    assert builder.build(run_of([60, 61, 62, 63]), ORIGIN) is None  # four days: no baseline yet
    assert builder.build(run_of([60, 61, 62, 63, 64]), ORIGIN) is not None
    assert builder.build(run_of([60, 61, 62, 63, 64, None]), ORIGIN) is None  # today has no RHR


def test_the_scale_has_a_floor_and_a_flat_series_has_no_deviation():
    spec = FeatureSpec(baseline_days=10, min_baseline_days=5, behavior_days=10, min_behavior_days=5)
    flat = StateBehaviorFeatures(spec).build(run_of([60.0] * 8), ORIGIN)

    assert flat is not None
    assert flat["scale"] == 1.0 and flat["dev0"] == 0.0 and flat["dev_mean7"] == 0.0

    wide = StateBehaviorFeatures(spec).build(run_of([50.0, 70.0, 50.0, 70.0, 50.0, 70.0, 50.0, 70.0]), ORIGIN)
    assert wide is not None and wide["scale"] == pytest.approx(1.4826 * 10)  # MAD 10 around the median 60


def test_the_weekday_dummies_describe_the_day_forecast_and_monday_is_the_reference():
    spec = FeatureSpec(baseline_days=10, min_baseline_days=5, behavior_days=10, min_behavior_days=5)
    builder = StateBehaviorFeatures(spec)

    def dummies(origin: date) -> list[float | None]:
        features = builder.build(run_of([60.0] * 6, last=origin), origin)
        assert features is not None
        return [features[f"wd{d}"] for d in range(1, 7)]

    assert ORIGIN.weekday() == 0
    assert dummies(ORIGIN) == [1.0, 0, 0, 0, 0, 0]  # Monday: tomorrow is Tuesday
    assert dummies(ORIGIN + timedelta(6)) == [0, 0, 0, 0, 0, 0]  # Sunday: tomorrow is Monday


def test_a_behavior_value_is_compared_with_the_days_before_it_and_never_with_itself():
    spec = FeatureSpec(baseline_days=10, min_baseline_days=5, behavior_days=10, min_behavior_days=5)
    builder = StateBehaviorFeatures(spec, {"steps": 25.0})
    days = run_of([60.0] * 16, steps=100.0)
    days[ORIGIN] = Day(rhr=60.0, steps=150.0)

    features = builder.build(days, ORIGIN)

    assert features is not None
    assert features["g_steps"] == pytest.approx(2.0)  # (150 - median of the ten days before) / 25
    assert features["g_steps_3d"] == pytest.approx(2.0 / 3)  # the two days before it were ordinary: 0, 0, 2
    assert features["g_sleep_hours"] is None and features["g_stress_3d"] is None  # no scale, no value: unknown, not zero


def test_a_shorter_history_works_when_the_windows_are_shortened_and_the_default_windows_then_refuse():
    week = run_of([60.0, 61, 59, 60, 62, 60, 61, 60])
    short = FeatureSpec(baseline_days=28, min_baseline_days=7, behavior_days=14, min_behavior_days=7)

    assert StateBehaviorFeatures(short).build(week, ORIGIN) is not None
    assert StateBehaviorFeatures().build(week, ORIGIN) is None  # the research windows need twenty days


def test_a_proof_of_concept_may_forecast_on_fewer_days_and_uses_only_the_days_there_are():
    strict, five = StateBehaviorFeatures(), run_of([60.0, 61, 59, 60, 64])  # the research windows need 20 days
    assert strict.build(five, ORIGIN) is None

    short = strict.with_min_history(3)
    features = short.build(five, ORIGIN)

    # The baseline is the median of the five real days; the two days before the first are unknown, not normal.
    assert [features[f"dev{k}"] for k in range(7)] == [4.0, 0.0, -1.0, 1.0, 0.0, None, None]
    assert (short.history_days(five, ORIGIN), short.trained_history_days) == (5, 20)
    assert short.build(run_of([60.0, 61]), ORIGIN) is None  # still not with fewer than it was told to accept
    assert strict.build(five, ORIGIN) is None and strict.spec.min_baseline_days == 20  # the builder it came from is unchanged
    assert short.with_min_history(2).trained_history_days == 20  # relaxing again does not forget what it was trained on


@pytest.mark.parametrize("days", [0, -1, 20, 28])
def test_the_minimum_history_can_only_be_relaxed_never_tightened_or_removed(days: int):
    with pytest.raises(ValueError, match="minimum history must be 1 to 19"):
        StateBehaviorFeatures().with_min_history(days)


def test_a_spec_with_an_impossible_window_or_an_unknown_key_is_refused():
    with pytest.raises(ValueError, match="min_baseline_days"):
        FeatureSpec(baseline_days=7, min_baseline_days=8)
    with pytest.raises(ValueError, match="unknown feature spec keys"):
        FeatureSpec.from_mapping({"baseline_days": 28, "lag_days": 3})
    with pytest.raises(ValueError, match="positive"):
        StateBehaviorFeatures(behavior_scales={"steps": 0.0})


def test_the_builder_is_found_by_the_feature_set_it_was_trained_with_and_gives_back_its_parameters():
    builder = feature_builder("sg-v1", {"spec": {"min_baseline_days": 7}, "behavior_scales": {"stress": 12.5}})

    assert isinstance(builder, StateBehaviorFeatures)
    assert builder.params == {"spec": FeatureSpec(min_baseline_days=7).to_mapping(), "behavior_scales": {"stress": 12.5}}
    assert feature_builder("sg-v1", builder.params).params == builder.params
    assert builder.names == (*STATE_FEATURES, *BEHAVIOR_FEATURES)
    assert sorted(FEATURE_SETS) == ["sg-v1"]
    with pytest.raises(ValueError, match="unknown feature set"):
        feature_builder("no-such-set", {})
