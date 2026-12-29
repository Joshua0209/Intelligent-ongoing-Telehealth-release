from __future__ import annotations

import pytest

from telehealth_edge.protocol import NOT_REPORTED, Boot, Rejected, Sample, config_version, parse_line


def test_boot_line_parses():
    line = b'{"type":"boot","firmware_version":"0.2.0","sensor_revision":"dht22-ldr-r1","interval_ms":5000}'
    assert parse_line(line) == Boot("0.2.0", "dht22-ldr-r1", 5000)


def test_sample_keeps_light_zero_as_a_valid_reading():
    parsed = parse_line(b'{"type":"sample","seq":0,"uptime_ms":5000,"temp_c":28.0,"rh_pct":null,"light_raw":0}')
    assert isinstance(parsed, Sample)
    assert parsed.light_raw.value == 0 and parsed.light_raw.quality == "valid"
    assert parsed.rh_pct.value is None and parsed.rh_pct.quality == "missing"
    assert parsed.temp_c.quality == "valid"


def test_dust_and_co_parse_after_light():
    parsed = parse_line(
        b'{"type":"sample","seq":0,"uptime_ms":5000,"temp_c":28.0,"rh_pct":65.0,"light_raw":512,"dust_raw":312,"co_raw":300}'
    )
    assert isinstance(parsed, Sample)
    assert (parsed.dust_raw.value, parsed.dust_raw.quality) == (312, "valid")
    assert (parsed.co_raw.value, parsed.co_raw.quality) == (300, "valid")


def test_a_v2_line_from_older_firmware_without_dust_and_co_is_a_sample():
    parsed = parse_line(b'{"type":"sample","seq":0,"uptime_ms":5000,"temp_c":28.0,"rh_pct":65.0,"light_raw":512}')
    assert isinstance(parsed, Sample)
    assert parsed.dust_raw == NOT_REPORTED and parsed.co_raw == NOT_REPORTED
    assert parsed.co_raw.quality is None  # not reported, which is not the same as a failed read


def test_a_line_with_dust_but_no_co_is_a_sample_with_co_not_reported():
    parsed = parse_line(
        b'{"type":"sample","seq":0,"uptime_ms":5000,"temp_c":28.0,"rh_pct":65.0,"light_raw":512,"dust_raw":312}'
    )
    assert isinstance(parsed, Sample)
    assert (parsed.dust_raw.value, parsed.dust_raw.quality) == (312, "valid")
    assert parsed.co_raw == NOT_REPORTED


def test_null_dust_and_co_are_missing_not_zero():
    parsed = parse_line(
        b'{"type":"sample","seq":0,"uptime_ms":5000,"temp_c":28.0,"rh_pct":65.0,"light_raw":512,"dust_raw":null,"co_raw":null}'
    )
    assert isinstance(parsed, Sample)
    assert (parsed.dust_raw.value, parsed.dust_raw.quality) == (None, "missing")
    assert (parsed.co_raw.value, parsed.co_raw.quality) == (None, "missing")


@pytest.mark.parametrize(
    ("value", "quality"),
    [(1024, "invalid"), (-1, "invalid"), (1023, "valid"), (0, "valid")],
)
def test_dust_and_co_range_limits(value, quality):
    line = f'{{"type":"sample","seq":0,"uptime_ms":1,"temp_c":1,"rh_pct":1,"light_raw":1,"dust_raw":{value},"co_raw":{value}}}'
    parsed = parse_line(line.encode())
    assert isinstance(parsed, Sample)
    assert (parsed.dust_raw.value, parsed.dust_raw.quality) == (value, quality)
    assert (parsed.co_raw.value, parsed.co_raw.quality) == (value, quality)


@pytest.mark.parametrize(
    ("fields", "reason"),
    [
        ('"dust_raw":5.5', "bad_field:dust_raw"),
        ('"dust_raw":"312"', "bad_field:dust_raw"),
        ('"co_raw":300.5', "bad_field:co_raw"),
        ('"co_raw":"300"', "bad_field:co_raw"),
        ('"co_raw":true', "bad_field:co_raw"),
    ],
)
def test_wrongly_typed_dust_or_co_rejects_the_line(fields, reason):
    line = f'{{"type":"sample","seq":0,"uptime_ms":1,"temp_c":1,"rh_pct":1,"light_raw":1,{fields}}}'
    assert parse_line(line.encode()) == Rejected(reason)


_SOUND_PREFIX = '{"type":"sample","seq":0,"uptime_ms":1,"temp_c":1,"rh_pct":1,"light_raw":1,"dust_raw":1,"co_raw":1'


def test_sound_parses_after_co():
    parsed = parse_line(
        b'{"type":"sample","seq":0,"uptime_ms":5000,"temp_c":28.0,"rh_pct":65.0,"light_raw":512,"dust_raw":312,"co_raw":300,"sound_raw":42}'
    )
    assert isinstance(parsed, Sample)
    assert (parsed.sound_raw.value, parsed.sound_raw.quality) == (42, "valid")


def test_a_line_from_firmware_0_4_0_without_sound_is_a_sample_with_sound_not_reported():
    parsed = parse_line(_SOUND_PREFIX.encode() + b"}")
    assert isinstance(parsed, Sample)
    assert parsed.sound_raw == NOT_REPORTED
    assert parsed.sound_raw.quality is None  # not reported, which is not the same as a failed read
    assert (parsed.co_raw.value, parsed.co_raw.quality) == (1, "valid")


