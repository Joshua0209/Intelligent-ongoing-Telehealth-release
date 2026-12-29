"""The provisioned Grafana dashboards, checked without Grafana: every file is valid, every query is one the read-only role
may run, and the AWS dashboards ask CloudWatch only for named things.

Grafana lets any org member run arbitrary SELECTs through the data sources, so a panel that needs a table the role cannot
read would also be a hint that the role is too wide. The SQL is run as `telehealth_reader` against freshly migrated stores
(empty: it proves the statements parse and the role may read everything they touch, not what they return)."""

from __future__ import annotations

import json
import re
from collections.abc import Iterator
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

import psycopg
import pytest
import yaml
from psycopg.conninfo import make_conninfo

from telehealth_cloud.cli import main
from telehealth_cloud.db import CONTROL_MIGRATIONS, READER_ROLE

from .conftest import scratch_database
from .dashboard_support import (
    FACTOR_GROUPS,
    GRAFANA_DIR,
    as_postgres,
    distribution_row,
    insert_distribution,
    load,
    panels,
    queries,
    walk,
)

PASSWORD = "dashboard-test-pw"
SQL_DATASOURCES = {"telemetry", "control"}
TRACK_A = sorted((GRAFANA_DIR / "dashboards").glob("*.json"))
AWS = sorted((GRAFANA_DIR / "dashboards-aws").glob("*.json"))
ALERT_RULES = GRAFANA_DIR / "provisioning" / "alerting" / "telehealth.yaml"
EXPECTED_TRACK_A = {"overview", "device", "database", "metrics", "garmin", "fleet", "insight", "compare"}
EXPECTED_AWS = {"aws-service", "aws-infrastructure", "aws-garmin"}
# The panel types a Track A dashboard uses: Grafana's own, and Business Charts (Apache ECharts), the one plugin the image
# installs, at the version it pins. The page "RHR 預測" draws bars in a tooltip and lines over a heatmap with it.
CORE_PANELS = {"barchart", "row", "stat", "state-timeline", "table", "text", "timeseries"}
ECHARTS = "volkovlabs-echarts-panel"
ECHARTS_VERSION = "7.3.0"
INSIGHT_FILE = GRAFANA_DIR / "dashboards" / "insight.json"
# The only wearable relations the role may read: the attributed views (the forecast distributions are attributed like the
# values they were made from) and the status views without user ids.
WEARABLE_VIEWS = {
    "wearable_sample_attributed",
    "wearable_sleep_effective",
    "wearable_summary_attributed",
    "risk_distribution_attributed",
    "wearable_summary_status",
    "wearable_loader_status",
    "wearable_conflict_review",
}


def datasource_uids(document: dict) -> set[str]:
    return {node["datasource"]["uid"] for node in walk(document) if isinstance(node.get("datasource"), dict)}


def test_every_dashboard_is_present_and_uids_are_unique():
    assert {p.stem for p in TRACK_A} == EXPECTED_TRACK_A
    assert {p.stem for p in AWS} == EXPECTED_AWS
    for group in (TRACK_A, AWS):
        uids = [load(p)["uid"] for p in group]
        assert len(uids) == len(set(uids)), uids
    assert load(GRAFANA_DIR / "dashboards" / "metrics.json")["uid"] == "telehealth-metrics"
    assert load(GRAFANA_DIR / "dashboards" / "garmin.json")["uid"] == "telehealth-garmin"
    assert load(GRAFANA_DIR / "dashboards-aws" / "aws-garmin.json")["uid"] == "telehealth-aws-garmin"


@pytest.mark.parametrize("path", TRACK_A, ids=lambda p: p.stem)
def test_track_a_dashboards_use_only_the_two_postgres_data_sources(path: Path):
    document = load(path)
    assert datasource_uids(document) <= SQL_DATASOURCES
    assert document["schemaVersion"] == 39 and document["editable"] is False and "track-a" in document["tags"]
    assert queries(document)


@pytest.mark.parametrize("path", AWS, ids=lambda p: p.stem)
def test_aws_dashboards_use_only_the_cloudwatch_data_source(path: Path):
    document = load(path)
    assert datasource_uids(document) == {"cloudwatch"}
    assert document["schemaVersion"] == 39 and document["refresh"] == "5m"


def test_the_grafana_image_closes_sign_up_anonymous_access_and_new_organisations():
    """Set once in the image, so compose and the AWS task (which overrides only addresses and secrets) both have it."""
    dockerfile = (GRAFANA_DIR / "Dockerfile").read_text(encoding="utf-8")
    for setting in ("GF_USERS_ALLOW_SIGN_UP=false", "GF_AUTH_ANONYMOUS_ENABLED=false", "GF_USERS_ALLOW_ORG_CREATE=false"):
        assert setting in dockerfile


