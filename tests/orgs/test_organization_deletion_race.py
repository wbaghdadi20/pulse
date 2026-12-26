"""A deletion racing another deletion, a restore or a transfer of ownership, on two
connections, so what they write is committed: no test transaction here, and the
fixture cleans up. Each takes the organization's row lock first, so one ends before
the other starts, in either order. Then a request that passed its checks when the
deletion commits: it finishes, and nothing is sent (docs/adr/0061)."""

import threading
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from typing import Any

import pytest
from django.db import connection

from accounts.models import User
from audit.models import AuditEvent
from config.celery import app
from notifications import deliveries
from notifications import services as destinations
from notifications.models import DeliveryStatus, Reason
from orgs import members, services
from orgs.errors import OrganizationGone, RestoreRefused, RoleNotAllowed
from orgs.models import Membership, OperatorEvent, Organization
from orgs.policy import SecondFactor
from tests.conftest import (
    Published,
    as_the_worker,
    client_for,
    mark_deleted,
    mark_restored,
    owner_problems,
)
from tests.notifications import conftest as delivering
from tests.notifications.conftest import webhook
from tests.notifications.test_retry_races import failed_delivery
from tests.teams.test_team_delete_race import while_the_first_holds

EMAILS = ["race-owner@example.com", "race-admin@example.com"]
PROVEN = SecondFactor.PROVEN
HOST = "hooks.acme.example"
receiver = delivering.receiver


@dataclass(frozen=True)
class People:
    owner: Membership
    admin: Membership


def clean_up(org: Organization) -> None:
    mark_restored(org)
    OperatorEvent.objects.filter(organization_id=org.pk).exclude(
        action="organization.created"
    ).delete()
    Membership.objects.filter(user__email__in=EMAILS).delete()
    User.objects.filter(email__in=EMAILS).delete()


@pytest.fixture
def at_once(committed: Organization) -> Iterator[People]:
    clean_up(committed)
    try:

        def member(email: str, role: Membership.Role) -> Membership:
            user = User.objects.create_user(email)
            return Membership.objects.create(
                organization=committed, user=user, role=role
            )

        yield People(
            member(EMAILS[0], Membership.Role.OWNER),
            member(EMAILS[1], Membership.Role.ADMIN),
        )
        assert owner_problems() == []
    finally:
        clean_up(committed)


def outcome(act: Callable[[], object]) -> Callable[[], str]:
    def run() -> str:
        try:
            act()
        except OrganizationGone:
            return "not found"
        except RoleNotAllowed:
            return "role not allowed"
        except RestoreRefused as exc:
            return str(exc.outcome)
        return "done"

    return run


def deleting(owner: Membership) -> Callable[[], object]:
    return lambda: services.delete_organization(owner, factor=PROVEN)


def restoring(owner: Membership) -> Callable[[], object]:
    assert owner.user is not None
    user = owner.user
    return lambda: services.restore_organization(
        user, "acme", factor=PROVEN, recent_password=True
    )


def recorded(org: Organization, action: str) -> tuple[int, int]:
    """(audit entries, operator events) of this action."""
    with org:
        entries = AuditEvent.objects.filter(action=action).count()
    return entries, OperatorEvent.objects.filter(
        organization_id=org.pk, action=action
    ).count()


def test_two_deletions_at_once_delete_it_once(at_once, committed):
    barrier = threading.Barrier(2)
    outcomes: list[str] = []

    def run() -> None:
        barrier.wait()
        try:
            outcomes.append(outcome(deleting(at_once.owner))())
        finally:
            connection.close()

    threads = [threading.Thread(target=run) for _ in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=60)

    assert sorted(outcomes) == ["done", "not found"]
    assert recorded(committed, "organization.deleted") == (1, 1)


def test_a_restore_while_it_is_being_deleted_finds_nothing_to_restore(
    at_once, committed
):
    """The restore reads the row before the deletion commits: still active."""
    answer = while_the_first_holds(
        deleting(at_once.owner), outcome(restoring(at_once.owner)), second_waits=False
    )

    assert answer == "not found"
    committed.refresh_from_db()
    assert committed.deleted_at is not None


def test_a_deletion_while_it_is_being_restored_deletes_it_again(at_once, committed):
    """The deletion's request passed routing before the restore began (the slug is
    in its process's cache); it waits for the lock and finds it active."""
    mark_deleted(committed)

    answer = while_the_first_holds(
        restoring(at_once.owner), outcome(deleting(at_once.owner))
    )

    assert answer == "done"
    committed.refresh_from_db()
    assert committed.deleted_at is not None
    assert recorded(committed, "organization.restored") == (1, 1)


