"""notifications decides where alerts go and never reaches into monitors: a monitor
change cannot break delivery, nor delivery a check."""

import ast
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2] / "notifications"


def imported_modules(path: Path) -> set[str]:
    names: set[str] = set()
    for node in ast.walk(ast.parse(path.read_text())):
        if isinstance(node, ast.Import):
            names.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module and node.level == 0:
            names.add(node.module)
    return names


def test_no_module_of_notifications_imports_monitors():
    modules = sorted(ROOT.rglob("*.py"))

    assert modules
    for path in modules:
        assert not {
            name for name in imported_modules(path) if name.split(".")[0] == "monitors"
        }, path