def test_the_grafana_image_installs_the_business_charts_plugin_at_a_pinned_version_outside_the_data_volume():
    """At build time, so a running Grafana never needs the internet for it; the version is pinned so a new one is a reviewed change;
    in a directory the compose data volume (`/var/lib/grafana`) does not hide; and signed, so nothing unsigned is allowed to load."""
    dockerfile = (GRAFANA_DIR / "Dockerfile").read_text(encoding="utf-8")
    code = "\n".join(line for line in dockerfile.splitlines() if not line.lstrip().startswith("#"))
    assert re.search(rf"grafana cli\b[^\n]*\bplugins install {ECHARTS} {re.escape(ECHARTS_VERSION)}\b", code.replace("\\\n", " "))
    (plugins_dir,) = re.findall(r"GF_PATHS_PLUGINS=(\S+)", code)
    assert not plugins_dir.startswith("/var/lib/grafana")
    assert "--pluginsDir" in code and "ALLOW_LOADING_UNSIGNED_PLUGINS" not in code and "GF_INSTALL_PLUGINS" not in code
    assert code.rstrip().splitlines()[-1].strip() != "USER root" and "USER grafana" in code  # the image still runs as Grafana's own user


@pytest.mark.parametrize("path", TRACK_A, ids=lambda p: p.stem)
def test_a_track_a_dashboard_uses_only_core_panels_and_business_charts(path: Path):
    for panel in panels(load(path)):
        assert panel["type"] in CORE_PANELS | {ECHARTS}, (panel["title"], panel["type"])
        if panel["type"] == ECHARTS:
            assert panel["targets"] and all(t["datasource"]["uid"] in SQL_DATASOURCES and t["rawSql"] for t in panel["targets"]), panel["title"]
            assert panel["options"]["editorMode"] == "code" and panel["options"]["getOption"].strip(), panel["title"]


def test_the_garmin_pipeline_dashboard_names_its_functions_and_log_groups_exactly():
    document = load(GRAFANA_DIR / "dashboards-aws" / "aws-garmin.json")
    # `api` and `bucket` are the two ids AWS makes up: the HTTP API's and the raw bucket's random name.
    assert [v["name"] for v in document["templating"]["list"]] == ["name", "api", "bucket"]
    targets = [t for p in document["panels"] for t in p["targets"]]
    lambda_dimensions = {t["dimensions"]["FunctionName"] for t in targets if t.get("namespace") == "AWS/Lambda"}
    assert lambda_dimensions == {"$name-garmin-receiver", "$name-garmin-callback"}
    assert not [t for t in targets if "*" in json.dumps(t.get("dimensions", {}))], "an AWS dimension is a wildcard"
    groups = {g for t in targets for g in t.get("logGroupNames", [])}
    assert groups == {"/$name", "/aws/lambda/$name-garmin-receiver", "/aws/lambda/$name-garmin-callback"}
    assert {t["namespace"] for t in targets if "namespace" in t} == {
        "AWS/Lambda",
        "Telehealth/Garmin",
        "AWS/ApiGateway",
        "AWS/DynamoDB",
        "AWS/S3",
        "AWS/Scheduler",
    }
    # The bucket variable must not offer the account's other buckets (Terraform state, the ALB trust store).
    bucket = next(v for v in document["templating"]["list"] if v["name"] == "bucket")
    assert bucket["query"]["dimensionKey"] == "BucketName" and bucket["regex"] == "/garmin-raw/"
    table = {t["dimensions"]["TableName"] for t in targets if t.get("namespace") == "AWS/DynamoDB"}
    assert table == {"$name-garmin-link"}


def test_the_garmin_dashboard_reads_only_the_wearable_views():
    for where, datasource, sql in queries(load(GRAFANA_DIR / "dashboards" / "garmin.json")):
        assert datasource == "telemetry", where
        tables = set(re.findall(r"\b(?:FROM|JOIN)\s+(\w+)", sql, flags=re.IGNORECASE))
        tables -= set(re.findall(r"\bWITH\s+(\w+)\s+AS\b", sql, flags=re.IGNORECASE))  # a CTE is not a relation of the store
        assert tables and tables <= WEARABLE_VIEWS, (where, tables)


def test_the_forecast_page_keeps_its_address_and_reads_only_the_attributed_views_for_the_chosen_participant_and_time():
    document = load(INSIGHT_FILE)
    assert document["uid"] == "telehealth-insight" and document["title"] == "RHR 預測"
    assert not document.get("timepicker", {}).get("hidden")  # the number of days is the time picker's
    variables = {v["name"]: v for v in document["templating"]["list"]}
    assert not variables["participant"]["multi"] and not variables["participant"]["includeAll"]
    assert [(o["value"], o["text"]) for o in variables["reference"]["options"]] == [
        ("personal", "我自己最近的分佈（最多 28 天）"), ("population", "全體平均分佈")]
    shown = [p for p in document["panels"] if p["type"] != "row"]
    assert [p["type"] for p in shown].count(ECHARTS) == 5
    rows = {p["title"].split("（")[0].split("：")[0]: p for p in document["panels"] if p["type"] == "row"}
    assert set(rows) == {"預測紀錄", "背景"} and all(row["collapsed"] and row["panels"] for row in rows.values())
    page = shown + rows["預測紀錄"]["panels"]
    assert len(page) == 6
    for panel in page:
        for target in panel["targets"]:
            sql = target["rawSql"]
            tables = set(re.findall(r"\b(?:FROM|JOIN)\s+(?:LATERAL\s+)?(?!LATERAL\b)(\w+)\b(?!\s*\()", sql, flags=re.IGNORECASE))  # not a function
            tables -= set(re.findall(r"\b(\w+)\s+AS\s+\(", sql, flags=re.IGNORECASE))  # a CTE is not a relation of the store
            assert tables and tables <= {"risk_distribution_attributed", "wearable_summary_attributed"}, (panel["title"], tables)
            assert "participant_id IN (${participant:sqlstring})" in sql, panel["title"]
            if panel["id"] in (10, 11, 12, 13):  # the day is the 預測日 list's; the time range only sets how many days the heatmap draws
                assert "${origin:sqlstring}" in sql and "$__timeFilter(" not in sql, panel["title"]
            else:
                assert "$__timeFilter(" in sql or "$__timeFrom()" in sql, panel["title"]
            assert "model_version" not in sql, panel["title"]  # the page does not say which model it is
    # The panels' code reads a frame's columns by name, never by position, and keeps to the page's units.
    for panel in page:
        code = panel.get("options", {}).get("getOption", "")
        assert not re.search(r"\bfields\[|\.values\[|\bseries\[", code), panel["title"]
        assert not re.search(r"\bpp\b|百分點|示意", code), panel["title"]
    # The panels of the old daily context page are all still there in the collapsed row, with the queries they had.
    background = {p["id"] for p in rows["背景"]["panels"]}
    assert background == {1, 2, 4, 5, 6}


