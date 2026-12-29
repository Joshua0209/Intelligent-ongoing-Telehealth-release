"""deploy/garmin zips every telehealth_cloud/garmin_*.py into the Lambda functions and nothing else. The Lambda
runtime has the standard library and boto3: a module that imports anything more fails at cold start in AWS,
where no other test would notice."""

from __future__ import annotations

import ast
import sys
from pathlib import Path

import telehealth_cloud

PACKAGE = Path(telehealth_cloud.__file__).parent
RUNTIME = {"boto3", "botocore"}


def imported_modules(path: Path) -> set[str]:
    """Dotted names the module imports, resolved as far as the first name after `telehealth_cloud`."""
    names: set[str] = set()
    for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
        if isinstance(node, ast.Import):
            names.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            assert node.level == 0, f"{path.name}: relative imports break in the zipped package"
            if node.module == "telehealth_cloud":
                names.update(f"telehealth_cloud.{alias.name}" for alias in node.names)
            else:
                names.add(node.module or "")
    return names


def test_lambda_modules_import_only_the_runtime_and_each_other():
    modules = sorted(PACKAGE.glob("garmin_*.py"))
    packaged = {f"telehealth_cloud.{path.stem}" for path in modules}
    assert {"telehealth_cloud.garmin_receiver", "telehealth_cloud.garmin_callback"} <= packaged

    unavailable = {
        f"{path.name} imports {name}"
        for path in modules
        for name in imported_modules(path)
        if name.split(".")[0] not in sys.stdlib_module_names | RUNTIME and name not in packaged
    }

    assert unavailable == set()
