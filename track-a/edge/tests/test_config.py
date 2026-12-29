from __future__ import annotations

import pytest

from telehealth_edge.config import Settings


def test_command_line_override_wins_over_an_invalid_environment_value():
    settings = Settings.from_env({"TELEHEALTH_ORIGIN": "bogus"}, role="collect", origin="simulation")
    assert settings.origin == "simulation"


def test_invalid_value_that_nothing_overrides_is_rejected():
    with pytest.raises(ValueError, match="origin"):
        Settings.from_env({"TELEHEALTH_ORIGIN": "bogus"}, role="collect")


def test_device_id_cannot_contain_path_or_markup_characters():
    with pytest.raises(ValueError, match="device_id"):
        Settings(device_id="a/b")


@pytest.mark.parametrize("device_id", ["uno\n", "\nuno", "un\no", "", "x" * 65])
def test_device_id_must_match_whole_not_just_up_to_a_trailing_newline(device_id: str):
    with pytest.raises(ValueError, match="device_id"):
        Settings(device_id=device_id)


def test_a_64_character_device_id_is_accepted():
    assert Settings(device_id="x" * 64).device_id == "x" * 64


def test_the_collector_does_not_read_the_cloud_variables() -> None:
    env = {
        "TELEHEALTH_BATCH_INTERVAL_S": "soon", "TELEHEALTH_BATCH_MAX_RECORDS": "many",
        "TELEHEALTH_HEARTBEAT_INTERVAL_S": "soon", "TELEHEALTH_CLOUD_URL": "nope",
    }
    assert Settings.from_env(env, role="collect").cloud_url is None


@pytest.mark.parametrize("interval", [float("inf"), float("nan"), 0.001, -1.0, 3601])
def test_batch_interval_must_be_within_cloud_bounds(interval: float) -> None:
    with pytest.raises(ValueError, match="batch_interval_s"):
        Settings.from_env({"TELEHEALTH_BATCH_INTERVAL_S": str(interval)}, role="uplink")


@pytest.mark.parametrize("interval", [float("inf"), float("nan"), 0.001, -1.0, 3601])
def test_heartbeat_interval_must_be_within_cloud_bounds(interval: float) -> None:
    with pytest.raises(ValueError, match="heartbeat_interval_s"):
        Settings.from_env({}, role="heartbeat", heartbeat_interval_s=interval)


def test_uplink_ignores_the_heartbeat_period_and_uses_its_own() -> None:
    settings = Settings.from_env(
        {
            "TELEHEALTH_HEARTBEAT_INTERVAL_S": "soon", "TELEHEALTH_BATCH_INTERVAL_S": "5",
            "TELEHEALTH_BATCH_MAX_RECORDS": "100", "TELEHEALTH_CLOUD_URL": "https://cloud.test",
        },
        role="uplink",
    )
    assert (settings.heartbeat_interval_s, settings.batch_interval_s, settings.batch_max_records) == (60.0, 5.0, 100)
    assert settings.cloud_url == "https://cloud.test"


def test_heartbeat_ignores_the_batch_settings_and_uses_its_own() -> None:
    settings = Settings.from_env(
        {
            "TELEHEALTH_HEARTBEAT_INTERVAL_S": "3600", "TELEHEALTH_BATCH_INTERVAL_S": "soon",
            "TELEHEALTH_BATCH_MAX_RECORDS": "many", "TELEHEALTH_CLOUD_URL": "https://cloud.test",
        },
        role="heartbeat",
    )
    assert (settings.heartbeat_interval_s, settings.batch_interval_s, settings.batch_max_records) == (3600.0, 60.0, 500)
    assert settings.cloud_url == "https://cloud.test"


@pytest.mark.parametrize("url", ["cloud.test", "ftp://cloud.test", "http://", "http://cloud.test/?a=1", "http://cloud.test/#x"])
def test_cloud_url_must_be_a_base_url(url: str):
    with pytest.raises(ValueError, match="cloud_url"):
        Settings(cloud_url=url)


@pytest.mark.parametrize("url", ["http://cloud.test", "https://cloud.test:8443/ingest/"])
def test_a_base_url_with_a_path_is_accepted(url: str):
    assert Settings(cloud_url=url).cloud_url == url