def test_the_fleet_dashboard_stays_inside_one_deployment():
    document = load(GRAFANA_DIR / "dashboards" / "fleet.json")
    assert [v["name"] for v in document["templating"]["list"]] == ["deployment", "time_basis", "metric", "min_interval"]
    for panel in document["panels"]:
        for target in panel.get("targets", []):
            assert "deployment_id = ${deployment:sqlstring}" in target["rawSql"], panel["title"]
            assert "FROM telemetry_point" in target["rawSql"] or "FROM device_event" in target["rawSql"], panel["title"]


def test_the_metrics_dashboard_filters_every_series_by_deployment_device_and_time_basis():
    document = load(GRAFANA_DIR / "dashboards" / "metrics.json")
    assert [v["name"] for v in document["templating"]["list"]] == ["deployment", "device", "time_basis", "min_interval"]
    series = [p for p in document["panels"] if p["type"] == "timeseries"]
    assert len(series) == 6
    for panel in series:
        (target,) = panel["targets"]
        sql = target["rawSql"]
        for filter_ in ("deployment_id = ${deployment:sqlstring}", "device_id = ${device:sqlstring}", "time_basis = ${time_basis:sqlstring}", "quality = 'valid'"):
            assert filter_ in sql, (panel["title"], filter_)
        assert panel["fieldConfig"]["defaults"]["custom"]["spanNulls"] is False


def alert_rules() -> list[dict]:
    return [rule for group in yaml.safe_load(ALERT_RULES.read_text(encoding="utf-8"))["groups"] for rule in group["rules"]]


def test_every_alert_rule_is_one_sql_query_and_a_threshold_on_it():
    rules = alert_rules()
    assert len({rule["uid"] for rule in rules}) == len(rules)
    for rule in rules:
        sql = [step for step in rule["data"] if step["datasourceUid"] != "__expr__"]
        expressions = {step["refId"]: step["model"] for step in rule["data"] if step["datasourceUid"] == "__expr__"}
        assert len(sql) == 1 and sql[0]["datasourceUid"] in SQL_DATASOURCES, rule["uid"]
        assert sql[0]["model"]["datasource"]["uid"] == sql[0]["datasourceUid"], rule["uid"]
        condition = expressions[rule["condition"]]
        assert condition["type"] == "threshold" and condition["expression"] == sql[0]["refId"], rule["uid"]
        assert rule["noDataState"] == "OK", rule["uid"]  # a store with nothing to compare is not an incident


@pytest.fixture(scope="module")
def reader_connections() -> Iterator[dict[str, psycopg.Connection]]:
    """Both freshly migrated stores, each open as the read-only role under the data source's uid."""
    with pytest.MonkeyPatch.context() as patch:
        telemetry, control = scratch_database("dash_t", None), scratch_database("dash_c", CONTROL_MIGRATIONS)
        urls = {"telemetry": next(telemetry), "control": next(control)}
        patch.setenv("TELEHEALTH_READER_PASSWORD", PASSWORD)
        connections: dict[str, psycopg.Connection] = {}
        try:
            assert main(["--database-url", urls["telemetry"], "--control-database-url", urls["control"], "migrate"]) == 0
            for uid, url in urls.items():
                connections[uid] = psycopg.connect(make_conninfo(url, user=READER_ROLE, password=PASSWORD), autocommit=True)
            yield connections
        finally:
            for connection in connections.values():
                connection.close()
            for generator in (telemetry, control):
                next(generator, None)


@pytest.mark.parametrize("path", TRACK_A, ids=lambda p: p.stem)
def test_every_panel_query_runs_as_the_read_only_role(path: Path, reader_connections: dict[str, psycopg.Connection]):
    for _where, datasource, sql in queries(load(path)):
        reader_connections[datasource].execute(as_postgres(sql)).fetchall()  # raises on a syntax error or a missing privilege


