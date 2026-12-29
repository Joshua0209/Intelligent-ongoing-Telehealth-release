from __future__ import annotations

from pathlib import Path

import pytest

from telehealth_edge.protocol import Sample, parse_line
from telehealth_edge.replay import Step, _interval_after, parse_scenario


def test_scenario_steps_and_comments():
    text = "# comment\n\n{\"type\":\"ping\"}\n@sleep 1.5\n@partial {\"a\":\n@unplug\n@plug\n"
    assert parse_scenario(text) == [
        Step("line", '{"type":"ping"}'),
        Step("sleep", seconds=1.5),
        Step("partial", '{"a":'),
        Step("unplug"),
        Step("plug"),
    ]


@pytest.mark.parametrize("text", ["@sleep soon", "@teleport"])
def test_bad_directives_name_their_line(text: str):
    with pytest.raises(ValueError, match="line 1"):
        parse_scenario(text)


def test_only_a_valid_boot_line_changes_the_cadence():
    boot = '{"type":"boot","firmware_version":"0.2.0","sensor_revision":"x","interval_ms":5000}'
    assert _interval_after(boot, 1.0) == 5.0
    # "boot" appears in a text field of a sample; that is not a boot line
    sample = '{"type":"sample","seq":0,"uptime_ms":1,"temp_c":1,"rh_pct":1,"light_raw":1,"note":"boot","interval_ms":9000}'
    assert _interval_after(sample, 1.0) == 1.0
    assert _interval_after("boot", 1.0) == 1.0


def _scenario_lines(name: str) -> list[str]:
    text = (Path(__file__).parent.parent / "scenarios" / name).read_text()
    return [step.text for step in parse_scenario(text) if step.kind == "line"]


def test_walk_scenario_carries_dust_and_co_with_one_failed_read_each():
    samples = [parsed for parsed in map(parse_line, map(str.encode, _scenario_lines("walk.scenario"))) if isinstance(parsed, Sample)]
    assert len(samples) == 80
    assert all(s.dust_raw.quality in ("valid", "missing") for s in samples)
    assert all(s.co_raw.quality in ("valid", "missing") for s in samples)
    assert sum(s.co_raw.quality == "missing" for s in samples) == 1


def test_walk_scenario_carries_sound_with_one_failed_read():
    samples = [parsed for parsed in map(parse_line, map(str.encode, _scenario_lines("walk.scenario"))) if isinstance(parsed, Sample)]
    assert all(s.sound_raw.quality in ("valid", "missing") for s in samples)
    assert sum(s.sound_raw.quality == "missing" for s in samples) == 1


def test_sound_faults_scenario_covers_a_failed_read_zero_and_out_of_range():
    samples = [parsed for parsed in map(parse_line, map(str.encode, _scenario_lines("sound-faults.scenario"))) if isinstance(parsed, Sample)]
    sound = [(s.sound_raw.value, s.sound_raw.quality) for s in samples]
    assert (None, "missing") in sound and (0, "valid") in sound and (1024, "invalid") in sound
    # The other metrics stay valid on every line, including the one with the failed sound read.
    assert all(m.quality == "valid" for s in samples for m in (s.temp_c, s.rh_pct, s.light_raw, s.dust_raw, s.co_raw))


def test_probe_failure_scenario_stays_in_the_old_v2_format():
    lines = _scenario_lines("probe-failure.scenario")
    samples = [parsed for parsed in map(parse_line, map(str.encode, lines)) if isinstance(parsed, Sample)]
    assert len(samples) == 11
    assert all(s.dust_raw.quality is None and s.co_raw.quality is None and s.sound_raw.quality is None for s in samples)
