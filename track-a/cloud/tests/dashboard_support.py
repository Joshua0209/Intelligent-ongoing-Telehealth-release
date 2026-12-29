"""What the dashboard tests share: reading a dashboard file, listing the SQL it runs, and filling in by hand what Grafana
fills in before a statement reaches PostgreSQL (its time macros and template variables)."""

from __future__ import annotations

import json
import math
import re
from collections.abc import Iterator, Sequence
from datetime import date
from pathlib import Path

GRAFANA_DIR = Path(__file__).resolve().parent.parent / "grafana"
# What a template variable becomes when a test does not say: a value no row has, and a period that runs.
DEFAULT_VALUES = {"back": "1", "period": "1 day", "origin": "2000-01-01"}
LAST_DAY = ("(now() - interval '1 day')", "now()")


def load(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


def walk(node: object) -> Iterator[dict]:
    """Every object in a dashboard document."""
    if isinstance(node, dict):
        yield node
        for value in node.values():
            yield from walk(value)
    elif isinstance(node, list):
        for value in node:
            yield from walk(value)


def panels(document: dict) -> Iterator[dict]:
    """Every panel of a dashboard, the ones inside a collapsed row included."""
    for panel in document["panels"]:
        yield panel
        yield from panel.get("panels", [])


def queries(document: dict) -> list[tuple[str, str, str]]:
    """Every SQL statement a dashboard runs as (where, datasource uid, sql): panel targets, annotations and variables."""
    found = []
    for panel in panels(document):
        for target in panel.get("targets", []):
            found.append((f"panel {panel['title']}", target["datasource"]["uid"], target["rawSql"]))
    for annotation in document["annotations"]["list"]:
        found.append((f"annotation {annotation['name']}", annotation["datasource"]["uid"], annotation["target"]["rawSql"]))
    for variable in document["templating"]["list"]:
        if variable["type"] == "query":
            query = variable["query"]
            found.append((f"variable {variable['name']}", variable["datasource"]["uid"], query if isinstance(query, str) else query["rawSql"]))
    return found


def as_postgres(
    sql: str,
    window: tuple[str, str] | None = None,
    *,
    interval_ms: int = 60_000,
    **values: str | Sequence[str],
) -> str:
    """The statement with Grafana's macros and variables filled in by hand.

    `window` is the dashboard's time range as two timestamps. Without one, `$__timeFilter` is always true and
    `$__timeFrom()` and `$__timeTo()` are the last day. A variable with no value given is 'x' (a list is the
    comma-separated quoted values, as Grafana writes a multi-value variable in `:sqlstring`)."""
    start, end = (f"'{window[0]}'", f"'{window[1]}'") if window else LAST_DAY
    sql = re.sub(r"\$__timeFilter\(([^)]*)\)", (lambda m: f"{m.group(1)} BETWEEN {start} AND {end}") if window else "true", sql)
    sql = sql.replace("$__timeFrom()", start).replace("$__timeTo()", end)
    sql = re.sub(r"\$__timeGroupAlias\((\w+(?:\.\w+)?),[^)]*\)", r"date_trunc('minute', \1) AS time", sql)
    sql = sql.replace("${__interval_ms}", str(interval_ms))

    def quoted(match: re.Match) -> str:
        value = values.get(match.group(1), DEFAULT_VALUES.get(match.group(1), "x"))
        return ",".join(f"'{item}'" for item in ([value] if isinstance(value, str) else value))

    sql = re.sub(r"\$\{(\w+):sqlstring\}", quoted, sql)
    assert "$" not in sql, sql
    return sql


# The factor groups of the distribution model, in the order the dashboard knows them, and how a made-up day's push is
# shared between them (a group's weight turns negative on every fifth class so that some bars of a tooltip point left).
FACTOR_GROUPS = ("today", "previous", "variability", "weekday", "sleep", "steps", "stress")
_SHARES = (0.45, 0.2, 0.1, 0.1, 0.05, 0.05)


def _normal_classes(offset: int, center: float, spread: float) -> list[float]:
    """20 class probabilities of a normal RHR around `center`: whole bpm from offset - 10 to offset + 9, the ends hold the tails."""

    def cdf(x: float) -> float:
        return 0.5 * (1 + math.erf((x - center) / (spread * math.sqrt(2))))

    edges = [offset - 10 + i + 0.5 for i in range(19)]
    cumulative = [0.0, *[cdf(e) for e in edges], 1.0]
    return [cumulative[i + 1] - cumulative[i] for i in range(20)]


def distribution_row(
    origin: date, baseline: float, center: float, *, personal: bool = True, features: dict | None = None
) -> dict[str, object]:
    """The columns of a `risk_distribution` row for a made-up forecast made from `origin`, as Python values.

    The forecast is a normal distribution around `center` bpm; the population reference is wider and centred on the
    baseline, the personal one narrower. Contributions are shared between the seven groups so that they sum, class by
    class, to the forecast minus the reference, and the shifts are the contributions weighed by bpm: the numbers a
    writer would store, with the same shapes. `personal=False` is a participant without enough days for their own
    reference (the keys are there and null, as the engine writes them)."""
    offset = math.ceil(baseline)
    probabilities = _normal_classes(offset, center, 1.8)
    bpm = [offset + i - 10 for i in range(20)]
    references = {"population": _normal_classes(offset, baseline, 2.4), "personal": _normal_classes(offset, baseline - 0.3, 1.6) if personal else None}
    contributions: dict[str, dict | None] = {}
    expected_reference: dict[str, float | None] = {}
    expected_shift: dict[str, dict | None] = {}
    for key, reference in references.items():
        if reference is None:
            contributions[key] = expected_shift[key] = expected_reference[key] = None
            continue
        series = {group: [] for group in FACTOR_GROUPS}
        for i in range(20):
            gap = probabilities[i] - reference[i]
            parts = [gap * share * (-0.5 if (i + g) % 5 == 0 else 1.0) for g, share in enumerate(_SHARES)]
            for group, part in zip(FACTOR_GROUPS, [*parts, gap - sum(parts)], strict=True):
                series[group].append(part)
        contributions[key] = series
        expected_reference[key] = sum(p * b for p, b in zip(reference, bpm, strict=True))
        expected_shift[key] = {group: sum(c * b for c, b in zip(values, bpm, strict=True)) for group, values in series.items()}
    expected = sum(p * b for p, b in zip(probabilities, bpm, strict=True))
    running, p10, p90 = 0.0, None, None
    for p, b in zip(probabilities, bpm, strict=True):
        running += p
        p10 = b if p10 is None and running >= 0.1 else p10
        p90 = b if p90 is None and running >= 0.9 else p90
    return {
        "origin_date": origin, "baseline_bpm": baseline, "rhr_offset": offset, "probabilities": probabilities,
        "expected_rhr": expected, "p10_rhr": p10, "p90_rhr": p90, "references": references, "contributions": contributions,
        "expected_reference": expected_reference, "expected_shift": expected_shift, "personal_days": 28 if personal else None,
        "features": features or {},
    }


def insert_distribution(
    app, row: dict[str, object], *, user: str = "u1", start_time: object = None, model_id: str = "lgbm-d1", history_days: int = 28
) -> None:
    """Writes a `distribution_row` into `risk_distribution`. `start_time` is the start of the origin day's daily summary
    (the interval the attribution looks at); by default midnight UTC of the origin date, for a day long."""
    origin: date = row["origin_date"]  # type: ignore[assignment]
    start = start_time if start_time is not None else f"{origin.isoformat()}T00:00:00Z"
    app.execute(
        'INSERT INTO risk_distribution (source, source_user_id, origin_date, origin_start_time, origin_duration_s, baseline_bpm,'
        ' rhr_offset, probabilities, expected_rhr, p10_rhr, p90_rhr, "references", contributions, expected_reference,'
        " expected_shift, personal_days, features, model_id, model_version, feature_set, history_days, trained_history_days)"
        " VALUES ('garmin', %s, %s, %s, 86400, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, 'wave12', 'sg-v1', %s, 20)",
        (
            user, origin, start, row["baseline_bpm"], row["rhr_offset"], row["probabilities"], row["expected_rhr"],
            row["p10_rhr"], row["p90_rhr"], json.dumps(row["references"]), json.dumps(row["contributions"]),
            json.dumps(row["expected_reference"]), json.dumps(row["expected_shift"]), row["personal_days"],
            json.dumps(row["features"]), model_id, history_days,
        ),
    )
