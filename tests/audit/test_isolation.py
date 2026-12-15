"""An organization's entries are in its schema alone: never in another's, the
template's or public."""

import pytest

from accounts.models import User
from audit.models import AuditEvent
from orgs import invites
from orgs.models import Membership
from orgs.policy import SecondFactor
from orgs.template import TEMPLATE_SCHEMA
from orgs.tenancy import in_schema
from tests.conftest import client_for, create_monitor, membership_of

pytestmark = pytest.mark.django_db

SAME_ID = 424242


def targets() -> list[tuple[str, int | None, str]]:
    return list(
        AuditEvent.objects.order_by("id").values_list(
            "target_type", "target_id", "actor_email"
        )
    )


def test_the_same_monitor_id_changed_in_two_organizations_leaves_one_entry_in_each(
    api, user, globex
):
    create_monitor(id=SAME_ID)
    with globex:
        gina = User.objects.create_user("gina@example.com")
        membership_of(gina, globex, Membership.Role.OWNER)
        create_monitor(contact=None, id=SAME_ID)

    acme_answer = api.patch(f"/monitors/{SAME_ID}/", {"name": "acme's"}, format="json")
    globex_answer = client_for(gina, "globex").patch(
        f"/monitors/{SAME_ID}/", {"name": "globex's"}, format="json"
    )

    assert (acme_answer.status_code, globex_answer.status_code) == (200, 200)
    assert targets() == [("monitor", SAME_ID, user.email)]
    with globex:
        assert targets() == [("monitor", SAME_ID, "gina@example.com")]
        (changes,) = AuditEvent.objects.values_list("changes", flat=True)
        assert changes["name"]["after"] == "globex's"
    with in_schema(TEMPLATE_SCHEMA):
        assert targets() == []


def test_a_member_of_another_organization_changes_nothing_here_and_writes_nothing(
    user, globex
):
    create_monitor(id=SAME_ID)
    with globex:
        gina = User.objects.create_user("gina@example.com")
        membership_of(gina, globex, Membership.Role.OWNER)

    answer = client_for(gina, "acme").patch(
        f"/monitors/{SAME_ID}/", {"name": "x"}, format="json"
    )

    assert answer.status_code == 404
    assert targets() == []
    with globex:
        assert targets() == []


def test_signing_up_with_an_invite_writes_in_the_inviting_organization_only(
    anon, acme, globex
):
    with globex:
        gina = membership_of(User.objects.create_user("gina@example.com"), globex)
        token = invites.create_invite(
            gina,
            "dan@example.com",
            Membership.Role.MEMBER,
            recent_password=True,
            factor=SecondFactor.PROVEN,
        ).token
        before = len(targets())

    answer = anon.post(
        "/signup",
        {
            "email": "dan@example.com",
            "password": "a long passphrase",
            "invite_token": token,
        },
        format="json",
    )

    assert answer.status_code == 201
    with globex:
        assert [action for action, *_ in actions()[before:]] == ["member.joined"]
    assert targets() == []
    with in_schema(TEMPLATE_SCHEMA):
        assert targets() == []


def actions() -> list[tuple[str, str]]:
    return list(AuditEvent.objects.order_by("id").values_list("action", "actor_email"))
