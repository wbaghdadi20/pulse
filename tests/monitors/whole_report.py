"""The reliability report's three answers put together, every page of its lists."""

from collections.abc import Callable
from typing import Any

from rest_framework.test import APIClient

from monitors import services

type Read = Callable[..., tuple[int, list[dict[str, Any]]]]


def whole_report(**asked: Any) -> dict[str, Any]:
    return {
        **services.get_reliability(**asked),
        "teams": every_page(services.reliability_of_teams, **asked),
        "monitors": every_page(services.reliability_of_monitors, **asked),
    }


def every_page(read: Read, *, limit: int = 40, **asked: Any) -> list[dict[str, Any]]:
    found: list[dict[str, Any]] = []
    while True:
        count, page = read(limit, len(found), **asked)
        found += page
        if not page or len(found) >= count:
            assert len(found) == count
            return found


def whole_answer(
    client: APIClient, query: dict[str, Any] | None = None, **extra: Any
) -> dict[str, Any]:
    """Over HTTP, the first page of each list."""

    def get(path: str) -> dict[str, Any]:
        answer = client.get(path, query, **extra)
        assert answer.status_code == 200, answer.content
        found: dict[str, Any] = answer.json()
        return found

    return {
        **get("/reliability/"),
        "teams": get("/reliability/teams/")["results"],
        "monitors": get("/reliability/monitors/")["results"],
    }
