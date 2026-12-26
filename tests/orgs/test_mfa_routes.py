"""How a session of an owner or admin becomes one that acts, and who is never asked
for a second factor (docs/adr/0056-mfa.md, Q2). Every route, refused to an unproven
owner or admin: tests/orgs/test_route_actions.py."""

import pytest
from django.urls import reverse
from rest_framework.test import APIClient

from accounts.models import User
from orgs import invites
from orgs.models import Membership
from orgs.policy import SecondFactor
from teams.models import TeamRole
from tests.conftest import (
    MONITOR_PAYLOAD,
    Factor,
    TenantClient,
    client_with_key,
    create_api_key,
    create_monitor,
    create_team,
    enrol,
    membership_of,
    token_for,
    totp,
)

pytestmark = pytest.mark.django_db

NOT_ENROLLED = {
    "detail": "Set up a second factor first: POST /me/mfa.",
    "code": "mfa_enrollment_required",
}
NOT_PROVEN = {"detail": "Confirm with a code: POST /reauth.", "code": "mfa_required"}
ROLE_NOT_ALLOWED = {
    "detail": "Your role does not allow this.",
    "code": "role_not_allowed",
}
PASSWORD = "a long passphrase only carol knows"


# ---- A session's way to proven ---------------------------------------------------


def reauth_with_a_code(client: APIClient) -> None:
    response = client.post(
        "/reauth", {"password": PASSWORD, "code": totp()}, format="json"
    )
    assert response.status_code == 200, response.content


def test_a_session_from_before_enrolment_acts_once_proven_with_reauth(acme):
    carol = User.objects.create_user("carol@example.com", PASSWORD)
    membership_of(carol, role=Membership.Role.ADMIN)
    client = TenantClient("acme")
    client.credentials(HTTP_AUTHORIZATION=f"Bearer {token_for(carol, factor='none')}")
    enrol(carol)

    refused = client.post("/monitors/", MONITOR_PAYLOAD, format="json")
    assert (refused.status_code, refused.json()) == (403, NOT_PROVEN)

    reauth_with_a_code(client)
    assert client.post("/monitors/", MONITOR_PAYLOAD, format="json").status_code == 201


def test_a_member_made_admin_proves_the_factor_in_the_same_session(acme):
    carol = User.objects.create_user("carol@example.com", PASSWORD)
    membership = membership_of(carol, role=Membership.Role.MEMBER)
    client = TenantClient("acme")
    client.credentials(
        HTTP_AUTHORIZATION=f"Bearer {token_for(carol, factor='enrolled')}"
    )
    team = client.post("/teams/", {"name": "ERP"}, format="json")
    assert team.json()["code"] == "role_not_allowed"

    Membership.objects.filter(pk=membership.pk).update(role=Membership.Role.ADMIN)

    refused = client.post("/teams/", {"name": "ERP"}, format="json")
    assert (refused.status_code, refused.json()) == (403, NOT_PROVEN)
    reauth_with_a_code(client)
    assert client.post("/teams/", {"name": "ERP"}, format="json").status_code == 201


def test_a_lead_is_never_asked_for_a_factor(acme):
    carol = User.objects.create_user("carol@example.com", PASSWORD)
    membership = membership_of(carol, role=Membership.Role.MEMBER)
    client = TenantClient("acme")
    client.credentials(HTTP_AUTHORIZATION=f"Bearer {token_for(carol, factor='none')}")
    team = create_team("ERP", {membership: TeamRole.LEAD})

    response = client.post(
        "/monitors/", {**MONITOR_PAYLOAD, "team_id": team.pk}, format="json"
    )

    assert response.status_code == 201


def test_an_admin_key_acts_without_a_code(acme):
    _, secret = create_api_key("admin")

    response = client_with_key(secret).post(
        "/monitors/", MONITOR_PAYLOAD, format="json"
    )

    assert response.status_code == 201


# ---- Changes to one's own place --------------------------------------------------


def person_with(role: Membership.Role, factor: Factor) -> tuple[Membership, APIClient]:
    carol = User.objects.create_user("carol@example.com", PASSWORD)
    membership = membership_of(carol, role=role)
    client = TenantClient("acme")
    client.credentials(HTTP_AUTHORIZATION=f"Bearer {token_for(carol, factor=factor)}")
    return membership, client


@pytest.mark.parametrize(
    ("factor", "refusal"), [("enrolled", NOT_PROVEN), ("none", NOT_ENROLLED)]
)
def test_an_admin_steps_down_as_a_contact_only_proven(acme, factor, refusal):
    """Else someone with only the admin's password could take them off every
    monitor's alerts."""
    admin, client = person_with(Membership.Role.ADMIN, factor)
    monitor = create_monitor(admin, name="web")
    path = reverse("monitor-contact", kwargs={"pk": monitor.pk})

    response = client.delete(path)

    assert (response.status_code, response.json()) == (403, refusal)
    monitor.refresh_from_db()
    assert monitor.contact_id == admin.pk


def test_a_member_steps_down_as_a_contact_without_a_factor(acme):
    member, client = person_with(Membership.Role.MEMBER, "none")
    team = create_team("ERP", {member: TeamRole.LEAD})
    monitor = create_monitor(member, name="web", team=team)

    response = client.delete(reverse("monitor-contact", kwargs={"pk": monitor.pk}))

    assert response.status_code == 204


