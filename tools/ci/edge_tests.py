"""Pick the edge tests a diff can affect by following imports.

A test is selected when it imports a changed module directly or through other
modules, or uses a fixture from a changed `conftest.py`. Whatever the import
graph cannot explain selects every test, so a wrong guess costs time, never
coverage:

- `pyproject.toml`, package `__init__.py`, deleted or unknown files;
- a changed source module that no test reaches (its change is unobserved).

Files that tests cannot depend on (`*.md`, `systemd/`) select nothing.
"""

from __future__ import annotations

import ast
from collections import defaultdict, deque
from collections.abc import Iterable
from pathlib import Path

from changes import Change

ALL = "ALL"

PACKAGE_DIRS = ("telehealth_edge", "tests")
TESTS_DIR = "tests"
CONFTEST = "tests.conftest"

# Data a module reads at runtime: a change to the data counts as a change to its reader.
DATA_READERS = {
    "scenarios/": "telehealth_edge.replay",
}
# Nothing under test reads these.
UNTESTED_PREFIXES = ("systemd/",)
UNTESTED_SUFFIXES = (".md",)


def module_name(rel_path: str) -> str:
    parts = Path(rel_path).with_suffix("").parts
    return ".".join(parts[:-1] if parts[-1] == "__init__" else parts)


def _python_files(root: Path) -> dict[str, Path]:
    found = {}
    for package in PACKAGE_DIRS:
        for path in sorted((root / package).rglob("*.py")):
            found[module_name(path.relative_to(root).as_posix())] = path
    return found


def _imports(tree: ast.AST, module: str, is_package: bool, known: set[str]) -> set[str]:
    package = module if is_package else module.rpartition(".")[0]
    found: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            found.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            parts = package.split(".") if package else []
            base = parts[: len(parts) - (node.level - 1)] if node.level else []
            target = ".".join(base + (node.module.split(".") if node.module else []))
            found.add(target)
            found.update(f"{target}.{alias.name}" for alias in node.names)
    return found & known


def _fixture_names(tree: ast.AST) -> tuple[set[str], bool]:
    """Fixture names defined in a module, and whether any of them is autouse."""
    names, autouse = set(), False
    for node in ast.walk(tree):
        if not isinstance(node, ast.FunctionDef):
            continue
        for decorator in node.decorator_list:
            call = decorator if isinstance(decorator, ast.Call) else None
            target = call.func if call else decorator
            decorator_name = target.attr if isinstance(target, ast.Attribute) else getattr(target, "id", None)
            if decorator_name == "fixture":
                names.add(node.name)
                autouse |= bool(call) and any(
                    kw.arg == "autouse" and isinstance(kw.value, ast.Constant) and kw.value.value is True
                    for kw in call.keywords
                )
    return names, autouse


def _argument_names(tree: ast.AST) -> set[str]:
    names: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef):
            args = node.args
            names.update(a.arg for a in [*args.posonlyargs, *args.args, *args.kwonlyargs])
    return names


def dependents(root: Path) -> dict[str, set[str]]:
    """Map every module to the modules that depend on it."""
    files = _python_files(root)
    known = set(files)
    trees = {name: ast.parse(path.read_text(encoding="utf-8")) for name, path in files.items()}

    reverse: dict[str, set[str]] = defaultdict(set)
    for name, tree in trees.items():
        is_package = files[name].name == "__init__.py"
        for imported in _imports(tree, name, is_package, known) - {name}:
            reverse[imported].add(name)

    if CONFTEST in trees:
        fixtures, autouse = _fixture_names(trees[CONFTEST])
        for name, tree in trees.items():
            is_test = name.startswith(f"{TESTS_DIR}.") and files[name].name.startswith("test_")
            if is_test and (autouse or fixtures & _argument_names(tree)):
                reverse[CONFTEST].add(name)
    return reverse


def _is_test(module: str, files: dict[str, Path]) -> bool:
    return module.startswith(f"{TESTS_DIR}.") and files[module].name.startswith("test_")


def select(changes: Iterable[Change], root: Path) -> str | list[str]:
    """Test files (relative to `root`) to run for changes under `root`, or `ALL`."""
    files = _python_files(root)
    reverse = dependents(root)
    selected: set[str] = set()

    for change in changes:
        path = change.path
        if path.endswith(UNTESTED_SUFFIXES) or path.startswith(UNTESTED_PREFIXES):
            continue

        reader = next((module for prefix, module in DATA_READERS.items() if path.startswith(prefix)), None)
        if reader:
            start = reader
        elif change.status == "D" or not path.endswith(".py") or Path(path).name == "__init__.py":
            return ALL
        else:
            start = module_name(path)
        if start not in files:
            return ALL

        reached = {start}
        queue = deque([start])
        while queue:
            for parent in reverse.get(queue.popleft(), ()):
                if parent not in reached:
                    reached.add(parent)
                    queue.append(parent)

        tests = {module for module in reached if _is_test(module, files)}
        if not tests and not start.startswith(f"{TESTS_DIR}."):
            return ALL
        selected |= tests

    return sorted(files[module].relative_to(root).as_posix() for module in selected)
