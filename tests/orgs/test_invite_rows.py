"""The invites table and memberships.invited_by in the database: what any writer is
refused, and what deleting an account or an organization does to them."""

from datetime import timedelta

import pytest
from django.db import IntegrityError, connection, transaction
from django.utils import timezone

from accounts.models import User
from core.db import delete_at_once, violated_constraint
from orgs.models import Invite, Membership, Organization
from tests.conftest import organization_row

pytestmark = pytest.mark.django_db


def invite_row(org: Organization, **fields) -> Invite:
    now = timezone.now()
    values = {
        "email": "dan@example.com",
        "role": "member",
        "token_hash": "a" * 64,
        "created_at": now,
        "expires_at": now + timedelta(days=7),
        **fields,
    }
    return Invite.objects.create(organization=org, **values)


def insert_fails(org: Organization, **fields) -> str | None:
    """The constraint that refused the invite, None if it was saved."""
    try:
        with transaction.atomic():
            invite_row(org, **fields)
    except IntegrityError as exc:
        return violated_constraint(exc)
    return None


def test_the_database_refuses_an_unknown_role_an_uppercase_email_and_a_reused_hash(
    acme,
):
    invite_row(acme)

    assert insert_fails(acme, role="boss", token_hash="b" * 64) == "ck_invite_role"
    assert insert_fails(acme, role="", token_hash="b" * 64) == "ck_invite_role"
    assert (
        insert_fails(acme, email="Dan@example.com", token_hash="b" * 64)
        == "ck_invite_email_lowercase"
    )
    assert insert_fails(acme, role="admin") == "uq_invite_token_hash"
    assert insert_fails(acme, role="admin", token_hash="b" * 64) is None


def test_deleting_the_inviters_account_keeps_the_invite_and_the_membership(acme):
    alice = User.objects.create_user("alice@example.com")
    dan = User.objects.create_user("dan@example.com")
    invite = invite_row(acme, created_by=alice)
    joined = Membership.objects.create(
        organization=acme, user=dan, role="member", invited_by=alice
    )

    alice.delete()

    invite.refresh_from_db()
    joined.refresh_from_db()
    assert (invite.created_by_id, joined.invited_by_id) == (None, None)


def test_the_database_deletes_an_organizations_invites_with_it(acme):
    gone = organization_row("Gone", "gone")
    invite_row(gone)
    kept = invite_row(acme, token_hash="b" * 64)

    delete_at_once(Organization.objects.filter(pk=gone.pk))

    assert list(Invite.objects.values_list("pk", flat=True)) == [kept.pk]


def test_an_organization_has_at_most_one_pending_owner_invite(acme):
    """Used, revoked or another organization's do not count; an expired one does,
    until it is revoked (docs/adr/0049)."""
    now = timezone.now()
    invite_row(acme, role="owner", token_hash="1" * 64, used_at=now)
    invite_row(acme, role="owner", token_hash="2" * 64, revoked_at=now)
    invite_row(acme, role="owner", token_hash="3" * 64, expires_at=now)

    assert (
        insert_fails(acme, role="owner", token_hash="4" * 64)
        == "uq_invite_one_pending_owner"
    )
    assert insert_fails(acme, role="admin", token_hash="5" * 64) is None
    globex = Organization.objects.get(slug="globex")
    assert insert_fails(globex, role="owner", token_hash="6" * 64) is None


def test_the_database_refuses_an_unknown_mail_status_and_a_negative_round(acme):
    assert insert_fails(acme, mail_status="bounced") == "ck_invite_mail_status"
    assert insert_fails(acme, mail_round=-1) == "ck_invite_mail_round"


def test_invites_waiting_for_their_mail_may_both_have_no_hash(acme):
    invite_row(acme, token_hash=None)

    assert insert_fails(acme, token_hash=None) is None


def test_the_previous_releases_insert_gets_no_mail_and_round_zero(acme):
    """It names neither column (docs/adr/0041): the database fills them."""
    now = timezone.now()
    with connection.cursor() as cursor:
        cursor.execute(
            "INSERT INTO invites (organization_id, email, role, token_hash,"
            " created_at, expires_at) VALUES (%s, %s, %s, %s, %s, %s) RETURNING id",
            [acme.pk, "dan@example.com", "member", "c" * 64, now, now],
        )
        (pk,) = cursor.fetchone()

    assert Invite.objects.values_list("mail_status", "mail_round").get(pk=pk) == (
        "not_sent",
        0,
    )
