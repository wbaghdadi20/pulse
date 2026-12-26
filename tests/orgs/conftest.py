"""Acme's people for the invites and members tests: Alice the owner, Bob an admin,
Carol a member, each logged in when a test asks."""

from datetime import timedelta

import pytest
from django.utils import timezone
from rest_framework.test import APIClient

from accounts.models import User
from orgs import invites
from orgs.models import Invite, Membership
from tests.conftest import TenantClient, membership_of, token_for

PASSWORD = "a long passphrase for the members tests"


def person(email: str, role: Membership.Role) -> Membership:
    """An account with PASSWORD and its membership in acme with this role."""
    return membership_of(User.objects.create_user(email, password=PASSWORD), role=role)


def logged_in(membership: Membership, minutes_since_login: int = 0) -> APIClient:
    """A client with a token of a login this many minutes ago: 0 is a recent
    password, more than 5 is not."""
    assert membership.user is not None
    login = timezone.now() - timedelta(minutes=minutes_since_login)
    client = TenantClient()
    client.credentials(
        HTTP_AUTHORIZATION=f"Bearer {token_for(membership.user, now=login)}"
    )
    return client


@pytest.fixture
def alice(acme) -> Membership:
    return person("alice@example.com", Membership.Role.OWNER)


@pytest.fixture
def bob(alice) -> Membership:
    return person("bob@example.com", Membership.Role.ADMIN)


@pytest.fixture
def carol(alice) -> Membership:
    return person("carol@example.com", Membership.Role.MEMBER)


@pytest.fixture
def mail_on(settings):
    """Pulse sends mail through a relay, its links on a public URL."""
    settings.PULSE_EMAIL_HOST = "smtp.relay.test"
    settings.PULSE_EMAIL_FROM = "Pulse <alerts@pulse.test>"
    settings.PULSE_PUBLIC_URL = "https://pulse.example.com"
    return settings


def left_pending(member: Membership, role: Membership.Role) -> tuple[Invite, str]:
    """An invite made to a member before they joined with another one, still
    pending, and its token."""
    assert member.user is not None
    token = f"token of the older invite of {member.pk}"
    now = timezone.now()
    invite = Invite.objects.create(
        organization=member.organization,
        email=member.user.email,
        role=role,
        token_hash=invites.token_hash(token),
        created_at=now,
        expires_at=now + invites.INVITE_TTL,
    )
    return invite, token