@pytest.mark.parametrize("rule", alert_rules(), ids=lambda rule: rule["uid"])
def test_every_alert_query_runs_as_the_read_only_role_and_names_what_its_alert_says(
    rule: dict, reader_connections: dict[str, psycopg.Connection]
):
    (step,) = [step for step in rule["data"] if step["datasourceUid"] != "__expr__"]
    cursor = reader_connections[step["datasourceUid"]].execute(step["model"]["rawSql"])
    columns = [column.name for column in cursor.description]
    cursor.fetchall()
    assert "value" in columns, rule["uid"]
    for text in rule["annotations"].values():
        for label in re.findall(r"\$labels\.(\w+)", text):
            assert label in columns, (rule["uid"], label)


@pytest.fixture(scope="module")
def wearable_reader() -> Iterator[psycopg.Connection]:
    """The telemetry store as the read-only role, holding one participant's Garmin data shaped like the real records."""
    with pytest.MonkeyPatch.context() as patch:
        telemetry, control = scratch_database("dash_w", None), scratch_database("dash_wc", CONTROL_MIGRATIONS)
        urls = (next(telemetry), next(control))
        patch.setenv("TELEHEALTH_READER_PASSWORD", PASSWORD)
        reader = None
        try:
            assert main(["--database-url", urls[0], "--control-database-url", urls[1], "migrate"]) == 0
            with psycopg.connect(urls[0], autocommit=True) as app:
                seed_wearable(app)
            reader = psycopg.connect(make_conninfo(urls[0], user=READER_ROLE, password=PASSWORD), autocommit=True)
            yield reader
        finally:
            if reader is not None:
                reader.close()
            for generator in (telemetry, control):
                next(generator, None)


def seed_wearable(app: psycopg.Connection) -> None:
    """One participant, one day: the field names are the ones the live store holds for each summary type."""
    day = datetime(2026, 12, 11, 16, tzinfo=UTC)  # a local day that starts at 00:00 UTC+8
    night = datetime(2026, 12, 12, 14, tzinfo=UTC)
    start = int(night.timestamp())
    app.execute("INSERT INTO wearable_link VALUES ('garmin', 'u1', 'p-1', 'dep-1', %s, NULL)", (day - timedelta(days=3),))
    sleep = {
        "calendarDate": "2026-12-13",
        "overallSleepScore": {"value": 71, "qualifierKey": "FAIR"},
        "sleepScores": {key: {"qualifierKey": "GOOD"} for key in (
            "totalDuration", "deepPercentage", "lightPercentage", "remPercentage", "awakeCount", "restlessness", "stress")},
        "unmeasurableSleepInSeconds": 600,
        "deepSleepDurationInSeconds": 3600,
        "lightSleepDurationInSeconds": 14400,
        "remSleepInSeconds": 5400,
        "awakeDurationInSeconds": 1200,
        "validation": "ENHANCED_FINAL",
        "sleepLevelsMap": {
            "deep": [{"startTimeInSeconds": start, "endTimeInSeconds": start + 3600}],
            "light": [{"startTimeInSeconds": start + 3600, "endTimeInSeconds": start + 7200}],
            "rem": [{"startTimeInSeconds": start + 7200, "endTimeInSeconds": start + 9000}],
            "awake": [{"startTimeInSeconds": start + 9000, "endTimeInSeconds": start + 9600}],
        },
        "timeOffsetSleepRespiration": {"60": 14.5, "120": 15.5, "180": 0},
        "timeOffsetSleepSpo2": {},
    }
    daily = {
        "calendarDate": "2026-12-12", "steps": 4000, "stepsGoal": 7500, "distanceInMeters": 3100.5, "activeKilocalories": 150,
        "bmrKilocalories": 1500, "minHeartRateInBeatsPerMinute": 50, "restingHeartRateInBeatsPerMinute": 55,
        "averageHeartRateInBeatsPerMinute": 70, "maxHeartRateInBeatsPerMinute": 120, "averageStressLevel": 30,
        "maxStressLevel": 80, "stressQualifier": "balanced", "restStressDurationInSeconds": 7200,
        "lowStressDurationInSeconds": 3600, "mediumStressDurationInSeconds": 1800, "highStressDurationInSeconds": 600,
        "bodyBatteryChargedValue": 50, "bodyBatteryDrainedValue": 60, "moderateIntensityDurationInSeconds": 0,
        "vigorousIntensityDurationInSeconds": 120,
    }
    summaries = (
        ("sleeps", night, 28800, "2026-12-13", sleep),
        ("dailies", day, 86400, "2026-12-12", daily),
        ("userMetrics", datetime(2026, 12, 12, tzinfo=UTC), 0, "2026-12-12", {"fitnessAge": 31, "enhanced": True}),
        ("moveIQActivities", night, 1200, "2026-12-13", {"activityType": "walking"}),
        ("activityDetails", night, 1200, "2026-12-13", {"samples": [{"latitudeInDegree": 25.0, "longitudeInDegree": 121.5}]}),
    )
    for summary_type, at, duration, calendar_date, record in summaries:
        app.execute(
            "INSERT INTO wearable_summary VALUES ('garmin', 'u1', %s, %s, '', %s, %s, %s, 'digest', %s)",
            (summary_type, at, duration, calendar_date, json.dumps(record), at + timedelta(hours=9)),
        )
    for offset, quality, error_code in ((0, "valid", None), (180, "invalid", "OFF_WRIST"), (360, "invalid", "LARGE_MOTION")):
        at = night + timedelta(seconds=offset)
        app.execute(
            "INSERT INTO wearable_sample (source, source_user_id, metric_id, sample_at, value, quality, error_code, summary_type,"
            " summary_start, summary_variant) VALUES ('garmin', 'u1', 'stress_level', %s, %s, %s, %s, 'stressDetails', %s, '')",
            (at, 30 if quality == "valid" else None, quality, error_code, day),
        )
    app.execute("INSERT INTO wearable_loaded_object (object_key) VALUES ('raw/garmin/user=u1/dailies/a.json')")
    app.execute(
        "INSERT INTO wearable_conflict (source, source_user_id, summary_type, start_time, variant, old_digest, old_received_at,"
        " new_digest, new_received_at, adopted) VALUES ('garmin', 'u1', 'dailies', %s, '', 'o', %s, 'n', %s, 'new')",
        (day, day, night),
    )


