"""Changes to an organization's people at the same moment need two connections, so
what they write is committed: no test transaction here, and the fixture cleans up.
Each change takes the organization's row lock first, so they take turns."""

import threading
import time
from collections.abc import Callable, Iterator

import pytest
from django.db import connection, transaction

from accounts.models import User
from orgs import invites, members
from orgs.errors import AlreadyAMember, InvalidInvite, RoleNotAllowed
from orgs.models import Invite, Membership, Organization
from orgs.policy import SecondFactor
from tests.conftest import handed

EMAILS = [
    "race-owner@example.com",
    "race-invitee@example.com",
    "race-admin@example.com",
]
MEMBER = Membership.Role.MEMBER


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
        handed(
            invites.create_invite(
                owner,
                EMAILS[1],
                Membership.Role.MEMBER,
                recent_password=True,
                factor=SecondFactor.PROVEN,
            )
        )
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


def in_a_thread(work: Callable[[], object]) -> tuple[threading.Thread, list[str]]:
    """`work` started on a connection of its own; the list gets what became of it."""
    outcome: list[str] = []

    def run() -> None:
        try:
            work()
            outcome.append("done")
        except RoleNotAllowed:
            outcome.append("role not allowed")
        except Exception as exc:
            outcome.append(f"{type(exc).__name__}: {exc}")
        finally:
            connection.close()

    thread = threading.Thread(target=run)
    thread.start()
    return thread, outcome


def waits_for_a_lock(thread: threading.Thread) -> bool:
    """True once another connection to this database waits for a lock, False if
    the thread ends first."""
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline and thread.is_alive():
        with connection.cursor() as cursor:
            # Inside a transaction Postgres answers pg_stat_activity from the
            # snapshot of its first read, unless told to take a new one.
            cursor.execute("SELECT pg_stat_clear_snapshot()")
            cursor.execute(
                "SELECT count(*) FROM pg_stat_activity WHERE wait_event_type = 'Lock'"
                " AND datname = current_database() AND pid <> pg_backend_pid()"
            )
            if cursor.fetchone()[0]:
                return True
        time.sleep(0.02)
    return False


def owner_and_admin(org: Organization) -> tuple[Membership, Membership]:
    return Membership.objects.create(
        organization=org,
        user=User.objects.create_user(EMAILS[0]),
        role=Membership.Role.OWNER,
    ), Membership.objects.create(
        organization=org,
        user=User.objects.create_user(EMAILS[2]),
        role=Membership.Role.ADMIN,
    )


def test_an_invite_made_while_its_maker_is_demoted_waits_and_is_refused(at_once):
    owner, admin = owner_and_admin(at_once)

    with transaction.atomic():
        members.change_role(owner, admin.pk, MEMBER, factor=SecondFactor.PROVEN)
        thread, outcome = in_a_thread(
            lambda: invites.create_invite(
                admin,
                EMAILS[1],
                MEMBER,
                recent_password=True,
                factor=SecondFactor.PROVEN,
            )
        )
        assert waits_for_a_lock(thread), "the invite did not wait for the demotion"
    thread.join(10)

    assert outcome == ["role not allowed"]
    assert not Invite.objects.filter(email=EMAILS[1]).exists()


def test_a_demotion_while_its_admin_makes_an_invite_waits_and_revokes_it(at_once):
    owner, admin = owner_and_admin(at_once)

    with transaction.atomic():
        new = invites.create_invite(
            admin, EMAILS[1], MEMBER, recent_password=True, factor=SecondFactor.PROVEN
        )
        thread, outcome = in_a_thread(
            lambda: members.change_role(
                owner, admin.pk, MEMBER, factor=SecondFactor.PROVEN
            )
        )
        assert waits_for_a_lock(thread), "the demotion did not wait for the invite"
    thread.join(10)

    assert outcome == ["done"]
    assert Invite.objects.get(pk=new.invite.pk).revoked_at is not None
