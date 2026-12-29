"""A miniature of track-a/edge: same package names, same kinds of dependencies."""

from __future__ import annotations

from pathlib import Path

import pytest

FILES = {
    "pyproject.toml": "",
    "README.md": "",
    "systemd/unit.service": "",
    "scenarios/walk.scenario": "",
    "telehealth_edge/__init__.py": "",
    "telehealth_edge/protocol.py": "X = 1\n",
    "telehealth_edge/config.py": "Y = 1\n",
    "telehealth_edge/clock.py": "",
    "telehealth_edge/store.py": "from .protocol import X\n",
    "telehealth_edge/ingest.py": "from .protocol import X\nfrom .store import X as _\nfrom .config import Y\n",
    "telehealth_edge/timeline.py": "from . import clock\nfrom .config import Y\n",
    "telehealth_edge/replay.py": "from .protocol import X\n",
    "telehealth_edge/cli.py": "def run():\n    from .replay import X\n    from .web.app import app\n",
    "telehealth_edge/web/__init__.py": "",
    "telehealth_edge/web/app.py": "from ..timeline import Y\nfrom ..store import X\n",
    "telehealth_edge/web/static/app.js": "",
    "tests/__init__.py": "",
    "tests/conftest.py": (
        "import pytest\n"
        "from telehealth_edge.store import X\n"
        "@pytest.fixture\n"
        "def store():\n    return X\n"
        "def helper():\n    return 1\n"
    ),
    "tests/test_protocol.py": "from telehealth_edge.protocol import X\n",
    "tests/test_config.py": "from telehealth_edge.config import Y\n",
    "tests/test_ingest.py": "from telehealth_edge.ingest import Y\nfrom .conftest import helper\n",
    "tests/test_store_fixture.py": "def test_it(store):\n    pass\n",
    "tests/test_timeline.py": "from telehealth_edge.timeline import Y\n",
    "tests/test_replay.py": "from telehealth_edge.replay import X\n",
    "tests/test_web.py": "from telehealth_edge.web.app import app\n",
}


@pytest.fixture
def edge_root(tmp_path: Path) -> Path:
    root = tmp_path / "track-a" / "edge"
    for name, text in FILES.items():
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
    return root
