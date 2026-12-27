"""The newest-first keyset pages, on a table of the organization's: destinations, as
any table would do. Each paginator finds its page another way and gives the same."""

from functools import partial
from typing import Any

import pytest
from rest_framework.exceptions import ValidationError
from rest_framework.request import Request
from rest_framework.test import APIRequestFactory

from core.pagination import BeforeIdPagination, IdsFirstPagination
from notifications.models import Destination
from tests.conftest import create_destination

pytestmark = pytest.mark.django_db


@pytest.fixture(params=[BeforeIdPagination, IdsFirstPagination])
def paginator(request) -> BeforeIdPagination:
    made: BeforeIdPagination = request.param()
    return made


@pytest.fixture
def page(paginator):
    return partial(page_of, paginator)


def page_of(
    paginator: BeforeIdPagination, **query: Any
) -> tuple[list[int], str | None]:
    request = Request(APIRequestFactory().get("/t/acme/things/", query))
    rows = paginator.paginate_queryset(Destination.objects.all(), request)
    answer = paginator.get_paginated_response([row.pk for row in rows]).data
    return answer["results"], answer["next"]


def test_the_first_page_is_the_newest_and_next_names_its_last_row(page):
    ids = [create_destination(f"d{n}").pk for n in range(5)]

    results, next_link = page(limit=2)

    assert results == [ids[4], ids[3]]
    assert next_link == f"http://testserver/t/acme/things/?before={ids[3]}&limit=2"


def test_following_next_walks_every_row_once_even_while_rows_are_added(page):
    ids = [create_destination(f"d{n}").pk for n in range(5)]
    seen, _ = page(limit=2)

    newer = create_destination("added between pages").pk
    rest, next_link = page(limit=2, before=seen[-1])
    seen += rest
    last, end = page(limit=2, before=seen[-1])
    seen += last

    assert seen == list(reversed(ids))
    assert newer not in seen
    assert next_link is not None
    assert end is None


def test_the_last_page_has_no_next(page):
    create_destination("only")

    assert page()[1] is None


@pytest.mark.parametrize("before", ["0", "-1", "a", ""])
def test_a_before_that_is_not_an_id_is_refused(page, before):
    with pytest.raises(ValidationError) as refused:
        page(before=before)

    assert refused.value.detail == {
        "before": ["Must be the id of the last row seen, from `next`."]
    }


def test_the_limit_is_capped_at_100(paginator):
    request = Request(APIRequestFactory().get("/t/acme/things/", {"limit": 101}))
    paginator.paginate_queryset(Destination.objects.all(), request)

    assert paginator.limit == 100


def test_a_page_keeps_what_the_list_loads_and_leaves_out(
    paginator, django_assert_num_queries
):
    create_destination()
    request = Request(APIRequestFactory().get("/t/acme/things/"))
    listed = Destination.objects.defer("config").prefetch_related("deliveries")

    with django_assert_num_queries(2):
        (row,) = paginator.paginate_queryset(listed, request)
        assert list(row.deliveries.all()) == []

    assert row.get_deferred_fields() == {"config"}
