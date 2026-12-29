"""Private run directories, immutable provenance records and the checks every run command makes before it starts."""
from __future__ import annotations

import hashlib
import json
import math
import os
import platform
import re
import subprocess
import sys
from datetime import UTC, datetime
from importlib import metadata
from pathlib import Path

import numpy as np

STATUSES = ("complete", "failed", "withheld")
_RUN_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}")


def ensure_private(path: Path, root: Path) -> Path:
    """Resolve ``path`` and require it to lie inside ``root`` with no symlink component below the root."""
    root = root.resolve()
    candidate = Path(path)
    resolved = candidate.resolve()
    if resolved != root and root not in resolved.parents:
        raise ValueError("Restricted output must stay in the experiment .private tree")
    probe = candidate if candidate.is_absolute() else Path.cwd() / candidate
    for part in [probe, *probe.parents]:
        if part.is_symlink():
            raise ValueError("Symlink components are not allowed in restricted output paths")
        if part.resolve() == root:
            break
    return resolved


def new_run_directory(run_id: str, root: Path) -> Path:
    """Exclusively create ``<root>/runs/<run_id>``; an existing run is never reused."""
    if not _RUN_ID.fullmatch(run_id):
        raise ValueError("run_id must be a short file-safe token")
    os.umask(0o077)
    root = Path(root)
    runs = ensure_private(root / "runs", root)
    runs.mkdir(parents=True, exist_ok=True, mode=0o700)
    os.chmod(runs, 0o700)
    destination = ensure_private(runs / run_id, root)
    destination.mkdir(mode=0o700)  # FileExistsError on reuse
    return destination


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with Path(path).open("rb") as stream:
        for chunk in iter(lambda: stream.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def source_hashes(package_dir: Path) -> dict:
    """SHA-256 of every module and of PROTOCOL.md, so a run records the exact frozen protocol it used."""
    paths = [*sorted(package_dir.glob("*.py")), package_dir / "PROTOCOL.md"]
    return {path.name: sha256_file(path) for path in paths if path.exists()}


def git_state(start: Path) -> dict:
    """Commit SHA and dirty flag of the enclosing checkout; unavailable is recorded, never invented."""
    def run(*args):
        return subprocess.run(["git", *args], cwd=start, capture_output=True, text=True, timeout=30, check=True)
    try:
        sha = run("rev-parse", "--verify", "HEAD").stdout.strip()
        dirty = bool(run("status", "--porcelain", "--", str(start)).stdout.strip())
        return {"commit": sha, "package_dirty": dirty}
    except (OSError, subprocess.SubprocessError):
        return {"commit": None, "package_dirty": None}


def package_versions() -> dict:
    versions = {"python": platform.python_version(), "platform": platform.platform()}
    for name in ("numpy", "pandas", "scipy", "scikit-learn"):
        try:
            versions[name] = metadata.version(name)
        except metadata.PackageNotFoundError:
            versions[name] = None
    return versions


def thread_environment() -> dict:
    names = ("OPENBLAS_NUM_THREADS", "OMP_NUM_THREADS", "MKL_NUM_THREADS", "NUMEXPR_NUM_THREADS")
    return {name: os.environ.get(name) for name in names}


def _write_exclusive(path: Path, payload: dict) -> None:
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)  # FileExistsError on overwrite
    with os.fdopen(fd, "w") as stream:
        json.dump(payload, stream, ensure_ascii=False, indent=2, allow_nan=False, default=str)


def start_run(run_dir: Path, details: dict, package_dir: Path) -> None:
    """Write the immutable start marker before any computation; ``package_dir`` is the experiment being run."""
    record = {"started_utc": datetime.now(UTC).isoformat(), "argv": list(sys.argv), "git": git_state(package_dir),
              "source_sha256": source_hashes(package_dir), "versions": package_versions(),
              "threads": thread_environment(), **details}
    _write_exclusive(run_dir / "run.json", record)


def finish_run(run_dir: Path, status: str, details: dict) -> None:
    """Write the immutable terminal manifest. Failures keep the exception type only."""
    if status not in STATUSES:
        raise ValueError(f"status must be one of {STATUSES}")
    record = {"finished_utc": datetime.now(UTC).isoformat(), "status": status, **details}
    _write_exclusive(run_dir / "manifest.json", record)


def write_private_json(run_dir: Path, name: str, payload: dict, root: Path) -> Path:
    """Exclusively write a JSON artifact inside a run directory under ``root``."""
    target = ensure_private(Path(run_dir) / name, root)
    _write_exclusive(target, payload)
    return target


EXTRA_PACKAGES = ("lightgbm", "shap", "joblib", "pyarrow", "statsmodels")


def require_complete_inputs(inputs_dir: Path) -> dict:
    """Refuse to run on inputs whose preparation did not finish (manifest status must be ``complete``)."""
    manifest = Path(inputs_dir) / "manifest.json"
    if not manifest.exists():
        raise FileNotFoundError("inputs manifest.json is missing; the extended inputs are not prepared")
    status = json.loads(manifest.read_text()).get("status")
    if status != "complete":
        raise RuntimeError(f"extended inputs are not complete (status={status})")
    return {"manifest_sha256": sha256_file(manifest)}


def versions() -> dict:
    out = {}
    for name in EXTRA_PACKAGES:
        try:
            out[name] = metadata.version(name)
        except metadata.PackageNotFoundError:
            out[name] = None
    return out


def clean(value):
    """JSON-safe copy: numpy scalars become Python numbers and non-finite floats become ``None`` (undefined metric)."""
    if isinstance(value, dict):
        return {str(k): clean(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [clean(v) for v in value]
    if isinstance(value, np.ndarray):
        return clean(value.tolist())
    if isinstance(value, np.generic):
        value = value.item()
    if isinstance(value, float) and not math.isfinite(value):
        return None
    return value
