"""Entry points for the sensor-versus-station agreement study.

Run from the directory that holds the experiment packages (``track-b`` in this repository)::

    export OPENBLAS_NUM_THREADS=1 OMP_NUM_THREADS=1 MKL_NUM_THREADS=1 NUMEXPR_NUM_THREADS=1 PYTHONPATH=track-b
    export TELEHEALTH_READER_PASSWORD=...        # telehealth_reader, through an SSM port-forward
    python -m sensor_station_agreement.run fetch-sensor  --run-id sensor-001
    python -m sensor_station_agreement.run fetch-station --run-id station-001
    python -m sensor_station_agreement.run analyze --run-id analysis-001 \
        --sensor-run sensor-001 --station-run station-001
    python -m sensor_station_agreement.run publish --run-id analysis-001
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time
from collections.abc import Callable, Sequence
from datetime import date
from pathlib import Path

from rhr_common import runs

from . import report, sensor, station, study

PACKAGE_DIR = Path(__file__).resolve().parent
PRIVATE_ROOT = PACKAGE_DIR / ".private"
REPORTS_DIR = PACKAGE_DIR / "reports"
SENSOR_FILE = "sensor_5m.json"
STATION_DIR = "station"
PUBLISHED = ("summary.json", "REPORT.md")


def _run_path(run_id: str, root: Path) -> Path:
    return runs.ensure_private(root / "runs" / run_id, root)


def _start(run_dir: Path, details: dict) -> None:
    """The immutable start marker; it also pins the shared runtime module this package reuses."""
    runs.start_run(run_dir, {"runtime_sha256": runs.sha256_file(Path(runs.__file__)), **details}, PACKAGE_DIR)


def _guarded(run_dir: Path, work: Callable[[], dict]) -> Path:
    """Run ``work`` after the start marker; every outcome, an interrupt included, ends in a terminal manifest."""
    started = time.time()
    try:
        details = work()
    except BaseException as error:  # type only: messages can carry restricted values
        runs.finish_run(run_dir, "failed", {"exception_type": type(error).__name__})
        raise
    status = details.pop("status", "complete")
    runs.finish_run(run_dir, status, {"seconds": round(time.time() - started, 1), **details})
    return run_dir


def fetch_sensor(run_id: str, devices: Sequence[str], connect: Callable, root: Path = PRIVATE_ROOT) -> Path:
    start, end = study.sensor_window()
    run_dir = runs.new_run_directory(run_id, root)
    _start(run_dir, {"command": "fetch-sensor", "source": sensor.SOURCE_TABLE, "devices": list(devices),
                     "start_epoch": start, "end_epoch": end})

    def work() -> dict:
        with connect() as connection:
            rows = sensor.fetch_rows(connection, devices, start, end)
        path = runs.write_private_json(run_dir, SENSOR_FILE, sensor.snapshot_payload(rows, devices, start, end), root)
        return {"rows": len(rows), "output_sha256": {SENSOR_FILE: runs.sha256_file(path)}}

    return _guarded(run_dir, work)


def fetch_station(run_id: str, fetch: Callable[[str, date], dict] = station.fetch_report_day,
                  root: Path = PRIVATE_ROOT) -> Path:
    run_dir = runs.new_run_directory(run_id, root)
    _start(run_dir, {"command": "fetch-station", "stations": station.STATIONS,
                     "first_day": study.FIRST_DAY, "last_day": study.LAST_DAY})

    def work() -> dict:
        (run_dir / STATION_DIR).mkdir(mode=0o700)
        hashes = {}
        for station_id in station.STATIONS:
            for day in station.report_days(study.FIRST_DAY, study.LAST_DAY):
                payload = fetch(station_id, day)
                station.parse_report_day(payload, station_id, day)  # a malformed response fails the run, unsaved
                name = f"{STATION_DIR}/{station_id}_{day.isoformat()}.json"
                hashes[name] = runs.sha256_file(runs.write_private_json(run_dir, name, payload, root))
        return {"files": len(hashes), "output_sha256": hashes}

    return _guarded(run_dir, work)


def _verified_input(run_id: str, root: Path, command: str) -> Path:
    """A finished ``fetch-*`` run of the expected kind whose files still match the hashes in its manifest."""
    run_dir = _run_path(run_id, root)
    if json.loads((run_dir / "run.json").read_text())["command"] != command:
        raise ValueError(f"Run {run_id} is not a {command} run")
    manifest = json.loads((run_dir / "manifest.json").read_text())
    if manifest["status"] != "complete":
        raise ValueError(f"Input run {run_id} is not complete")
    for name, digest in manifest["output_sha256"].items():
        if runs.sha256_file(run_dir / name) != digest:
            raise ValueError(f"Input file {name} of run {run_id} changed after it was written")
    return run_dir


def _station_payloads(station_dir: Path) -> dict[str, dict[date, dict]]:
    return {sid: {day: json.loads((station_dir / f"{sid}_{day.isoformat()}.json").read_text())
                  for day in station.report_days(study.FIRST_DAY, study.LAST_DAY)}
            for sid in station.STATIONS}


def analyze(run_id: str, sensor_run: str, station_run: str, root: Path = PRIVATE_ROOT) -> Path:
    sensor_dir = _verified_input(sensor_run, root, "fetch-sensor")
    station_dir = _verified_input(station_run, root, "fetch-station")
    inputs = {name: runs.sha256_file(path) for name, path in
              [(f"{sensor_run}/{SENSOR_FILE}", sensor_dir / SENSOR_FILE),
               *((f"{station_run}/{p.name}", p) for p in sorted((station_dir / STATION_DIR).glob("*.json")))]}
    run_dir = runs.new_run_directory(run_id, root)
    _start(run_dir, {"command": "analyze", "sensor_run": sensor_run, "station_run": station_run,
                     "protocol_version": study.PROTOCOL_VERSION, "input_sha256": inputs})

    def work() -> dict:
        sensor_payload = json.loads((sensor_dir / SENSOR_FILE).read_text())
        private, public = study.analyze(sensor_payload, _station_payloads(station_dir / STATION_DIR))
        hashes = {name: runs.sha256_file(runs.write_private_json(run_dir, name, payload, root))
                  for name, payload in (("analysis.json", private), ("public_summary.json", public))}
        return {"status": public["status"], "primary_cells_released": public["primary_cells_released"],
                "output_sha256": hashes}

    return _guarded(run_dir, work)


def publish(run_id: str, root: Path = PRIVATE_ROOT, reports_dir: Path = REPORTS_DIR) -> Path:
    """Copy a finished run's gated summary into the tracked ``reports/``; never overwrites."""
    run_dir = _run_path(run_id, root)
    manifest = json.loads((run_dir / "manifest.json").read_text())
    summary_path = run_dir / "public_summary.json"
    if manifest["status"] != "complete" or runs.sha256_file(summary_path) != manifest["output_sha256"]["public_summary.json"]:
        raise ValueError("Run is not complete or its summary changed after the run")
    summary = json.loads(summary_path.read_text())
    report.assert_publishable(summary)
    if any((reports_dir / name).exists() for name in PUBLISHED):
        raise FileExistsError("reports/ already holds a published summary; publish to a new location")
    reports_dir.mkdir(exist_ok=True)
    texts = (json.dumps(summary, ensure_ascii=False, indent=2, allow_nan=False) + "\n", report.render(summary))
    for name, text in zip(PUBLISHED, texts):
        with (reports_dir / name).open("x", encoding="utf-8") as stream:
            stream.write(text)
    return reports_dir


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="command", required=True)
    for name in ("fetch-sensor", "fetch-station", "analyze", "publish"):
        item = sub.add_parser(name)
        item.add_argument("--run-id", required=True)
        if name == "fetch-sensor":
            item.add_argument("--host", default="127.0.0.1")
            item.add_argument("--port", type=int, default=15432)
            item.add_argument("--dbname", default="telehealth")
            item.add_argument("--user", default="telehealth_reader")
        if name == "analyze":
            item.add_argument("--sensor-run", required=True)
            item.add_argument("--station-run", required=True)
    args = parser.parse_args(argv)
    if args.command == "fetch-sensor":
        # Taken out of the environment so the git subprocesses the run marker starts never see it.
        password = os.environ.pop(sensor.READER_PASSWORD_ENV, "")
        if not password:
            parser.error(f"set {sensor.READER_PASSWORD_ENV} to the telehealth_reader password")
        result = fetch_sensor(args.run_id, study.DEVICES,
                              lambda: sensor.connect(args.host, args.port, args.dbname, args.user, password))
    elif args.command == "fetch-station":
        result = fetch_station(args.run_id)
    elif args.command == "analyze":
        result = analyze(args.run_id, args.sensor_run, args.station_run)
    else:
        result = publish(args.run_id)
    manifest = result / "manifest.json"
    print(json.dumps({"path": str(result.relative_to(PACKAGE_DIR)),
                      "status": json.loads(manifest.read_text())["status"] if manifest.exists() else "published"}))
    return 0


if __name__ == "__main__":
    sys.exit(main())
