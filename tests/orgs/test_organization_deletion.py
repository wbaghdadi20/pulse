"""Deleting Acme: Alice the owner deletes it, Bob is an admin, Carol a member. It is
kept as it is until purge_after, and answers as an unknown slug from the deletion's
commit on (docs/adr/0061)."""

import logging
from datetime import timedelta

import pytest
from django.core.cache import cache
from django.utils.dateparse import parse_datetime

from accounts.models import User
from core.db import database_clock
from monitors import status_page
from monitors.models import Monitor
from notifications.models import Delivery, DeliveryStatus
from orgs import members
from orgs.models import DeleteReason, Membership, Organization
from tests.conftest import (
    client_with_key,
    create_api_key,
    create_monitor,
    delete_with_events,
    owner_problems,
)
from tests.notifications.conftest import notify, webhook
from tests.orgs.conftest import logged_in

pytestmark = pytest.mark.django_db

ROLE_NOT_ALLOWED = {
    "detail": "Your role does not allow this.",
    "code": "role_not_allowed",
}
KEY_NOT_ALLOWED = {"detail": "An API key cannot do this.", "code": "key_not_allowed"}
REAUTH_REQUIRED = {"detail": "Confirm your password.", "code": "reauth_required"}
NOT_FOUND = {"detail": "Not found."}


def delete(caller: Membership, minutes_since_login: int = 0):
    return logged_in(caller, minutes_since_login).delete("/")


def waiting_delivery() -> Delivery:
    general = webhook("General", "hooks.example.com")
    notify([general])
    return Delivery.objects.get(destination=general)


def deletion_of(org: Organization) -> tuple[object, ...]:
    org.refresh_from_db()
    return org.deleted_at, org.purge_after, org.deleted_by_id, org.delete_reason


def test_the_owner_deletes_it_and_is_told_until_when_it_can_be_restored(
    acme, alice, settings
):
    before = database_clock()

    response = delete(alice)

    assert response.status_code == 202
    body = response.json()
    acme.refresh_from_db()
    assert body == {
        "organization_id": str(acme.public_id),
        "slug": "acme",
        "name": acme.name,
        "deleted_at": body["deleted_at"],
        "purge_after": body["purge_after"],
    }
    deleted_at, purge_after = (
        parse_datetime(body["deleted_at"]),
        parse_datetime(body["purge_after"]),
    )
    assert (deleted_at, purge_after) == (acme.deleted_at, acme.purge_after)
    assert deleted_at is not None and purge_after is not None
    assert before <= deleted_at <= database_clock()
    assert purge_after - deleted_at == timedelta(days=settings.PULSE_GRACE_DAYS)
    assert (acme.deleted_by_id, acme.delete_reason) == (
        alice.user_id,
        DeleteReason.DELETED,
    )


def test_changing_the_grace_period_later_does_not_move_purge_after(
    acme, alice, settings
):
    settings.PULSE_GRACE_DAYS = 7
    assert delete(alice).status_code == 202
    kept = deletion_of(acme)
    assert acme.deleted_at is not None
    assert acme.purge_after == acme.deleted_at + timedelta(days=7)

    settings.PULSE_GRACE_DAYS = 30

    assert deletion_of(acme) == kept


@pytest.mark.parametrize("who", ["bob", "carol"])
def test_an_admin_or_a_member_may_not_delete_it(acme, alice, who, request):
    caller = request.getfixturevalue(who)

    response = delete(caller)

    assert (response.status_code, response.json()) == (403, ROLE_NOT_ALLOWED)
    assert deletion_of(acme) == (None, None, None, None)


def test_an_api_key_may_not_delete_it(acme, alice):
    _, secret = create_api_key("admin")

    response = client_with_key(secret).delete("/")

    assert (response.status_code, response.json()) == (403, KEY_NOT_ALLOWED)
    assert deletion_of(acme) == (None, None, None, None)


def test_the_owner_confirms_their_password_first(acme, alice):
    response = delete(alice, minutes_since_login=6)

    assert (response.status_code, response.json()) == (403, REAUTH_REQUIRED)
    assert deletion_of(acme) == (None, None, None, None)


def test_a_second_deletion_answers_as_an_unknown_slug(acme, alice):
    """The slug is still in this process's cache, as for a request that passed
    routing before the first deletion's commit."""
    alices = logged_in(alice)
    assert alices.delete("/").status_code == 202
    kept = deletion_of(acme)

    response = alices.delete("/")

    assert (response.status_code, response.json()) == (404, NOT_FOUND)
    assert deletion_of(acme) == kept


def test_everything_in_it_is_kept_as_it_was(acme, alice, bob, carol):
    monitor = create_monitor(alice)
    pending = waiting_delivery()

    assert delete(alice).status_code == 202

    assert set(
        Membership.objects.filter(organization=acme).values_list("pk", "role")
    ) == {
        (alice.pk, Membership.Role.OWNER),
        (bob.pk, Membership.Role.ADMIN),
        (carol.pk, Membership.Role.MEMBER),
    }
    assert Monitor.objects.filter(pk=monitor.pk).exists()
    assert Delivery.objects.get(pk=pending.pk).status == DeliveryStatus.PENDING
    assert owner_problems() == []


def test_its_status_page_is_gone_from_the_commit_on(
    acme, alice, anon, django_capture_on_commit_callbacks
):
    assert anon.get("/status").status_code == 200

    with django_capture_on_commit_callbacks(execute=True):
        delete(alice)

    assert cache.get(status_page.cache_key()) == status_page.GONE
    assert anon.get("/status").status_code == 404


def test_one_line_says_who_deleted_which_organization(acme, alice, caplog):
    with caplog.at_level(logging.INFO, logger="orgs.members"):
        delete(alice)

    [line] = [
        r for r in caplog.records if r.getMessage().startswith("organization_deleted")
    ]
    assert line.actor_id == alice.user_id
    assert line.organization_id == str(acme.public_id)
    assert line.organization == "acme"
    assert line.reason == "deleted"


def test_an_owner_whose_account_went_meanwhile_is_refused(acme, alice, monkeypatch):
    """The account deleted between the role's check and the deletion's write: the
    foreign key to it is checked at that statement, so the answer is a 403 and not
    a 500 at the commit."""
    require_again = members.require_again

    def account_gone(*args, **kwargs):
        fresh = require_again(*args, **kwargs)
        delete_with_events(User.objects.filter(pk=alice.user_id))
        return fresh

    monkeypatch.setattr(members, "require_again", account_gone)

    response = delete(alice)

    assert (response.status_code, response.json()) == (403, ROLE_NOT_ALLOWED)