def rows_of(reader: psycopg.Connection, title: str) -> tuple[list[str], list[tuple]]:
    """What the named panel of the Garmin dashboard returns for the seeded participant."""
    (panel,) = [p for p in load(GRAFANA_DIR / "dashboards" / "garmin.json")["panels"] if p["title"] == title]
    cursor = reader.execute(as_postgres(panel["targets"][0]["rawSql"], participant="p-1"))
    return [column.name for column in cursor.description], cursor.fetchall()


def test_the_new_garmin_panels_find_their_values_in_records_shaped_like_the_live_ones(wearable_reader: psycopg.Connection):
    columns, rows = rows_of(wearable_reader, "每日摘要（dailies）")
    (daily,) = [dict(zip(columns, row, strict=True)) for row in rows]
    assert (daily["步數"], daily["靜息心率"], daily["BB 充電"], daily["劇烈強度 min"], daily["體適能年齡"]) == (4000, 55, 50, 2, 31)
    assert daily["壓力評等"] == "balanced" and daily["涵蓋 h"] == 24

    _, rows = rows_of(wearable_reader, "壓力讀值：有效與無法量測的原因")
    assert {row[1]: row[2] for row in rows} == {"VALID": 1, "OFF_WRIST": 1, "LARGE_MOTION": 1}

    # The test's time bucket is one minute, so each of the three readings is a bucket of its own.
    _, rows = rows_of(wearable_reader, "壓力讀值有效比例 (%)")
    assert [float(row[2]) for row in rows] == [100.0, 0.0, 0.0]

    # Four stage intervals as value codes 1 to 4 (deep, light, REM, awake) and a closing null at the end of the sleep.
    _, rows = rows_of(wearable_reader, "睡眠階段")
    assert [row[2] for row in rows] == [1, 2, 3, 4, None]

    _, rows = rows_of(wearable_reader, "睡眠中呼吸 (次/分)")
    assert [float(row[2]) for row in rows] == [14.5, 15.5]  # the 0 at offset 180 is not a breathing rate

    columns, rows = rows_of(wearable_reader, "睡眠評分細項")
    (score,) = [dict(zip(columns, row, strict=True)) for row in rows]
    assert (score["總分"], score["總評"], score["REM 比例"], float(score["無法量測 h"])) == (71, "FAIR", "GOOD", pytest.approx(0.17, abs=0.01))

    _, rows = rows_of(wearable_reader, "Move IQ 自動偵測的活動")
    assert [(row[2], row[3]) for row in rows] == [("walking", 20)]

    _, rows = rows_of(wearable_reader, "Garmin 收件類型")
    assert {row[0] for row in rows} == {"activityDetails", "dailies", "moveIQActivities", "sleeps", "userMetrics"}

    _, rows = rows_of(wearable_reader, "Garmin loader 狀態")
    assert [(row[0], row[2]) for row in rows] == [(1, 1)]

    _, rows = rows_of(wearable_reader, "版本衝突（待人工檢查）")
    assert [row[1] for row in rows] == ["dailies"]


# ---------------------------------------------------------------------------------------------------------------------
# The page "RHR 預測": what its statements return for forecast rows placed by hand, and that it is what the panels' code reads.

TODAY = (datetime.now(UTC) + timedelta(hours=8)).date()  # the Taipei calendar day, which the statements call today
LONG_AGO = datetime(2020, 1, 1, tzinfo=UTC)
WINDOW = ((TODAY - timedelta(days=5)).isoformat() + "T00:00:00Z", (TODAY + timedelta(days=1)).isoformat() + "T00:00:00Z")
# The class probabilities, contributions and bpm are in percent and bpm as the panels draw them; the code that reads a frame
# gets Python's int for a whole number, float for a decimal, str for text and bool for a flag.
COLUMN_TYPES = {
    "bpm": int, "label": str, "pred": float, "ref": float, "factor": str, "contribution": float, "shift": float, "day": str,
    "prob": float, "origin": str, "picked": bool, "mean": float, "p10": int, "p90": int, "actual": float, "expected": float, "usual": float,
    "ref_key": str, "fallback": bool, "target": str,
}
# p-1 has forecasts from four days, the one two days ago without a personal reference; the actual RHR of the predicted day
# is known for two of the three days that have passed (a day without steps is not a day the watch was worn).
ORIGINS = [TODAY - timedelta(days=k) for k in (3, 2, 1, 0)]
ACTUAL_RHR = {ORIGINS[0] + timedelta(days=1): (64, 5000), ORIGINS[1] + timedelta(days=1): (66, 0), ORIGINS[2] + timedelta(days=1): (65, 5200)}


