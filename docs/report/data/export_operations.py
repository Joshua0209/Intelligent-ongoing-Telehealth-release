"""Export the production figures quoted in the report from the read-only Grafana data source.

Reads only the UNO / Raspberry Pi tables (telemetry and fleet state). ``query`` refuses the wearable, consent and
forecast tables, so the export never contains watch data.

    export TELEHEALTH_GRAFANA_USER=... TELEHEALTH_GRAFANA_PASSWORD=...
    python3 docs/report/data/export_operations.py            # writes operations.json next to this file

The operations.json next to this file is final. Grafana now reads a copy that ends at 2026-12-24 18:00 (UTC+8):
exporting again would lose the 590 samples received after that.
"""
from __future__ import annotations

import base64
import json
import os
import urllib.request
from datetime import UTC, datetime
from pathlib import Path

BASE = os.environ.get("TELEHEALTH_GRAFANA_URL", "https://d1q19r1x5wzgju.cloudfront.net")
OUT = Path(__file__).with_name("operations.json")
FORBIDDEN = ("wearable", "risk_", "insight_", "garmin", "consent", "participant")
START = datetime(2026, 12, 13, tzinfo=UTC)
END = datetime(2026, 12, 24, 18, tzinfo=UTC)
BUCKET_S = 300
LATE_S = 300
EXPECTED_PER_BUCKET = 60  # one sample every 5 s
RUNAWAY_PER_BUCKET = 120
INSTALLED = datetime(2026, 12, 14, 15, 50, tzinfo=UTC)  # both devices in regular use from here on
METRICS_PER_SAMPLE = 6
BURST_GAP_S = 20  # batches of one catch-up arrive about a second apart, live batches a minute apart


def query(sql: str, source: str = "telemetry") -> list[tuple]:
    """Run one read-only statement through Grafana and return its rows."""
    lowered = sql.lower()
    if not lowered.lstrip().startswith(("select", "with")) or any(word in lowered for word in FORBIDDEN):
        raise ValueError("only SELECT on UNO and Pi tables is allowed")
    token = base64.b64encode(f"{os.environ['TELEHEALTH_GRAFANA_USER']}:{os.environ['TELEHEALTH_GRAFANA_PASSWORD']}".encode())
    body = {"queries": [{"refId": "A", "datasource": {"uid": source}, "rawSql": sql, "format": "table", "rawQuery": True}],
            "from": "now-1h", "to": "now"}
    request = urllib.request.Request(f"{BASE}/api/ds/query", data=json.dumps(body).encode(),
                                     headers={"Content-Type": "application/json", "Authorization": f"Basic {token.decode()}"})
    with urllib.request.urlopen(request, timeout=60) as response:
        result = json.load(response)["results"]["A"]
    if result.get("error"):
        raise RuntimeError(result["error"])
    columns = result["frames"][0]["data"]["values"]
    return list(zip(*columns)) if columns else []


def buckets() -> dict[str, list[list[int]]]:
    """Per device: ``[bucket_epoch, samples, samples that reached the cloud at least 5 minutes late]``.

    Sample counts come from the 5-minute rollup by measurement time. A batch holds about one minute of samples, so
    its mean delay places its samples in one bucket.
    """
    rows: dict[str, dict[int, list[int]]] = {}
    for device, bucket, count in query(f"""
            select device_id, extract(epoch from bucket)::bigint, sum(n)::float8 from telemetry_5m
            where metric_id = 'temp_c' and bucket >= '{START:%Y-%m-%dT%H:%M:%SZ}' and bucket < '{END:%Y-%m-%dT%H:%M:%SZ}'
            group by 1, 2 order by 1, 2"""):
        rows.setdefault(device, {})[int(bucket)] = [int(count), 0]
    for device, bucket, points in query(f"""
            select device_id, (floor((extract(epoch from received_at) - latency_sum_s / latency_n) / {BUCKET_S}) * {BUCKET_S})::bigint,
                   sum(point_count)::float8 from ingest_batch
            where latency_n > 0 and latency_sum_s / latency_n >= {LATE_S} group by 1, 2 order by 1, 2"""):
        if int(bucket) in rows.get(device, {}):
            rows[device][int(bucket)][1] += int(points / METRICS_PER_SAMPLE)
    return {device: [[b, *values] for b, values in sorted(entries.items())] for device, entries in sorted(rows.items())}


