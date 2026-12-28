"""Resends at the same moment as another resend, or as an accept of the token mailed
before (docs/adr/0050): each takes the organization's row lock first, so they take
turns. Committed rows, as in test_invite_race.py."""

from collections.abc import Iterator

import pytest
from django.core import mail as django_mail
from django.db import transaction

from accounts.models import User
from core import mail as core_mail
from core.models import MailKind, OutgoingMail
from orgs import invite_mail, invites, members
from orgs.models import Invite, Membership, Organization
from orgs.policy import SecondFactor
from tests.accounts.test_recovery_race import pause_once, wait_for_lock_waits
from tests.orgs.test_invite_mail import LINK
from tests.orgs.test_invite_race import (
    EMAILS,
    MEMBER,
    at_once,  # noqa: F401
    in_a_thread,
    waits_for_a_lock,
)


@pytest.fixture
def mailed(
    at_once: Organization,  # noqa: F811
    mail_on,
    published,
) -> Iterator[tuple[Membership, User, Invite, str]]:
    """Acme's owner, Dan's account, and an invite for Dan mailed once: its token."""
    owner = Membership.objects.create(
        organization=at_once,
        user=User.objects.create_user(EMAILS[0]),
        role=Membership.Role.OWNER,
    )
    invite = invites.create_invite(
        owner, EMAILS[1], MEMBER, recent_password=True, factor=SecondFactor.PROVEN
    ).invite
    with at_once:
        assert invite_mail.attempt(invite.pk, 1) is None
    found = LINK.search(str(django_mail.outbox[-1].body))
    assert found
    try:
        yield owner, User.objects.create_user(EMAILS[1]), invite, found.group(1)
    finally:
        with at_once:
            OutgoingMail.objects.filter(kind=MailKind.INVITE).delete()


def resend(owner: Membership, invite: Invite) -> None:
    invites.resend_invite(
        owner, invite.pk, recent_password=True, factor=SecondFactor.PROVEN
    )


def test_two_resends_at_once_take_turns_and_the_last_round_is_queued(mailed, published):
    owner, _, invite, _ = mailed

    with transaction.atomic():
        resend(owner, invite)
        thread, outcome = in_a_thread(lambda: resend(owner, invite))
        assert waits_for_a_lock(thread), "the second resend did not wait"
    thread.join(10)

    assert outcome == ["done"]
    invite.refresh_from_db()
    assert (invite.mail_status, invite.mail_round, invite.token_hash) == (
        "queued",
        4,
        None,
    )
    assert [m.args for m in published] == [(invite.pk, r) for r in (1, 3, 4)]


def test_an_accept_before_a_resend_makes_the_resend_a_404(mailed):
    owner, dan, invite, token = mailed

    with transaction.atomic():
        invites.accept_invite(dan, token)
        thread, outcome = in_a_thread(lambda: resend(owner, invite))
        assert waits_for_a_lock(thread), "the resend did not wait for the accept"
    thread.join(10)

    assert outcome == [f"InviteNotFound: Invite {invite.pk} not found."]
    invite.refresh_from_db()
    assert invite.used_at is not None and invite.mail_round == 2


def test_a_resend_before_an_accept_of_the_old_token_makes_the_accept_refused(mailed):
    owner, dan, invite, token = mailed

    with transaction.atomic():
        resend(owner, invite)
        thread, outcome = in_a_thread(lambda: invites.accept_invite(dan, token))
        assert waits_for_a_lock(thread), "the accept did not wait for the resend"
    thread.join(10)

    assert len(outcome) == 1 and outcome[0].startswith("InvalidInvite")
    assert not Membership.objects.filter(user=dan).exists()
    invite.refresh_from_db()
    assert invite.used_at is None and invite.mail_round == 3


def test_two_copies_of_one_message_at_once_send_one_mail_whose_link_works(
    mailed, monkeypatch
):
    """The copy runs while the relay still has the first one's mail."""
    owner, dan, invite, _ = mailed
    resend(owner, invite)
    invite.refresh_from_db()
    django_mail.outbox.clear()
    org = invite.organization

    def attempt() -> None:
        with org:
            assert invite_mail.attempt(invite.pk, invite.mail_round) is None

    at_the_relay, go = pause_once(monkeypatch, core_mail, "deliver", after=True)
    first, first_outcome = in_a_thread(attempt)
    assert at_the_relay.wait(10)
    copy, copy_outcome = in_a_thread(attempt)
    copy.join(10)
    go.set()
    first.join(10)

    assert (first_outcome, copy_outcome) == (["done"], ["done"])
    (message,) = django_mail.outbox
    found = LINK.search(str(message.body))
    assert found
    invites.accept_invite(dan, found.group(1))


def test_two_copies_waiting_for_the_same_lock_send_one_mail(mailed):
    owner, dan, invite, _ = mailed
    resend(owner, invite)
    invite.refresh_from_db()
    django_mail.outbox.clear()
    org = invite.organization

    def attempt() -> None:
        with org:
            assert invite_mail.attempt(invite.pk, invite.mail_round) is None

    with transaction.atomic():
        members.lock_organization(org.pk)
        threads = [in_a_thread(attempt) for _ in range(2)]
        wait_for_lock_waits('FROM "organizations"', 2)
    for thread, _ in threads:
        thread.join(10)

    assert [outcome for _, outcome in threads] == [["done"], ["done"]]
    (message,) = django_mail.outbox
    found = LINK.search(str(message.body))
    assert found
    invites.accept_invite(dan, found.group(1))