def seed_distribution(app: psycopg.Connection) -> dict[date, dict]:
    """Forecast distributions for three participants; returns p-1's rows as `distribution_row` made them, by origin day."""
    for user, participant in (("u1", "p-1"), ("u2", "p-2"), ("u3", "p-3")):
        app.execute("INSERT INTO wearable_link VALUES ('garmin', %s, %s, 'dep-1', %s, NULL)", (user, participant, LONG_AGO))
    made = {}
    for k, origin in enumerate(ORIGINS):
        baseline = 62.5 + 0.4 * k
        made[origin] = distribution_row(origin, baseline, baseline + (1.0, 2.0, 0.5, 3.3)[k], personal=k != 1)
        insert_distribution(app, made[origin])
    # An older run of another model for the latest day: the panels show the latest write of the day, once.
    insert_distribution(app, distribution_row(ORIGINS[-1], 60.0, 70.0), model_id="older")
    app.execute("UPDATE risk_distribution SET generated_at = now() - interval '1 day' WHERE model_id = 'older'")
    # Another participant with a forecast today, and one whose only forecast has no personal reference (too few days).
    insert_distribution(app, distribution_row(TODAY, 70.0, 75.0), user="u2")
    insert_distribution(app, distribution_row(TODAY, 61.0, 61.5, personal=False), user="u3")
    for day, (rhr, steps) in ACTUAL_RHR.items():
        app.execute(
            "INSERT INTO wearable_summary VALUES ('garmin', 'u1', 'dailies', %s, '', 86400, %s, %s, 'digest', %s)",
            (f"{day.isoformat()}T00:00:00Z", day, json.dumps({"restingHeartRateInBeatsPerMinute": rhr, "steps": steps}), f"{day.isoformat()}T12:00:00Z"),
        )
    return made


@pytest.fixture(scope="module")
def distribution_reader() -> Iterator[tuple[psycopg.Connection, dict[date, dict]]]:
    """The telemetry store as the read-only role, holding the forecast distributions of `seed_distribution`."""
    with pytest.MonkeyPatch.context() as patch:
        telemetry, control = scratch_database("dash_d", None), scratch_database("dash_dc", CONTROL_MIGRATIONS)
        urls = (next(telemetry), next(control))
        patch.setenv("TELEHEALTH_READER_PASSWORD", PASSWORD)
        reader = None
        try:
            assert main(["--database-url", urls[0], "--control-database-url", urls[1], "migrate"]) == 0
            with psycopg.connect(urls[0], autocommit=True) as app:
                made = seed_distribution(app)
            reader = psycopg.connect(make_conninfo(urls[0], user=READER_ROLE, password=PASSWORD), autocommit=True)
            yield reader, made
        finally:
            if reader is not None:
                reader.close()
            for generator in (telemetry, control):
                next(generator, None)


def page_panels() -> dict[int, dict]:
    """The panels of the page with queries, by id: the five charts and the table inside the collapsed row."""
    return {p["id"]: p for p in panels(load(INSIGHT_FILE)) if p["type"] in {ECHARTS, "table"} and p["id"] >= 10}


def frames(reader: psycopg.Connection, panel_id: int, window: tuple[str, str] | None = WINDOW, **values: str) -> dict[str, tuple[list[str], list[tuple]]]:
    """What each query of the panel returns, by refId, as (column names, rows)."""
    found = {}
    for target in page_panels()[panel_id]["targets"]:
        cursor = reader.execute(as_postgres(target["rawSql"], window, **{"participant": "p-1", "reference": "personal", "origin": TODAY.isoformat(), **values}))
        found[target["refId"]] = ([column.name for column in cursor.description], cursor.fetchall())
    return found


def columns_read_by(panel: dict) -> dict[str, set[str]]:
    """The columns the panel's JavaScript reads from each frame, by refId: `col(frame, 'name')`, and the summary's `one('name')`."""
    code = panel["options"]["getOption"]
    frame_of = dict(re.findall(r"\b(\w+) = frame\('(\w+)'\)", code))
    read: dict[str, set[str]] = {}
    for variable, name in re.findall(r"\bcol\((\w+), '(\w+)'\)", code):
        read.setdefault(frame_of[variable], set()).add(name)
    if re.search(r"\bsummary\(\)", code):
        read.setdefault("S", set()).update(re.findall(r"\bone\('(\w+)'\)", code))
    return read


