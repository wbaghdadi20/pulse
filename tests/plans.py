"""What a page of a list reads, from Postgres's own count. For committed rows,
vacuumed as autovacuum leaves them: Postgres costs an index alone by what is
vacuumed."""

from typing import Any

import pytest
from django.db import connection
from django.test.utils import CaptureQueriesContext
from rest_framework.request import Request
from rest_framework.test import APIRequestFactory
from rest_framework.views import APIView

from orgs.models import Membership
from orgs.policy import Actor, SecondFactor

LIMIT = 25  # not 20: Django's get() also says LIMIT 21
A_PAGE = LIMIT + 1
ANYONE = Actor(Membership.Role.MEMBER, {}, membership_id=1, factor=SecondFactor.PROVEN)


def most_rows_read(view: type[APIView], *ids: int, **query: Any) -> int:
    """The most rows one step of the statement that finds the page touched, those it
    dropped too. Past authentication: a test on committed rows has no account."""
    request = Request(APIRequestFactory().get("/", {"limit": LIMIT, **query}))
    with (
        pytest.MonkeyPatch.context() as patch,
        CaptureQueriesContext(connection) as captured,
    ):
        patch.setattr("monitors.views.current_actor", lambda request: ANYONE)
        view().get(request, *ids)  # type: ignore[attr-defined]
    (page,) = [
        q["sql"] for q in captured.captured_queries if f"LIMIT {A_PAGE}" in q["sql"]
    ]
    return _touched(_plan_of(page))


def _plan_of(statement: str) -> dict[str, Any]:
    with connection.cursor() as cursor:
        cursor.execute(f"EXPLAIN (ANALYZE, FORMAT JSON) {statement}")
        ((plan,),) = cursor.fetchall()
    top: dict[str, Any] = plan[0]["Plan"]
    return top


def _touched(node: dict[str, Any]) -> int:
    rows = node["Actual Rows"] + node.get("Rows Removed by Filter", 0)
    return int(
        max([rows * node["Actual Loops"], *map(_touched, node.get("Plans", []))])
    )
