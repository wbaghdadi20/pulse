"""The owner accepting while the operator drops or resends, and two resends at once,
need two connections, so what they write is committed: no test transaction here, and
the fixture cleans up. The organization's row lock decides who goes first."""

import threading
from collections.abc import Callable, Iterator

import pytest
from django.db import connection, transaction
from psycopg import sql

from accounts import services as accounts
from accounts.models import User
from orgs import onboarding
from orgs.errors import InvalidInvite, OrganizationClaimed
from orgs.models import Invite, Membership, OperatorEvent, Organization
from tests.conftest import handed, on_test_database
from tests.orgs.test_invite_race import waits_for_a_lock

SLUG = "race-onboarding"
OWNER = "race-owner@globex.test"
PASSWORD = "a long passphrase for the race tests"
OPERATOR: onboarding.Operator = {"operator": "Ops Dan", "ran_by": "dan"}


def clean_up() -> None:
    """Also after a run cut short halfway: a schema may already be gone."""
    for schema in Organization.objects.filter(slug=SLUG).values_list(
        "schema_name", flat=True
    ):
        with connection.cursor() as cursor:
            cursor.execute(
                sql.SQL("DROP SCHEMA IF EXISTS {} CASCADE")
                .format(sql.Identifier(schema))
                .as_string()
            )
            cursor.execute(
                "DELETE FROM public.schema_releases WHERE schema_name = %s", [schema]
            )
    Membership.objects.filter(organization__slug=SLUG).delete()
    Organization.objects.filter(slug=SLUG).delete()  # rows only: no schema left
    OperatorEvent.objects.filter(organization_slug=SLUG).delete()
    User.objects.filter(email=OWNER).delete()


@pytest.fixture
def at_once(django_db_setup, django_db_blocker, settings) -> Iterator[str]:
    """A committed organization nobody joined yet, and its owner token; deleted with
    its schema before (an interrupted run) and after."""
    settings.PULSE_SIGNUP_LOCK_TIMEOUT_MS = 30_000
    with django_db_blocker.unblock():
        assert on_test_database(), connection.settings_dict["NAME"]
        clean_up()
        try:
            made = onboarding.create_with_owner_invite("Race", SLUG, OWNER, **OPERATOR)
            yield handed(made.invite)
        finally:
            clean_up()


def outcome_of(work: Callable[[], object]) -> str:
    try:
        work()
    except InvalidInvite:
        return "not valid"
    except OrganizationClaimed:
        return "claimed"
    except Exception as exc:
        return f"{type(exc).__name__}: {exc}"
    return "done"


def in_a_thread(work: Callable[[], object]) -> tuple[threading.Thread, list[str]]:
    outcome: list[str] = []

    def run() -> None:
        try:
            outcome.append(outcome_of(work))
        finally:
            connection.close()

    thread = threading.Thread(target=run)
    thread.start()
    return thread, outcome


def second_waits_for_first(
    first: Callable[[], object], second: Callable[[], object]
) -> tuple[str, str]:
    """`first` in a transaction held open until `second`, on another connection,
    waits for its lock; then both outcomes."""
    with transaction.atomic():
        first_outcome = outcome_of(first)
        thread, outcome = in_a_thread(second)
        assert waits_for_a_lock(thread), "the second did not wait for the first"
    thread.join(30)
    assert not thread.is_alive()
    return first_outcome, outcome[0]


def accept(token: str) -> Callable[[], object]:
    return lambda: accounts.signup_by_invite(OWNER, PASSWORD, token)


def drop() -> object:
    return onboarding.drop_unclaimed(SLUG, confirm=True, **OPERATOR)


def resend() -> object:
    return onboarding.reissue_owner_invite(SLUG, **OPERATOR)


def test_an_accept_while_the_drop_holds_the_lock_finds_a_bad_token(at_once):
    """Not a 500: the organization row the accept waited for is gone."""
    assert second_waits_for_first(drop, accept(at_once)) == ("done", "not valid")
    assert not Organization.objects.filter(slug=SLUG).exists()
    assert not User.objects.filter(email=OWNER).exists()


def test_a_drop_while_the_accept_holds_the_lock_is_refused(at_once):
    assert second_waits_for_first(accept(at_once), drop) == ("done", "claimed")
    org = Organization.objects.get(slug=SLUG)
    assert Membership.objects.get(organization=org).role == "owner"


def test_an_accept_of_the_old_token_while_a_resend_holds_the_lock_is_refused(at_once):
    assert second_waits_for_first(resend, accept(at_once)) == ("done", "not valid")
    assert not Membership.objects.filter(organization__slug=SLUG).exists()
    assert Invite.objects.filter(organization__slug=SLUG, role="owner").count() == 2


def test_a_resend_while_the_accept_holds_the_lock_is_refused(at_once):
    assert second_waits_for_first(accept(at_once), resend) == ("done", "claimed")
    assert Invite.objects.filter(organization__slug=SLUG).count() == 1


def test_two_resends_at_once_leave_one_pending_owner_invitation(at_once):
    barrier = threading.Barrier(2)
    outcomes: list[str] = []

    def go() -> None:
        barrier.wait()
        try:
            outcomes.append(outcome_of(resend))
        finally:
            connection.close()

    threads = [threading.Thread(target=go) for _ in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(60)

    assert outcomes == ["done", "done"]
    owner_invites = Invite.objects.filter(organization__slug=SLUG, role="owner")
    assert owner_invites.count() == 3
    assert owner_invites.filter(revoked_at__isnull=True).count() == 1