def test_every_frame_has_the_columns_the_panel_code_reads_and_of_the_kind_it_reads(distribution_reader):
    reader, _ = distribution_reader
    for panel_id, panel in page_panels().items():
        if panel["type"] != ECHARTS:
            continue
        read = columns_read_by(panel)
        assert read.keys() == {t["refId"] for t in panel["targets"]}, panel["title"]
        for ref_id, (columns, rows) in frames(reader, panel_id).items():
            assert set(columns) == read[ref_id] and len(columns) == len(set(columns)), (panel["title"], ref_id, columns)
            assert rows, (panel["title"], ref_id)
            for position, name in enumerate(columns):
                kinds = {type(row[position]) for row in rows} - {type(None)}
                assert kinds == {COLUMN_TYPES[name]}, (panel["title"], ref_id, name, kinds)


def test_the_forecast_panels_name_the_day_they_predict_not_tomorrow(distribution_reader):
    """The task runs at 07:00 in Taipei, so the newest forecast can be for today: every panel shows origin_date + 1."""
    reader, made = distribution_reader
    for panel_id in (11, 12, 13):
        columns, rows = frames(reader, panel_id)["S"]
        (row,) = [dict(zip(columns, r, strict=True)) for r in rows]
        assert row["target"] == (TODAY + timedelta(days=1)).isoformat(), panel_id


def test_the_cards_say_what_the_usual_and_tomorrows_expected_rhr_are_and_when_the_personal_reference_is_missing(distribution_reader):
    reader, made = distribution_reader
    latest = made[TODAY]
    columns, rows = frames(reader, 10)["S"]
    (row,) = [dict(zip(columns, r, strict=True)) for r in rows]  # one row: the latest write of the latest day, of p-1 only
    assert row == {
        "expected": pytest.approx(latest["expected_rhr"]), "usual": pytest.approx(latest["expected_reference"]["personal"]),
        "p10": latest["p10_rhr"], "p90": latest["p90_rhr"], "ref_key": "personal", "fallback": False,
    }
    columns, rows = frames(reader, 10, reference="population")["S"]
    (row,) = [dict(zip(columns, r, strict=True)) for r in rows]
    assert (row["ref_key"], row["fallback"], row["usual"]) == ("population", False, pytest.approx(latest["expected_reference"]["population"]))
    # A participant whose forecast has no personal reference gets the population's, and the card is told to say so.
    columns, rows = frames(reader, 10, participant="p-3")["S"]
    (row,) = [dict(zip(columns, r, strict=True)) for r in rows]
    assert (row["ref_key"], row["fallback"]) == ("population", True)
    assert frames(reader, 10, participant="nobody")["S"][1] == []


def test_the_tomorrow_panel_gives_twenty_classes_in_absolute_bpm_with_the_pushes_adding_up_to_the_difference(distribution_reader):
    reader, made = distribution_reader
    latest = made[TODAY]
    offset = latest["rhr_offset"]
    found = frames(reader, 12)
    columns, rows = found["A"]
    classes = [dict(zip(columns, r, strict=True)) for r in rows]
    assert [c["bpm"] for c in classes] == list(range(offset - 10, offset + 10))
    assert [c["label"] for c in classes] == [f"\u2264{offset - 10}", *map(str, range(offset - 9, offset + 9)), f"\u2265{offset + 9}"]
    assert [c["pred"] for c in classes] == pytest.approx([100 * p for p in latest["probabilities"]])
    assert [c["ref"] for c in classes] == pytest.approx([100 * p for p in latest["references"]["personal"]])
    assert sum(c["pred"] for c in classes) == pytest.approx(100) and sum(c["ref"] for c in classes) == pytest.approx(100)
    # Every group pushes every class: 7 x 20 values, and per class they sum to the forecast minus the reference.
    columns, rows = found["B"]
    pushes = [dict(zip(columns, r, strict=True)) for r in rows]
    assert len(pushes) == len(FACTOR_GROUPS) * 20 and {p["factor"] for p in pushes} == set(FACTOR_GROUPS)
    for c in classes:
        assert sum(p["contribution"] for p in pushes if p["bpm"] == c["bpm"]) == pytest.approx(c["pred"] - c["ref"], abs=1e-9)
    # The reference the reader chooses changes the reference and the pushes, not the forecast.
    population = {name: rows for name, (_, rows) in frames(reader, 12, reference="population").items()}
    assert [r[2] for r in population["A"]] == [c["pred"] for c in classes]
    assert [r[3] for r in population["A"]] == pytest.approx([100 * p for p in latest["references"]["population"]])


def test_the_factor_panel_gives_each_groups_push_in_bpm_and_they_add_up_to_tomorrow_minus_usual(distribution_reader):
    reader, made = distribution_reader
    latest = made[TODAY]
    found = frames(reader, 13)
    shifts = {factor: shift for factor, shift in found["C"][1]}
    assert shifts == pytest.approx(latest["expected_shift"]["personal"])
    ((expected, usual),) = [(r[0], r[1]) for r in found["S"][1]]
    assert sum(shifts.values()) == pytest.approx(expected - usual, abs=1e-9)
    shifts = dict(frames(reader, 13, reference="population")["C"][1])
    assert shifts == pytest.approx(latest["expected_shift"]["population"])