def test_a_deletion_after_the_owner_handed_it_over_is_refused(at_once, committed):
    answer = while_the_first_holds(
        lambda: members.transfer_ownership(
            at_once.owner, at_once.admin.pk, factor=PROVEN
        ),
        outcome(deleting(at_once.owner)),
    )

    assert answer == "role not allowed"
    committed.refresh_from_db()
    assert committed.deleted_at is None


# --- a request that passed its checks before the deletion --------------------------------


def deleted_once_it_has_read(
    monkeypatch: pytest.MonkeyPatch, module: Any, name: str, owner: Membership
) -> None:
    """The organization deleted, committed on another connection, right after the
    first `module.name` of a request returned."""
    reads = getattr(module, name)
    answers: list[object] = []

    def run() -> None:
        try:
            answers.append(outcome(deleting(owner))())
        finally:
            connection.close()

    def then_deleted(*args: Any, **kwargs: Any) -> Any:
        found = reads(*args, **kwargs)
        if not answers:
            thread = threading.Thread(target=run)
            thread.start()
            thread.join(timeout=10)
            assert answers == ["done"]
        return found

    monkeypatch.setattr(module, name, then_deleted)


def run_in_the_worker(published: list[Published], org: Organization) -> list[str]:
    """Every message sent so far, as the worker takes it; their tasks' names."""
    sent = list(published)
    for message in sent:
        as_the_worker(app.tasks[message.task], org.schema_name, *message.args)
    return [message.task for message in sent]


def test_a_test_of_a_destination_finishes_and_sends_nothing(
    at_once, committed, receiver, published, monkeypatch
):
    hook = webhook("On-call", HOST)
    deleted_once_it_has_read(
        monkeypatch, destinations, "destination_by_id", at_once.owner
    )

    response = client_for(at_once.admin.user).post(f"/destinations/{hook.pk}/ping/")

    committed.refresh_from_db()
    assert committed.deleted_at is not None
    assert response.status_code == 202
    assert run_in_the_worker(published, committed) == [
        "notifications.tasks.ping_destination"
    ]
    assert receiver.requests == []


def test_a_delivery_sent_again_finishes_and_is_not_sent_even_once_restored(
    at_once, committed, receiver, published, monkeypatch
):
    delivery = failed_delivery(webhook("On-call", HOST))
    published.clear()
    deleted_once_it_has_read(monkeypatch, deliveries, "its_order", at_once.owner)

    response = client_for(at_once.admin.user).post(f"/deliveries/{delivery.pk}/retry/")

    committed.refresh_from_db()
    assert committed.deleted_at is not None
    assert response.status_code == 202
    delivery.refresh_from_db()
    assert delivery.status == DeliveryStatus.PENDING
    assert run_in_the_worker(published, committed) == [
        "notifications.tasks.send_delivery"
    ]

    restoring(at_once.owner)()
    run_in_the_worker(published, committed)

    delivery.refresh_from_db()
    assert (delivery.status, delivery.reason) == (
        DeliveryStatus.SKIPPED,
        Reason.ORGANIZATION_WAS_DELETED,
    )
    assert receiver.requests == []


# --- an operator's restore ---------------------------------------------------------------


def operator_restoring(org: Organization) -> Callable[[], object]:
    """The operator's restore, of the deletion the row shows now."""
    org.refresh_from_db()
    assert org.deleted_at is not None
    deleted_at = org.deleted_at
    return lambda: services.restore_by_operator(
        org.public_id,
        deleted_at=deleted_at,
        reason="support request 4711",
        operator="Ops Dan",
        ran_by="dan",
    )


def test_an_owner_and_an_operator_restoring_at_once_restore_it_once(at_once, committed):
    mark_deleted(committed)

    answer = while_the_first_holds(
        operator_restoring(committed), outcome(restoring(at_once.owner))
    )

    assert answer == "not found"
    assert recorded(committed, "organization.restored") == (1, 1)


@pytest.mark.parametrize("first", ["owner", "operator"])
def test_an_operator_behind_another_restore_finds_nothing_to_do(
    at_once, committed, first
):
    mark_deleted(committed)
    restore = operator_restoring(committed)

    answer = while_the_first_holds(
        restoring(at_once.owner) if first == "owner" else restore, outcome(restore)
    )

    assert answer == "not_deleted"
    committed.refresh_from_db()
    assert committed.deleted_at is None
    assert recorded(committed, "organization.restored") == (1, 1)


def test_an_operator_behind_a_new_deletion_does_not_undo_it(at_once, committed):
    """The owner restored it and deletes it again: not the deletion Dan was asked
    about."""
    mark_deleted(committed)
    restore = operator_restoring(committed)
    mark_restored(committed)

    answer = while_the_first_holds(deleting(at_once.owner), outcome(restore))

    assert answer == "other_deletion"
    committed.refresh_from_db()
    assert committed.deleted_at is not None
