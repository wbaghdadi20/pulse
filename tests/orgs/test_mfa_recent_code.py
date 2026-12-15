"""Inside an organization, the actions that need a recent password need a recent code
too once the account has a second factor: where the session stands comes from the
membership's query (orgs.members.active_membership), not the public routes'
(docs/adr/0056-mfa.md)."""

from collections.abc import Callable
from datetime import timedelta
from typing import Any

import pytest
from django.utils import timezone

from accounts import mfa, services, tokens
from orgs.members import active_membership
from orgs.models import Membership
from orgs.policy import SecondFactor
from tests.conftest import TenantClient, client_for, enrol, schema_of, token_for
from tests.orgs.test_invite_mail import made

pytestmark = pytest.mark.django_db

ADMIN = Membership.Role.ADMIN
REAUTH_REQUIRED = {"detail": "Confirm your password.", "code": "reauth_required"}
MFA_REQUIRED = {"detail": "Confirm with a code: POST /reauth.", "code": "mfa_required"}
WEBHOOK_URL = "https://hooks.example.com/T0/abc123secret?token=xyz"


def invite_an_admin(client: Any, owner: Membership) -> Any:
    return client.post(
        "/invites/", {"email": "dan@example.com", "role": "admin"}, format="json"
    )


def resend_an_admin_invite(client: Any, owner: Membership) -> Any:
    invite = made(owner, "erin@example.com", ADMIN)
    return client.post(f"/invites/{invite.pk}/resend/")


def change_a_webhook_url(client: Any, owner: Membership) -> Any:
    assert owner.user is not None
    made_by_owner = client_for(owner.user, factor="proven").post(
        "/destinations/",
        {"name": "On-call", "type": "webhook", "url": WEBHOOK_URL},
        format="json",
    )
    place = f"/destinations/{made_by_owner.json()['id']}/"
    return client.patch(place, {"url": "https://hooks.example.com/new"}, format="json")


ROUTES: list[Callable[[Any, Membership], Any]] = [
    invite_an_admin,
    resend_an_admin_invite,
    change_a_webhook_url,
]


@pytest.mark.parametrize("act", ROUTES)
def test_a_fresh_login_without_its_code_is_refused_for_the_factor_first(
    act, alice, mail_on
):
    assert alice.user is not None
    client = client_for(alice.user, factor="enrolled")

    response = act(client, alice)

    assert (response.status_code, response.json()) == (403, MFA_REQUIRED)


@pytest.mark.parametrize("act", ROUTES)
def test_a_login_with_its_code_longer_ago_needs_reauth(act, alice, mail_on):
    assert alice.user is not None
    client = TenantClient("acme")
    earlier = timezone.now() - timedelta(minutes=6)
    client.credentials(HTTP_AUTHORIZATION=f"Bearer {token_for(alice.user, earlier)}")

    response = act(client, alice)

    assert (response.status_code, response.json()) == (403, REAUTH_REQUIRED)


@pytest.mark.parametrize("act", ROUTES)
def test_a_fresh_login_with_its_code_is(act, alice, mail_on):
    assert alice.user is not None
    client = client_for(alice.user, factor="proven")

    assert act(client, alice).status_code in {200, 201}


def test_where_each_session_stands_is_its_own(alice):
    assert alice.user is not None
    user = alice.user
    unproven = services.start_session(user)
    enrol(user)
    proven = services.start_session(user, proven=True)

    def state(access_token: str) -> SecondFactor:
        claims = tokens.verify(access_token)
        row = active_membership(
            user.pk, schema_of("acme"), claims.session_id, timezone.now()
        )
        assert row is not None
        return mfa.state_of(row)

    assert state(unproven.access_token) is SecondFactor.NOT_PROVEN
    assert state(proven.access_token) is SecondFactor.PROVEN


def test_an_account_without_a_factor_is_not_enrolled_there(alice):
    assert alice.user is not None
    claims = tokens.verify(services.start_session(alice.user).access_token)

    row = active_membership(
        alice.user.pk, schema_of("acme"), claims.session_id, timezone.now()
    )

    assert row is not None
    assert mfa.state_of(row) is SecondFactor.NOT_ENROLLED
