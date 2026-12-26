"""Destinations changed on two connections at once: the first holds its transaction
open until the second waits on it, then commits, and the second judges what the
first committed. The rows are committed for the other connection to see them, so
there is no test transaction: the fixtures clean up."""

import threading
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import timedelta
from io import StringIO

import pytest
from cryptography.fernet import Fernet
from django.core.management import call_command
from django.db import connection, transaction
from django.utils import timezone
from rest_framework.test import APIClient

from accounts.models import MfaFactor, User
from core import encryption
from notifications import deliveries, services
from notifications import purge as destination_purge
from notifications import secrets as destination_secrets
from notifications.models import Destination
from orgs.models import Membership, OperatorEvent
from orgs.policy import Actor, SecondFactor
from orgs.purge import Gone, Outcome, Purged
from tests.conftest import (
    TenantClient,
    client_for,
    create_destination,
    delete_with_events,
    membership_of,
    token_for,
)
from tests.monitors.test_timeout_below_interval import wait_until_someone_waits_for_us
from tests.teams.test_team_delete_race import while_the_first_holds

EMAIL = "race-admin@example.com"
NAME_TAKEN = {"detail": 'A destination named "On-call" exists.'}
HOOK = {"name": "On-call", "type": "webhook", "url": "https://hooks.example.com/x"}


@dataclass(frozen=True)
class Admin:
    actor: Actor
    client: APIClient


@pytest.fixture
def admin(committed) -> Iterator[Admin]:
    user = User.objects.create_user(EMAIL)
    try:
        membership = membership_of(user, role=Membership.Role.ADMIN)
        yield Admin(Actor.of(membership, SecondFactor.PROVEN), client_for(user))
    finally:
        Membership.objects.filter(user=user).delete()
        delete_with_events(user)


def test_two_creates_with_one_name_one_wins(admin):
    answer = while_the_first_holds(
        lambda: services.create_destination(admin.actor, HOOK),
        lambda: admin.client.post("/destinations/", HOOK, format="json"),
    )

    assert (answer.status_code, answer.json()) == (409, NAME_TAKEN)


def test_restore_while_a_new_one_takes_the_name(admin):
    gone = create_destination("On-call", deleted=True)

    answer = while_the_first_holds(
        lambda: services.create_destination(admin.actor, HOOK),
        lambda: admin.client.post(f"/destinations/{gone.pk}/restore/"),
    )

    assert (answer.status_code, answer.json()) == (409, NAME_TAKEN)


def test_create_while_a_restore_takes_the_name(admin):
    gone = create_destination("On-call", deleted=True)

    answer = while_the_first_holds(
        lambda: services.restore_destination(admin.actor, gone.pk),
        lambda: admin.client.post("/destinations/", HOOK, format="json"),
    )

    assert (answer.status_code, answer.json()) == (409, NAME_TAKEN)


def test_change_after_a_concurrent_delete_is_404(admin):
    row = create_destination("On-call")

    answer = while_the_first_holds(
        lambda: services.delete_destination(admin.actor, row.pk),
        lambda: admin.client.patch(
            f"/destinations/{row.pk}/", {"name": "Pager"}, format="json"
        ),
    )

    assert answer.status_code == 404
    row.refresh_from_db()
    assert (row.name, row.deleted_at is not None) == ("On-call", True)


def test_a_second_delete_waits_and_finds_it_gone(admin):
    row = create_destination("On-call")

    answer = while_the_first_holds(
        lambda: services.delete_destination(admin.actor, row.pk),
        lambda: admin.client.delete(f"/destinations/{row.pk}/"),
    )

    assert answer.status_code == 404


def test_reencrypt_never_writes_back_the_url_a_change_replaced(admin, settings):
    # The admin's second factor is sealed with the suite's key, which this rotation
    # leaves out; the test acts through the service.
    MfaFactor.objects.filter(user__email=EMAIL).delete()
    old_key, new_key = Fernet.generate_key().decode(), Fernet.generate_key().decode()
    settings.PULSE_SECRETS_KEY = old_key
    row = create_destination("On-call", url="https://hooks.example.com/old")
    sealed = destination_secrets.credentials_of(row)
    assert sealed is not None
    secret = sealed["secret"]
    settings.PULSE_SECRETS_KEY, settings.PULSE_SECRETS_KEY_PREVIOUS = new_key, old_key
    failures: list[BaseException] = []

    def reencrypt() -> None:
        try:
            call_command("reencrypt_secrets", "--ran-by", "test", stdout=StringIO())
        except BaseException as exc:
            failures.append(exc)
        finally:
            connection.close()

    try:
        with transaction.atomic():
            services.change_destination(
                admin.actor,
                row.pk,
                {"url": "https://hooks.example.com/new"},
                recent_password=True,
            )
            thread = threading.Thread(target=reencrypt)
            thread.start()
            wait_until_someone_waits_for_us()
        thread.join(timeout=10)

        assert not thread.is_alive()
        assert failures == []
        row.refresh_from_db()
        assert row.key_id == encryption.key_id_of(new_key)
        assert destination_secrets.credentials_of(row) == {
            "url": "https://hooks.example.com/new",
            "secret": secret,
        }
    finally:
        delete_with_events(OperatorEvent.objects.filter(action="secrets.reencrypted"))


def test_switching_on_one_just_switched_off_needs_the_password(admin):
    row = create_destination("On-call")
    user = User.objects.get(email=EMAIL)
    stale = TenantClient()
    stale.credentials(
        HTTP_AUTHORIZATION="Bearer "
        + token_for(user, now=timezone.now() - timedelta(minutes=10))
    )

    answer = while_the_first_holds(
        lambda: services.change_destination(
            admin.actor, row.pk, {"status": "inactive"}, recent_password=False
        ),
        lambda: stale.patch(
            f"/destinations/{row.pk}/", {"status": "active"}, format="json"
        ),
    )

    assert answer.status_code == 403
    assert answer.json()["code"] == "reauth_required"
    row.refresh_from_db()
    assert row.status == "inactive"


# --- the purge (docs/adr/0059) ------------------------------------------------------


@pytest.fixture
def past_purge_after(admin) -> Destination:
    destination = create_destination(deleted=True)
    Destination.objects.filter(pk=destination.pk).update(
        purge_after=timezone.now() - timedelta(minutes=1)
    )
    return destination


def test_a_destination_a_delivery_worker_holds_is_skipped_then_purged(
    admin, committed, past_purge_after
):
    def hold() -> None:
        deliveries._destination_for_share(past_purge_after.pk)

    def purge_it() -> Outcome:
        with committed:
            return destination_purge.purge(past_purge_after.pk)

    assert while_the_first_holds(hold, purge_it, second_waits=False) == Gone()
    assert isinstance(destination_purge.purge(past_purge_after.pk), Purged)