def segments(entries: list[list[int]]) -> list[list]:
    """Merge neighbouring buckets of the same state: ``[start_epoch, end_epoch, state]``."""
    known = {bucket: (count, late) for bucket, count, late in entries}
    merged: list[list] = []
    for bucket in range(entries[0][0], entries[-1][0] + BUCKET_S, BUCKET_S):
        count, late = known.get(bucket, (0, 0))
        if count == 0:
            state = "none"
        elif count > RUNAWAY_PER_BUCKET:
            state = "runaway"
        elif late * 2 >= count:
            state = "late"
        else:
            state = "live"
        if merged and merged[-1][2] == state:
            merged[-1][1] = bucket + BUCKET_S
        else:
            merged.append([bucket, bucket + BUCKET_S, state])
    return merged


def completeness(entries: list[list[int]]) -> float:
    """Share of the samples expected since ``INSTALLED`` that exist in the cloud, extra samples not counted."""
    known = {bucket: count for bucket, count, _ in entries}
    span = range(int(INSTALLED.timestamp()), entries[-1][0] + BUCKET_S, BUCKET_S)
    return round(sum(min(known.get(bucket, 0), EXPECTED_PER_BUCKET) for bucket in span) / (EXPECTED_PER_BUCKET * len(span)), 4)


def percentile(device: str, share: float) -> float:
    return round(float(query(f"""
        select percentile_cont({share}) within group (order by latency_sum_s / nullif(latency_n, 0))
        from ingest_batch where device_id = '{device}'""")[0][0]), 1)


def summary(device: str, entries: list[list[int]]) -> dict:
    first, last, points, bad = query(f"""
        select extract(epoch from min(received_at))::float8, extract(epoch from max(received_at))::float8,
               sum(point_count)::float8, sum(invalid_count)::float8
        from ingest_batch where device_id = '{device}'""")[0]
    late_batches, late_points, worst = query(f"""
        select count(*)::float8, sum(point_count)::float8, max(latency_max_s)::float8 from ingest_batch
        where device_id = '{device}' and latency_sum_s / nullif(latency_n, 0) >= {LATE_S}""")[0]
    batches, quick = query(f"""
        select count(*)::float8, (count(*) filter (where latency_sum_s / nullif(latency_n, 0) < 60))::float8
        from ingest_batch where device_id = '{device}'""")[0]
    streams, missing, surplus = query(f"""
        select count(*)::float8, (count(*) filter (where sample_count < max_seq - min_seq + 1))::float8,
               coalesce(sum(sample_count - (max_seq - min_seq + 1)) filter (where sample_count > max_seq - min_seq + 1), 0)::float8
        from stream_watermark where device_id = '{device}'""")[0]
    failed_reads, before_sync = query(f"""
        select (coalesce(sum(n) filter (where quality = 'missing'), 0))::float8,
               (coalesce(sum(n) filter (where time_basis = 'cloud_received'), 0))::float8
        from telemetry_5m where device_id = '{device}' and metric_id = 'temp_c'""")[0]
    normal = sum(count for _, count, _ in entries if count <= RUNAWAY_PER_BUCKET)
    span = (entries[-1][0] - entries[0][0]) // BUCKET_S + 1
    return {
        "first_received_utc": datetime.fromtimestamp(first, UTC).isoformat(timespec="seconds"),
        "last_received_utc": datetime.fromtimestamp(last, UTC).isoformat(timespec="seconds"),
        "samples": int(points / METRICS_PER_SAMPLE), "metric_rows": int(points), "invalid_or_missing_rows": int(bad),
        "samples_in_normal_buckets": normal, "samples_in_runaway_buckets": sum(c for _, c, _ in entries) - normal,
        "buckets_with_data": len(entries), "buckets_in_span": span, "completeness_since_installed": completeness(entries),
        "batches": int(batches), "share_of_batches_under_60s": round(quick / batches, 4),
        "latency_p50_s": percentile(device, 0.5), "latency_p95_s": percentile(device, 0.95),
        "late_batches": int(late_batches), "late_samples": int(late_points / METRICS_PER_SAMPLE),
        "worst_delay_h": round(worst / 3600, 2),
        "streams": int(streams), "streams_with_missing_seq": int(missing), "surplus_samples_with_a_reused_seq": int(surplus),
        "failed_dht22_reads": int(failed_reads), "samples_stored_before_clock_sync": int(before_sync),
        "events": {kind: int(n) for kind, n in query(
            f"select event_type, count(*)::float8 from device_event where device_id = '{device}' group by 1 order by 1")},
        "unclean_restarts_since_installed": int(query(
            f"select count(*)::float8 from device_event where device_id = '{device}' and event_type = 'collector_start' "
            f"and detail->>'previous_run' = 'unclean' and timeline_at >= '{INSTALLED:%Y-%m-%dT%H:%M:%SZ}'")[0][0]),
        "collector_starts": [int(at) for (at,) in query(
            f"select extract(epoch from timeline_at)::float8 from device_event "
            f"where device_id = '{device}' and event_type = 'collector_start' order by 1")],
    }


