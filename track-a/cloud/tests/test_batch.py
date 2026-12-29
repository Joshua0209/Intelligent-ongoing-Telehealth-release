from __future__ import annotations

import gzip
import hashlib
import json
from datetime import UTC, datetime, timedelta

import pytest

from telehealth_cloud.batch import MAX_COMPRESSED_BYTES, MAX_DECOMPRESSED_BYTES, MAX_RECORDS, Rejection, parse_batch
from telehealth_cloud.fake_pi import make_batch, make_event, make_sample

from .conftest import CONTRACT_NOW

NOW = datetime(2026, 12, 8, 12, 0, 0, tzinfo=UTC)


def document(**changes: object) -> dict:
    sample = make_sample("s1", 0, NOW)
    return {
        "schema": "envhealth.batch.v1",
        "device_id": "uno-1",
        "deployment_id": "dep-1",
        "batch_id": "b1",
        "batch_created_at": "2026-12-08T11:59:00Z",
        "records": [sample],
        **changes,
    }


def encode(doc: object) -> bytes:
    return json.dumps(doc).encode()


def reject(body: bytes, encoding: str | None = None) -> Rejection:
    with pytest.raises(Rejection) as caught:
        parse_batch(body, encoding, NOW)
    return caught.value


def test_the_contract_example_parses_and_keeps_the_zero_reading_and_the_missing_one(contract_bytes: bytes):
    batch = parse_batch(contract_bytes, None, CONTRACT_NOW)
    metrics = {m.metric_id: m for m in batch.samples[0].metrics}
    assert metrics["light_raw"].value == 0.0 and metrics["light_raw"].quality == "valid"
    assert metrics["rh_pct"].value is None and metrics["rh_pct"].quality == "missing"
    assert metrics["rh_pct"].error_code == "SENSOR_TIMEOUT"
    assert metrics["dust_raw"].value == 312.0 and metrics["dust_raw"].quality == "valid"
    assert metrics["co_raw"].value == 300.0 and metrics["co_raw"].quality == "valid"
    assert metrics["sound_raw"].value == 42.0 and metrics["sound_raw"].quality == "valid"
    assert batch.digest == hashlib.sha256(contract_bytes).hexdigest()


def test_a_sample_without_dust_co_and_sound_still_parses():
    doc = document()
    for key in ("dust_raw", "co_raw", "sound_raw"):
        del doc["records"][0]["metrics"][key]
    batch = parse_batch(encode(doc), None, NOW)
    assert {m.metric_id for m in batch.samples[0].metrics} == {"temp_c", "rh_pct", "light_raw"}


def test_a_sample_from_the_dust_firmware_without_co_and_sound_still_parses():
    doc = document()
    del doc["records"][0]["metrics"]["co_raw"], doc["records"][0]["metrics"]["sound_raw"]
    batch = parse_batch(encode(doc), None, NOW)
    assert {m.metric_id for m in batch.samples[0].metrics} == {"temp_c", "rh_pct", "light_raw", "dust_raw"}


def test_a_sample_from_the_first_five_metrics_firmware_without_sound_still_parses():
    doc = document()
    del doc["records"][0]["metrics"]["sound_raw"]
    batch = parse_batch(encode(doc), None, NOW)
    assert {m.metric_id for m in batch.samples[0].metrics} == {"temp_c", "rh_pct", "light_raw", "dust_raw", "co_raw"}


def test_a_null_or_out_of_range_sound_reading_parses_with_its_quality():
    doc = document()
    doc["records"][0]["metrics"]["sound_raw"] = {"value": None, "quality": "missing", "error_code": "ADC_ERROR"}
    parsed = parse_batch(encode(doc), None, NOW).samples[0].metrics
    assert {m.metric_id: (m.value, m.quality) for m in parsed}["sound_raw"] == (None, "missing")
    doc["records"][0]["metrics"]["sound_raw"] = {"value": 1024, "quality": "invalid"}
    parsed = parse_batch(encode(doc), None, NOW).samples[0].metrics
    assert {m.metric_id: (m.value, m.quality) for m in parsed}["sound_raw"] == (1024.0, "invalid")


def test_the_digest_covers_the_decompressed_bytes_not_the_wire_form(contract_bytes: bytes):
    plain = parse_batch(contract_bytes, None, CONTRACT_NOW)
    zipped = parse_batch(gzip.compress(contract_bytes), "gzip", CONTRACT_NOW)
    assert plain.digest == zipped.digest


def test_fractional_seconds_and_events_parse():
    body = make_batch("uno-1", "dep-1", "b1", NOW - timedelta(minutes=1), [make_event("e1", "usb_attached", "s1", None)])
    batch = parse_batch(body, None, NOW)
    assert batch.events[0].observed_at is None and batch.events[0].time_quality == "unsynced"
    doc = document()
    doc["records"][0]["edge_received_at"] = "2026-12-08T11:58:00.5Z"
    assert parse_batch(encode(doc), None, NOW).samples[0].edge_received_at.microsecond == 500000