def test_null_sound_is_missing_not_zero():
    parsed = parse_line((_SOUND_PREFIX + ',"sound_raw":null}').encode())
    assert isinstance(parsed, Sample)
    assert (parsed.sound_raw.value, parsed.sound_raw.quality) == (None, "missing")


@pytest.mark.parametrize(
    ("value", "quality"),
    [(1024, "invalid"), (-1, "invalid"), (1023, "valid"), (0, "valid")],
)
def test_sound_range_limits(value, quality):
    parsed = parse_line((_SOUND_PREFIX + f',"sound_raw":{value}}}').encode())
    assert isinstance(parsed, Sample)
    assert (parsed.sound_raw.value, parsed.sound_raw.quality) == (value, quality)


@pytest.mark.parametrize("value", ["12.5", '"12"', "true", "[12]"])
def test_wrongly_typed_sound_rejects_the_line(value):
    assert parse_line((_SOUND_PREFIX + f',"sound_raw":{value}}}').encode()) == Rejected("bad_field:sound_raw")


def test_each_metric_fails_on_its_own():
    parsed = parse_line(b'{"type":"sample","seq":1,"uptime_ms":1,"temp_c":null,"rh_pct":55.5,"light_raw":null}')
    assert isinstance(parsed, Sample)
    assert (parsed.temp_c.quality, parsed.rh_pct.quality, parsed.light_raw.quality) == ("missing", "valid", "missing")


def test_out_of_range_values_are_kept_but_marked_invalid():
    parsed = parse_line(b'{"type":"sample","seq":1,"uptime_ms":1,"temp_c":125.0,"rh_pct":101.0,"light_raw":1024}')
    assert isinstance(parsed, Sample)
    assert parsed.temp_c.value == 125.0 and parsed.temp_c.quality == "invalid"
    assert parsed.rh_pct.quality == "invalid"
    assert parsed.light_raw.value == 1024 and parsed.light_raw.quality == "invalid"


@pytest.mark.parametrize(
    ("raw", "reason"),
    [
        (b"", "invalid_json"),
        (b"hello", "invalid_json"),
        (b'{"type":"sample","seq":3,"uptime_ms":20000,"temp_c":2', "invalid_json"),
        (b"\xff\xfe{}", "invalid_utf8"),
        (b"[1,2]", "not_object"),
        (b'{"seq":1}', "unknown_type"),
        (b'{"type":"ping"}', "unknown_type"),
        (b'{"type":"sample","seq":1,"uptime_ms":1,"temp_c":1,"rh_pct":1}', "missing_field:light_raw"),
        (b'{"type":"sample","seq":-1,"uptime_ms":1,"temp_c":1,"rh_pct":1,"light_raw":1}', "bad_field:seq"),
        (b'{"type":"sample","seq":true,"uptime_ms":1,"temp_c":1,"rh_pct":1,"light_raw":1}', "bad_field:seq"),
        (b'{"type":"sample","seq":1,"uptime_ms":1,"temp_c":"28","rh_pct":1,"light_raw":1}', "bad_field:temp_c"),
        (b'{"type":"sample","seq":1,"uptime_ms":1,"temp_c":NaN,"rh_pct":1,"light_raw":1}', "invalid_json"),
        (b'{"type":"sample","seq":1,"uptime_ms":1,"temp_c":1e999,"rh_pct":1,"light_raw":1}', "bad_field:temp_c"),
        (b'{"type":"sample","seq":1,"uptime_ms":1,"temp_c":1,"rh_pct":1,"light_raw":5.5}', "bad_field:light_raw"),
        (b'{"type":"boot","firmware_version":"0.2.0","sensor_revision":"x","interval_ms":0}', "bad_field:interval_ms"),
        (b'{"type":"boot","sensor_revision":"x","interval_ms":5000}', "missing_field:firmware_version"),
        # Values SQLite cannot bind must be rejected here, or they would crash the collector.
        (b'{"type":"sample","seq":99999999999999999999,"uptime_ms":1,"temp_c":1,"rh_pct":1,"light_raw":1}', "bad_field:seq"),
        (b'{"type":"sample","seq":1,"uptime_ms":1,"temp_c":1,"rh_pct":1,"light_raw":100000000000000000000}', "bad_field:light_raw"),
        (b'{"type":"sample","seq":1,"uptime_ms":1,"temp_c":100000000000000000000,"rh_pct":1,"light_raw":1}', "bad_field:temp_c"),
        (b'{"type":"boot","firmware_version":"\\ud800","sensor_revision":"x","interval_ms":5000}', "bad_field:firmware_version"),
    ],
)
def test_malformed_lines_are_rejected_with_a_reason(raw: bytes, reason: str):
    assert parse_line(raw) == Rejected(reason)


def test_deeply_nested_input_is_rejected_not_raised():
    assert parse_line(b"[" * 500 + b"]" * 500) in (Rejected("invalid_json"), Rejected("not_object"))


@pytest.mark.parametrize(("interval_ms", "expected"), [(5000, "sample-5s-v1"), (60000, "sample-60s-v1"), (250, "sample-250ms-v1")])
def test_config_version_names_the_interval(interval_ms: int, expected: str):
    assert config_version(interval_ms) == expected
