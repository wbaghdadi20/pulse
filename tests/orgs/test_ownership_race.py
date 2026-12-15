"""Transfers of ownership at the same moment, on two connections, so what they
write is committed: no test transaction here, and the fixture cleans up. Each takes
the organization's row lock first and reads the caller again under it, so the
second finds the caller an admin."""

import threading
from collections.abc import Iterator
from dataclasses import dataclass

import pytest
from django.db import connection

from accounts.models import User
from orgs import invites, members
from orgs.errors import InvalidInvite, NotTransferable, RoleNotAllowed
from orgs.models import Invite, Membership, Organization
from orgs.policy import SecondFactor
from tests.conftest import handed, owner_problems
from tests.teams.test_team_delete_race import while_the_first_holds

EMAILS = [
    "race-owner@example.com",
    "race-admin-1@example.com",
    "race-admin-2@example.com",
    "race-invitee@example.com",
]


def clean_up() -> None:
    Invite.objects.filter(email__in=EMAILS).delete()
    Membership.objects.filter(user__email__in=EMAILS).delete()
    User.objects.filter(email__in=EMAILS).delete()


@dataclass(frozen=True)
class People:
    owner: Membership
    admins: tuple[Membership, Membership]


@pytest.fixture
def at_once(committed: Organization) -> Iterator[People]:
    """Committed rows in public, deleted before (an interrupted run) and after."""
    clean_up()
    try:

        def member(email: str, role: Membership.Role) -> Membership:
            user = User.objects.create_user(email)
            return Membership.objects.create(
                organization=committed, user=user, role=role
            )

        yield People(
            member(EMAILS[0], Membership.Role.OWNER),
            (
                member(EMAILS[1], Membership.Role.ADMIN),
                member(EMAILS[2], Membership.Role.ADMIN),
            ),
        )
        assert owner_problems() == []
    finally:
        clean_up()


def transferred_together(owner: Membership, targets: list[int]) -> list[str]:
    """What happened to each transfer, sorted, each on a connection of its own."""
    barrier = threading.Barrier(len(targets))
    outcomes: list[str] = []

    def run(target: int) -> None:
        barrier.wait()
        try:
            members.transfer_ownership(owner, target, factor=SecondFactor.PROVEN)
            outcomes.append("transferred")
        except RoleNotAllowed:
            outcomes.append("role not allowed")
        except NotTransferable:
            outcomes.append("not transferable")
        except Exception as exc:
            outcomes.append(f"{type(exc).__name__}: {exc}")
        finally:
            connection.close()

    threads = [threading.Thread(target=run, args=(t,)) for t in targets]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=60)
    assert not any(thread.is_alive() for thread in threads), "a transfer never ended"
    return sorted(outcomes)


def owners(org: Organization) -> list[str]:
    return sorted(
        str(m.user.email if m.user else None)
        for m in Membership.objects.filter(organization=org, role=Membership.Role.OWNER)
    )


def test_two_transfers_to_two_admins_at_once_leave_one_owner(at_once, committed):
    first, second = at_once.admins

    outcomes = transferred_together(at_once.owner, [first.pk, second.pk])

    assert outcomes == ["role not allowed", "transferred"]
    assert len(owners(committed)) == 1
    assert owners(committed)[0] in EMAILS[1:3]


def test_two_transfers_to_the_same_admin_at_once_leave_one_owner(at_once, committed):
    target = at_once.admins[0]

    outcomes = transferred_together(at_once.owner, [target.pk, target.pk])

    assert outcomes == ["role not allowed", "transferred"]
    assert owners(committed) == [EMAILS[1]]


def test_an_admin_invite_accepted_during_the_transfer_is_not_valid(at_once):
    made = invites.create_invite(
        at_once.owner,
        EMAILS[3],
        Membership.Role.ADMIN,
        recent_password=True,
        factor=SecondFactor.PROVEN,
    )
    invitee = User.objects.create_user(EMAILS[3])

    def accept() -> str:
        try:
            invites.accept_invite(invitee, handed(made))
        except InvalidInvite:
            return "not valid"
        return "joined"

    outcome = while_the_first_holds(
        lambda: members.transfer_ownership(
            at_once.owner, at_once.admins[0].pk, factor=SecondFactor.PROVEN
        ),
        accept,
    )

    assert outcome == "not valid"
    assert not Membership.objects.filter(user=invitee).exists()
