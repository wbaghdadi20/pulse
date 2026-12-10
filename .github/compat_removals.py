"""Fails when an API operation of the last release is gone before its notice ran out
(docs/adr/0041): it must have been deprecated, with an `x-sunset` date, and that
date must have passed. Whatever the version number: a new version line signals a
break, it never replaces the notice. CI's compat job runs it:

    python .github/compat_removals.py <the last release's openapi.yaml> docs/openapi.yaml
"""

import re
import sys
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any

import yaml

METHODS = {"get", "put", "post", "delete", "options", "head", "patch", "trace"}
# A client calls the same URL whatever its parameters are named.
PARAMETER = re.compile(r"\{[^}]*\}")


def operations(schema: dict[str, Any]) -> dict[tuple[str, str], dict[str, Any]]:
    """By the path with its parameters' names left out, and the method."""
    return {
        (PARAMETER.sub("{}", path), method): {"path": path, **operation}
        for path, item in (schema.get("paths") or {}).items()
        for method, operation in item.items()
        if method in METHODS
    }


def too_early(base: dict[str, Any], head: dict[str, Any], today: date) -> list[str]:
    """One line per operation removed before its notice ran out."""
    kept = operations(head)
    problems = []
    for (path, method), operation in sorted(operations(base).items()):
        if (path, method) in kept:
            continue
        sunset = operation.get("x-sunset")
        where = f"{method.upper()} {operation['path']}"
        if not operation.get("deprecated") or sunset is None:
            problems.append(
                f"{where} is removed, but the last release did not announce it: "
                "deprecate it with a sunset first"
            )
        elif date.fromisoformat(str(sunset)) > today:
            problems.append(f"{where} is removed before its sunset, {sunset}")
    return problems


def main(argv: list[str]) -> int:
    base_path, head_path = argv
    base = yaml.safe_load(Path(base_path).read_text())
    head = yaml.safe_load(Path(head_path).read_text())
    problems = too_early(base, head, datetime.now(UTC).date())
    for problem in problems:
        print(f"::error::{problem}")
    if not problems:
        print("No operation was removed before its notice ran out.")
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