def catch_up(device: str, start: str, stop: str) -> dict:
    """Samples by measurement time (5-minute buckets) and by arrival time (one row per batch) around one outage."""
    collected = query(f"""
        select extract(epoch from bucket)::bigint, sum(n)::float8 from telemetry_5m
        where metric_id = 'temp_c' and device_id = '{device}' and bucket >= '{start}' and bucket < '{stop}'
        group by 1 order by 1""")
    received = query(f"""
        select extract(epoch from received_at)::float8, point_count::float8, latency_max_s::float8 from ingest_batch
        where device_id = '{device}' and received_at >= '{start}' and received_at < '{stop}' order by 1""")
    arrivals = [t for t, _, _ in received]
    resumed = max(range(1, len(arrivals)), key=lambda i: arrivals[i] - arrivals[i - 1])  # first batch after the longest silence
    end = next((i for i in range(resumed + 1, len(arrivals)) if arrivals[i] - arrivals[i - 1] > BURST_GAP_S), len(arrivals))
    return {"device": device, "start": start, "stop": stop,
            "offline": {"last_arrival": round(arrivals[resumed - 1]), "first_arrival": round(arrivals[resumed]),
                        "batches_caught_up": end - resumed,
                        "samples_caught_up": int(sum(n for _, n, _ in received[resumed:end]) / METRICS_PER_SAMPLE),
                        "seconds_to_catch_up": round(arrivals[end - 1] - arrivals[resumed])},
            "collected": [[int(t), int(n)] for t, n in collected],
            "received": [[int(t), int(n / METRICS_PER_SAMPLE), round(delay)] for t, n, delay in received]}


def main() -> None:
    per_device = buckets()
    result = {
        "exported_at_utc": datetime.now(UTC).isoformat(timespec="seconds"),
        "source": "production TimescaleDB through Grafana, tables telemetry_5m, ingest_batch, stream_watermark, device_event",
        "bucket_s": BUCKET_S, "installed_utc": INSTALLED.isoformat(),
        "devices": {device: {**summary(device, entries), "segments": segments(entries)} for device, entries in per_device.items()},
        "outage_2026_12_24": catch_up("uno-01", "2026-12-24T00:00:00Z", "2026-12-24T07:00:00Z"),
    }
    OUT.write_text(json.dumps(result, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
    print(f"wrote {OUT}")


if __name__ == "__main__":
    main()