@pytest.mark.parametrize(
    ("factor", "refusal"), [("enrolled", NOT_PROVEN), ("none", NOT_ENROLLED)]
)
def test_an_admin_leaves_a_team_only_proven(acme, factor, refusal):
    admin, client = person_with(Membership.Role.ADMIN, factor)
    team = create_team("ERP", {admin: TeamRole.LEAD})

    response = client.delete(f"/teams/{team.pk}/members/{admin.pk}/")

    assert (response.status_code, response.json()) == (403, refusal)


def test_a_member_leaves_a_team_without_a_factor(acme):
    member, client = person_with(Membership.Role.MEMBER, "none")
    team = create_team("ERP", {member: TeamRole.MEMBER})

    assert client.delete(f"/teams/{team.pk}/members/{member.pk}/").status_code == 204


# ---- A refusal on role asks for no code ------------------------------------------


def an_admins_invite(owner: Membership | None = None) -> int:
    owner = owner or membership_of(User.objects.create_user("owner@example.com"))
    made = invites.create_invite(
        owner,
        "dan@example.com",
        Membership.Role.ADMIN,
        recent_password=True,
        factor=SecondFactor.PROVEN,
    )
    return made.invite.pk


@pytest.mark.parametrize("factor", ["enrolled", "none"])
def test_an_admin_inviting_an_admin_is_refused_for_the_role_before_any_code(
    acme, factor
):
    _, client = person_with(Membership.Role.ADMIN, factor)

    response = client.post(
        "/invites/", {"email": "dan@example.com", "role": "admin"}, format="json"
    )

    assert (response.status_code, response.json()) == (403, ROLE_NOT_ALLOWED)


@pytest.mark.parametrize("factor", ["enrolled", "none"])
@pytest.mark.parametrize(
    ("method", "path"), [("delete", "/invites/{}/"), ("post", "/invites/{}/resend/")]
)
def test_an_admin_is_refused_an_admins_invite_for_the_role_before_any_code(
    acme, factor, method, path
):
    pk = an_admins_invite()
    _, client = person_with(Membership.Role.ADMIN, factor)

    response = getattr(client, method)(path.format(pk))

    assert (response.status_code, response.json()) == (403, ROLE_NOT_ALLOWED)


@pytest.mark.parametrize("factor", ["enrolled", "none"])
def test_an_admin_is_refused_removing_an_admin_for_the_role_before_any_code(
    acme, factor
):
    dan = membership_of(
        User.objects.create_user("dan@example.com"), role=Membership.Role.ADMIN
    )
    _, client = person_with(Membership.Role.ADMIN, factor)

    response = client.delete(f"/members/{dan.pk}/")

    assert (response.status_code, response.json()) == (403, ROLE_NOT_ALLOWED)


@pytest.mark.parametrize(
    ("factor", "refusal"), [("enrolled", NOT_PROVEN), ("none", NOT_ENROLLED)]
)
def test_an_admin_inviting_a_member_still_proves_the_factor(acme, factor, refusal):
    _, client = person_with(Membership.Role.ADMIN, factor)

    response = client.post(
        "/invites/", {"email": "dan@example.com", "role": "member"}, format="json"
    )

    assert (response.status_code, response.json()) == (403, refusal)


@pytest.mark.parametrize(
    ("factor", "refusal"), [("enrolled", NOT_PROVEN), ("none", NOT_ENROLLED)]
)
@pytest.mark.parametrize(
    ("method", "path"), [("delete", "/invites/{}/"), ("post", "/invites/{}/resend/")]
)
def test_an_owner_acts_on_an_admins_invite_only_proven(
    acme, factor, refusal, method, path
):
    owner, client = person_with(Membership.Role.OWNER, factor)
    pk = an_admins_invite(owner)

    response = getattr(client, method)(path.format(pk))

    assert (response.status_code, response.json()) == (403, refusal)


def test_an_unproven_owner_is_answered_on_the_body_first_when_inviting(acme):
    _, client = person_with(Membership.Role.OWNER, "enrolled")

    response = client.post("/invites/", {"email": "not an email"}, format="json")

    assert response.status_code == 400


@pytest.mark.parametrize(
    ("method", "path"), [("delete", "/invites/{}/"), ("post", "/invites/{}/resend/")]
)
def test_an_unproven_owner_is_answered_on_the_invite_first(acme, method, path):
    _, client = person_with(Membership.Role.OWNER, "enrolled")

    response = getattr(client, method)(path.format(999_999))

    assert response.status_code == 404


# ---- One session's proof is its own -----------------------------------------------


def test_a_proven_session_leaves_the_accounts_other_sessions_unproven(acme):
    carol = User.objects.create_user("carol@example.com", PASSWORD)
    membership_of(carol, role=Membership.Role.OWNER)
    proven = TenantClient("acme")
    proven.credentials(HTTP_AUTHORIZATION=f"Bearer {token_for(carol)}")
    other = TenantClient("acme")
    other.credentials(
        HTTP_AUTHORIZATION=f"Bearer {token_for(carol, factor='enrolled')}"
    )

    refused = other.post("/monitors/", MONITOR_PAYLOAD, format="json")

    assert (refused.status_code, refused.json()) == (403, NOT_PROVEN)
    assert proven.post("/monitors/", MONITOR_PAYLOAD, format="json").status_code == 201