def test_the_heatmap_panel_has_one_column_per_forecast_day_with_the_actual_rhr_of_the_predicted_day(distribution_reader):
    reader, made = distribution_reader
    found = frames(reader, 14)
    columns, rows = found["L"]
    days = [dict(zip(columns, r, strict=True)) for r in rows]
    predicted = [origin + timedelta(days=1) for origin in ORIGINS]
    assert [d["day"] for d in days] == [day.isoformat() for day in predicted]  # the predicted day; the latest write once
    assert [d["label"] for d in days] == [day.strftime("%m/%d") for day in predicted]  # a date, never today or tomorrow
    assert [d["origin"] for d in days] == [o.isoformat() for o in ORIGINS]
    assert [d["picked"] for d in days] == [False, False, False, True]  # the newest day is the list's default
    assert [d["mean"] for d in days] == pytest.approx([made[o]["expected_rhr"] for o in ORIGINS])
    assert [(d["p10"], d["p90"]) for d in days] == [(made[o]["p10_rhr"], made[o]["p90_rhr"]) for o in ORIGINS]
    # The rule of 每日 RHR 與基準: a day without steps has no RHR, and tomorrow has none yet.
    assert [d["actual"] for d in days] == [64, None, 65, None]
    columns, rows = found["B"]
    cells = [dict(zip(columns, r, strict=True)) for r in rows]
    assert len(cells) == 4 * 20
    for origin in ORIGINS:
        mine = [c for c in cells if c["day"] == (origin + timedelta(days=1)).isoformat()]
        assert [c["bpm"] for c in mine] == list(range(made[origin]["rhr_offset"] - 10, made[origin]["rhr_offset"] + 10))
        assert [c["prob"] for c in mine] == pytest.approx([100 * p for p in made[origin]["probabilities"]])
    # The factor pushes of a cell: from the reader's reference, or the population's on the day with no personal one.
    columns, rows = found["F"]
    pushes = [dict(zip(columns, r, strict=True)) for r in rows]
    assert len(pushes) == 4 * 7 * 20
    for k, origin in enumerate(ORIGINS):
        reference = made[origin]["references"]["population" if k == 1 else "personal"]
        for i, bpm in enumerate(range(made[origin]["rhr_offset"] - 10, made[origin]["rhr_offset"] + 10)):
            total = sum(p["contribution"] for p in pushes if p["day"] == (origin + timedelta(days=1)).isoformat() and p["bpm"] == bpm)
            assert total == pytest.approx(100 * (made[origin]["probabilities"][i] - reference[i]), abs=1e-9)


def test_the_page_follows_the_time_range_and_never_shows_another_participants_forecast(distribution_reader):
    reader, _ = distribution_reader
    # The start of the Taipei day before today, the origin day of the second newest forecast, and the end of the window.
    last_two = ((TODAY - timedelta(days=2)).isoformat() + "T16:00:00Z", WINDOW[1])
    assert [r[0] for r in frames(reader, 14, last_two)["L"][1]] == [TODAY.isoformat(), (TODAY + timedelta(days=1)).isoformat()]
    assert len(frames(reader, 14, last_two)["B"][1]) == 2 * 20
    # The other participant's day is theirs alone: 75 is far from anything p-1's forecast says.
    columns, rows = frames(reader, 10, participant="p-2")["S"]
    assert dict(zip(columns, rows[0], strict=True))["expected"] == pytest.approx(75.0, abs=0.5)
    assert frames(reader, 10, origin="2000-01-01")["S"][1] == []  # a day with no forecast is an empty card, not an error


def test_the_record_table_lists_each_forecast_day_once_newest_first_without_the_model(distribution_reader):
    reader, made = distribution_reader
    columns, rows = frames(reader, 22)["A"]
    assert columns == ["預測的日期", "RHR 期望值（bpm）", "P10（bpm）", "P90（bpm）", "依據天數", "產生時間"]
    assert [r[0] for r in rows] == [(o + timedelta(days=1)).isoformat() for o in reversed(ORIGINS)]
    assert [r[1] for r in rows] == pytest.approx([round(made[o]["expected_rhr"], 1) for o in reversed(ORIGINS)])
    assert [r[4] for r in rows] == [28] * 4 and all(r[5] is not None for r in rows)


def test_the_forecast_day_list_names_the_predicted_days_newest_first_and_every_card_follows_the_pick(distribution_reader):
    reader, made = distribution_reader
    variable = next(v for v in load(INSIGHT_FILE)["templating"]["list"] if v["name"] == "origin")
    assert variable["label"] == "預測日" and not variable["multi"] and not variable["includeAll"]
    listed = lambda who: reader.execute(as_postgres(variable["query"]["rawSql"], participant=who)).fetchall()  # noqa: E731
    # The text is the predicted day, the value the day the forecast was made on; the first option is the default.
    assert listed("p-1") == [((o + timedelta(days=1)).isoformat(), o.isoformat()) for o in reversed(ORIGINS)]
    assert listed("nobody") == []
    # Picking an older day puts that day's forecast on every card and chart, not the newest.
    older = ORIGINS[0]
    for panel_id in (10, 11, 12, 13):
        columns, rows = frames(reader, panel_id, origin=older.isoformat())["S"]
        (row,) = [dict(zip(columns, r, strict=True)) for r in rows]
        assert row["expected"] == pytest.approx(made[older]["expected_rhr"]), panel_id
        if "target" in row:
            assert row["target"] == (older + timedelta(days=1)).isoformat(), panel_id