@pytest.mark.parametrize(
    ("mutate", "reason"),
    [
        (lambda d: d.update(schema="other"), "schema_violation"),
        (lambda d: d.update(records=[]), "schema_violation"),
        (lambda d: d.update(batch_id="bad id"), "schema_violation"),
        (lambda d: d.update(batch_created_at="2026-12-08T11:59:00+08:00"), "schema_violation"),
        (lambda d: d.update(batch_created_at="2026-12-01T11:59:00Z"), "retry_window_expired"),
        (lambda d: d["records"][0].update(kind="other"), "schema_violation"),
        (lambda d: d["records"][0].update(seq=-1), "schema_violation"),
        (lambda d: d["records"][0].update(seq=True), "schema_violation"),
        (lambda d: d["records"][0].update(metrics={}), "schema_violation"),
        (lambda d: d["records"][0]["metrics"]["temp_c"].update(value=None), "schema_violation"),
        (lambda d: d["records"][0]["metrics"]["temp_c"].update(quality="missing"), "schema_violation"),
        (lambda d: d["records"][0]["metrics"]["temp_c"].update(value=True), "schema_violation"),
        (lambda d: d["records"][0]["metrics"]["temp_c"].update(quality="ok"), "schema_violation"),
        (lambda d: d["records"].append(d["records"][0]), "duplicate_record"),
    ],
)
def test_a_batch_that_breaks_the_schema_is_refused_whole(mutate, reason):
    doc = document()
    mutate(doc)
    assert reject(encode(doc)).status == 422
    assert reject(encode(doc)).reason == reason


@pytest.mark.parametrize(
    "mutate",
    [
        lambda d, bad: d.update(device_id=bad),
        lambda d, bad: d.update(deployment_id=bad),
        lambda d, bad: d.update(batch_id=bad),
        lambda d, bad: d["records"][0].update(stream_id=bad),
        lambda d, bad: d["records"][0]["metrics"].update({bad: {"value": 1, "quality": "valid"}}),
        lambda d, bad: d["records"].append(make_event(bad, "usb_attached", None, None)),
        lambda d, bad: d["records"].append(make_event("e1", "usb_attached", bad, None)),
    ],
)
@pytest.mark.parametrize("bad", ["id\n", "\nid", "i\nd", "x" * 65, ""])
def test_an_identifier_must_match_whole_not_just_up_to_a_trailing_newline(mutate, bad):
    doc = document()
    mutate(doc, bad)
    rejection = reject(encode(doc))
    assert (rejection.status, rejection.reason) == (422, "schema_violation")


def test_a_64_character_identifier_is_accepted():
    batch = parse_batch(encode(document(batch_id="x" * 64)), None, NOW)
    assert batch.batch_id == "x" * 64


def test_not_json_is_refused():
    assert reject(b"{truncated").reason == "invalid_json"
    assert reject(b'{"schema": NaN}').reason == "invalid_json"
    assert reject(b"\xff\xfe").reason == "invalid_json"


def test_nan_in_a_reading_is_not_json():
    body = encode(document()).replace(b'"value": 28.0', b'"value": NaN')
    assert reject(body).reason == "invalid_json"


def event_with_detail(detail: object) -> dict:
    return {**make_event("e1", "usb_attached", "s1", None), "detail": detail}


@pytest.mark.parametrize(
    "mutate",
    [
        lambda d: d["records"][0].update(firmware_version="fw\x00"),
        lambda d: d["records"][0].update(firmware_version="\ud800"),
        lambda d: d["records"][0]["metrics"]["temp_c"].update(value=None, quality="invalid", error_code="E\x00"),
        lambda d: d["records"][0]["metrics"]["temp_c"].update(value=10**400),
        lambda d: d["records"].append(make_event("e1", "type\x00", "s1", None)),
        lambda d: d["records"].append(event_with_detail({"note": "a\x00b"})),
        lambda d: d["records"].append(event_with_detail({"k\x00": 1})),
        lambda d: d["records"].append(event_with_detail({"outer": [{"note": "\udfff"}]})),
    ],
)
def test_values_the_database_cannot_store_are_422_not_a_server_error(mutate):
    doc = document()
    mutate(doc)
    rejection = reject(encode(doc))
    assert (rejection.status, rejection.reason) == (422, "schema_violation")


def test_a_number_beyond_float_range_in_event_detail_is_refused():
    body = encode(document(records=[event_with_detail({"n": 0})])).replace(b'"n": 0', b'"n": 1e400')
    assert reject(body).reason == "schema_violation"


def test_deeply_nested_input_is_refused_not_a_crash():
    nested = b"[" * 100_000 + b"]" * 100_000
    body = encode(document(records=[event_with_detail({"n": 0})])).replace(b'"n": 0', b'"n": ' + nested)
    assert reject(body).reason == "invalid_json"


def test_an_unknown_encoding_and_a_damaged_gzip_stream_are_refused():
    assert reject(b"{}", "br").reason == "unsupported_encoding"
    assert reject(gzip.compress(b"{}")[:-6], "gzip").reason == "invalid_encoding"
    assert reject(b"not gzip", "gzip").reason == "invalid_encoding"


def test_a_small_body_that_inflates_past_the_limit_is_refused_before_it_is_expanded():
    bomb = gzip.compress(b" " * (MAX_DECOMPRESSED_BYTES + 1), compresslevel=9)
    assert len(bomb) < MAX_COMPRESSED_BYTES
    rejection = reject(bomb, "gzip")
    assert (rejection.status, rejection.reason) == (413, "payload_too_large")


def test_an_oversized_body_and_too_many_records_are_413():
    assert reject(b" " * (MAX_COMPRESSED_BYTES + 1)).status == 413
    many = document(records=[make_sample("s1", seq, NOW) for seq in range(MAX_RECORDS + 1)])
    rejection = reject(encode(many))
    assert (rejection.status, rejection.reason) == (413, "too_many_records")
