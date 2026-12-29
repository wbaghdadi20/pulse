"""Fails when an API operation of the last release is gone before its notice ran out
(docs/adr/0041): it must have been deprecated, with an `x-sunset` date, and that
date must have passed. While this version is below 1.0.0, an operation that was given
no sunset may go: it is printed as a warning (oasdiff reports it as a break).
Fails also, at any version, when a field or a parameter gets a sunset less than 90
days ahead. CI's compat job runs it:

    python .github/compat_removals.py <the last release's openapi.yaml> docs/openapi.yaml
"""

import re
import sys
from collections.abc import Iterator
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any

import yaml

METHODS = {"get", "put", "post", "delete", "options", "head", "patch", "trace"}
# A client calls the same URL whatever its parameters are named.
PARAMETER = re.compile(r"\{[^}]*\}")
MIN_NOTICE = timedelta(days=90)


def operations(schema: dict[str, Any]) -> dict[tuple[str, str], dict[str, Any]]:
    """By the path with its parameters' names left out, and the method."""
    return {
        (PARAMETER.sub("{}", path), method): {"path": path, **operation}
        for path, item in (schema.get("paths") or {}).items()
        for method, operation in item.items()
        if method in METHODS
    }


def is_beta(schema: dict[str, Any]) -> bool:
    return str(schema["info"]["version"]).startswith("0.")


def removed(
    base: dict[str, Any], head: dict[str, Any]
) -> Iterator[tuple[str, date | None]]:
    """Each operation that is gone, with the sunset the last release announced."""
    kept = operations(head)
    for (path, method), operation in sorted(operations(base).items()):
        if (path, method) not in kept:
            sunset = operation.get("x-sunset") if operation.get("deprecated") else None
            yield (
                f"{method.upper()} {operation['path']}",
                date.fromisoformat(str(sunset)) if sunset is not None else None,
            )


def too_early(base: dict[str, Any], head: dict[str, Any], today: date) -> list[str]:
    """One line per operation removed before its notice ran out."""
    problems = []
    for where, sunset in removed(base, head):
        if sunset is None and not is_beta(head):
            problems.append(
                f"{where} is removed, but the last release did not announce it: "
                "deprecate it with a sunset first"
            )
        elif sunset is not None and sunset > today:
            problems.append(f"{where} is removed before its sunset, {sunset}")
    return problems


def unannounced(base: dict[str, Any], head: dict[str, Any]) -> list[str]:
    """One line per operation a beta removes without notice."""
    if not is_beta(head):
        return []
    return [
        f"{where} is removed without notice, as a version below 1.0.0 may: "
        "the upgrade notes must say what a client does"
        for where, sunset in removed(base, head)
        if sunset is None
    ]


def sunsets(node: Any, where: str = "") -> Iterator[tuple[str, date]]:
    """Each deprecated field's and parameter's sunset, by its place in the schema. An
    operation's is left out: `core.deprecation` counts it from the deprecation."""
    if isinstance(node, dict):
        if node.get("deprecated") and "x-sunset" in node and "responses" not in node:
            yield where, date.fromisoformat(str(node["x-sunset"]))
        inside = [(PARAMETER.sub("{}", str(key)), value) for key, value in node.items()]
    elif isinstance(node, list):
        inside = [
            (f"{item['in']} {item['name']}", item)
            if isinstance(item, dict) and item.keys() >= {"in", "name"}
            else (str(index), item)
            for index, item in enumerate(node)
        ]
    else:
        return
    for key, value in inside:
        yield from sunsets(value, f"{where}.{key}" if where else key)


def short_notices(base: dict[str, Any], head: dict[str, Any], today: date) -> list[str]:
    """One line per field or parameter whose sunset is new, or earlier than the one
    clients were given, and leaves them less than the promised notice."""
    given = dict(sunsets(base))
    earliest = today + MIN_NOTICE
    return [
        f"{where} has a new sunset, {sunset}: a sunset gives clients at least "
        f"{MIN_NOTICE.days} days, so {earliest} or later"
        for where, sunset in sunsets(head)
        if sunset < min(earliest, given.get(where, date.max))
    ]


def main(argv: list[str]) -> int:
    base_path, head_path = argv
    base = yaml.safe_load(Path(base_path).read_text())
    head = yaml.safe_load(Path(head_path).read_text())
    today = datetime.now(UTC).date()
    for removal in unannounced(base, head):
        print(f"::warning::{removal}")
    problems = too_early(base, head, today) + short_notices(base, head, today)
    for problem in problems:
        print(f"::error::{problem}")
    if not problems:
        print("No announced sunset was cut short.")
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
