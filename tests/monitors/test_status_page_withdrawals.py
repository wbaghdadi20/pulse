"""status_page_withdrawals: Postgres counts what left the public page for good, whoever
writes the row (docs/adr/0072)."""

from typing import Any

import pytest
from django.db import IntegrityError, transaction
from django.utils import timezone

from core.db import delete_at_once
from monitors import status_page
from monitors.models import Monitor, StatusPageWithdrawals
from tests.conftest import create_monitor, organization
from tests.teams.test_team_delete_race import while_the_first_holds


def counted() -> int:
    return sum(StatusPageWithdrawals.objects.values_list("total", flat=True))


def written(monitor: Monitor, **columns: Any) -> int:
    """How many withdrawals a bare UPDATE counts, as the previous release's or one
    typed at a psql prompt."""
    before = counted()
    Monitor.all_objects.filter(pk=monitor.pk).update(**columns)
    return counted() - before


@pytest.fixture
def shop(db) -> Monitor:
    return create_monitor(None, name="shop", is_public=True)


DELETED = {"deleted_at": timezone.now(), "purge_after": timezone.now()}
RESTORED = dict.fromkeys(DELETED)
PRIVATE: dict[str, Any] = {"is_public": False, "public_since": None}


@pytest.mark.parametrize(
    "columns",
    [PRIVATE, DELETED, {"name": "store"}],
    ids=["private", "deleted", "renamed"],
)
def test_what_leaves_the_page_is_counted(shop, columns):
    assert written(shop, **columns) == 1


def test_it_only_goes_up_when_the_monitor_comes_back(shop):
    assert written(shop, **PRIVATE) == 1
    assert written(shop, is_public=True, public_since=timezone.now()) == 0
    assert written(shop, **DELETED) == 1
    assert written(shop, **RESTORED) == 0
    assert counted() == 2


def test_a_public_row_removed_is_counted_and_one_deleted_before_is_not_again(shop):
    """v0.2.0 erases the row."""
    other = create_monitor(None, name="other", is_public=True)
    assert written(other, **DELETED) == 1

    delete_at_once(Monitor.all_objects.filter(pk=other.pk))
    assert counted() == 1
    delete_at_once(Monitor.all_objects.filter(pk=shop.pk))
    assert counted() == 2


@pytest.mark.parametrize(
    "columns",
    [
        {"url": "https://elsewhere.example/"},
        {"maintenance_until": timezone.now()},
        {"name": "shop"},
    ],
    ids=["url", "window", "same name"],
)
def test_what_stays_on_the_page_is_not_counted(shop, columns):
    assert written(shop, **columns) == 0


def test_nothing_about_a_private_monitor_is_counted(db):
    private = create_monitor(None, name="internal")

    assert written(private, name="internal-2") == 0
    assert written(private, **DELETED) == 0


def test_each_organization_counts_its_own(shop):
    assert written(shop, **PRIVATE) == 1

    with organization("globex"):
        assert counted() == 0
        theirs = create_monitor(None, name="theirs", is_public=True)
        assert written(theirs, **PRIVATE) == 1
    assert counted() == 1


def test_two_at_once_are_both_counted(committed):
    """The second waits for the first one's commit."""
    one = create_monitor(None, name="one", is_public=True)
    two = create_monitor(None, name="two", is_public=True)

    def in_acme() -> int:
        with committed:
            return written(two, **PRIVATE)

    while_the_first_holds(lambda: written(one, **PRIVATE), in_acme)

    assert counted() == 2


def test_a_withdrawal_rolled_back_is_not_counted(shop):
    with pytest.raises(RuntimeError), transaction.atomic():
        written(shop, **PRIVATE)
        raise RuntimeError
    assert counted() == 0


def test_an_organizations_deletion_is_counted(shop):
    status_page.forget_for_deletion()
    status_page.forget_for_deletion()

    assert counted() == 2


def test_there_is_one_row(shop):
    written(shop, **PRIVATE)

    with pytest.raises(IntegrityError, match="ck_status_page_withdrawals_one_row"):
        StatusPageWithdrawals.objects.create(id=2, total=1)
