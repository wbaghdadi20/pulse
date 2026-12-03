"""Accepts at the same moment need two connections, so what they write is committed:
no test transaction here, and the fixture cleans up."""

import threading
from collections.abc import Iterator

import pytest
from django.db import connection

from accounts.models import User
from orgs import invites
from orgs.errors import AlreadyAMember, InvalidInvite
from orgs.models import Invite, Membership, Organization

EMAILS = ["race-owner@example.com", "race-invitee@example.com"]


def clean_up() -> None:
    Invite.objects.filter(email__in=EMAILS).delete()
    Membership.objects.filter(user__email__in=EMAILS).delete()
    User.objects.filter(email__in=EMAILS).delete()


@pytest.fixture
def at_once(committed: Organization) -> Iterator[Organization]:
    """Committed rows in public, deleted before (an interrupted run) and after."""
    clean_up()
    try:
        yield committed
    finally:
        clean_up()


def invited(org: Organization, invites_made: int) -> tuple[User, list[str]]:
    """An owner of `org`, and an account invited this many times: its tokens."""
    owner = Membership.objects.create(
        organization=org,
        user=User.objects.create_user(EMAILS[0]),
        role=Membership.Role.OWNER,
    )
    tokens = [
        invites.create_invite(
            owner, EMAILS[1], Membership.Role.MEMBER, recent_password=True
        ).token
        for _ in range(invites_made)
    ]
    return User.objects.create_user(EMAILS[1]), tokens


def accepted_together(invitee: User, tokens: list[str]) -> list[str]:
    """What happened to each accept, sorted, each on a connection of its own."""
    barrier = threading.Barrier(len(tokens))
    outcomes: list[str] = []

    def accept(token: str) -> None:
        barrier.wait()
        try:
            invites.accept_invite(invitee, token)
            outcomes.append("joined")
        except InvalidInvite:
            outcomes.append("not valid")
        except AlreadyAMember:
            outcomes.append("already a member")
        except Exception as exc:
            outcomes.append(f"{type(exc).__name__}: {exc}")
        finally:
            connection.close()

    threads = [threading.Thread(target=accept, args=(t,)) for t in tokens]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=60)
    assert not any(thread.is_alive() for thread in threads), "an accept never ended"
    return sorted(outcomes)


def test_two_accepts_of_one_token_at_the_same_moment_make_one_membership(at_once):
    invitee, (token,) = invited(at_once, 1)

    assert accepted_together(invitee, [token, token]) == ["joined", "not valid"]
    assert Membership.objects.filter(user=invitee, organization=at_once).count() == 1
    assert Invite.objects.get(email=EMAILS[1]).used_at is not None


def test_two_invites_for_one_email_accepted_at_the_same_moment_make_one_membership(
    at_once,
):
    """The organization's lock: without it both would insert, and the second would
    fail on the unique membership, a 500."""
    invitee, tokens = invited(at_once, 2)

    assert accepted_together(invitee, tokens) == ["already a member", "joined"]
    assert Membership.objects.filter(user=invitee, organization=at_once).count() == 1
    assert Invite.objects.filter(email=EMAILS[1], used_at__isnull=True).count() == 1
