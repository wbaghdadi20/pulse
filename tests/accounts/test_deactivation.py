"""make deactivate-user: nobody logs in to the account again, and it leaves every
organization (docs/adr/0014)."""

from io import StringIO
from typing import Any

import pytest
from django.core.management import call_command
from django.core.management.base import CommandError

from accounts import password_reset, recovery, services
from accounts.errors import (
    InvalidCredentials,
    InvalidRefreshToken,
    NoAccountToRecover,
)
from accounts.models import PasswordReset, Session, User
from audit.models import AuditEvent
from core.db import database_clock
from monitors import services as monitors
from monitors.models import Monitor
from orgs import departures, invites
from orgs.errors import (
    InvalidInvite,
    NoActiveMemberWithEmail,
    RestoreRefusal,
    RestoreRefused,
)
from orgs.members import active_member_with_email
from orgs.models import Membership, OperatorEvent
from orgs.policy import SecondFactor
from orgs.services import plan_operator_restore
from teams.models import TeamMember, TeamRole
from tests.conftest import (
    TenantClient,
    client_for,
    contact_problems,
    create_api_key,
    create_monitor,
    create_team,
    handed,
    mark_deleted,
    membership_of,
    owner_problems,
    team_member_problems,
)
from tests.orgs.conftest import logged_in

pytestmark = pytest.mark.django_db

EMAIL = "carol@example.com"
PASSWORD = "a long passphrase only carol knows"
OWNER, ADMIN = Membership.Role.OWNER, Membership.Role.ADMIN


@pytest.fixture
def carol() -> User:
    return User.objects.create_user(EMAIL, PASSWORD)


@pytest.fixture
def owners(acme, globex) -> None:
    membership_of(User.objects.create_user("alice@example.com"), acme, OWNER)
    membership_of(User.objects.create_user("gina@example.com"), globex, OWNER)


def deactivate(email: str = EMAIL) -> str:
    out = StringIO()
    call_command(
        "deactivate_user",
        email,
        "--operator",
        "Ops Dan",
        "--ran-by",
        "dan",
        stdout=out,
    )
    return out.getvalue()


def log_in(password: str) -> Any:
    """With no token: the revoked one of an earlier login would answer 401 itself."""
    return TenantClient().post(
        "/login", {"email": EMAIL, "password": password}, format="json"
    )


def every_rule_holds() -> bool:
    return contact_problems() == team_member_problems() == owner_problems() == []


def test_the_person_leaves_every_organization(carol, owners, acme, globex):
    monitor_ids = {}
    for org in (acme, globex):
        with org:
            membership = membership_of(carol, org, ADMIN)
            create_team("ERP", {membership: TeamRole.LEAD})
            monitor_ids[org.slug] = create_monitor(membership).pk

    output = deactivate(f" {EMAIL.upper()} ")

    assert output == (
        f"Deactivated {EMAIL}; sessions ended: 0\n"
        f"Left: acme ({acme.public_id}), globex ({globex.public_id})\n"
    )
    assert not Membership.objects.filter(user=carol).exists()
    assert Membership.objects.filter(former_user=carol).count() == 2
    assert not Membership.objects.filter(removed_by__isnull=False).exists()
    for org in (acme, globex):
        with org:
            assert Monitor.objects.get().contact_id is None
            assert not TeamMember.objects.exists()
            assert [pk for pk, _ in monitors.claim_due_monitors()] == [
                monitor_ids[org.slug]
            ]
            assert set(AuditEvent.objects.values_list("action", "actor_email")) == {
                ("member.deactivated", "system"),
                ("monitor.contact_cleared", "system"),
                ("team.member_removed", "system"),
            }
    assert every_rule_holds()


def test_the_owner_finds_their_api_keys_by_their_email(carol, owners, acme):
    hers = membership_of(carol, acme, ADMIN)
    create_api_key("member", created_by=hers)

    deactivate()

    owner = logged_in(Membership.objects.get(organization=acme, role=OWNER))
    (listed,) = owner.get("/api-keys/").json()["results"]
    assert listed["created_by"] == {"id": hers.pk, "email": EMAIL}


def test_nobody_logs_in_to_the_account_again(carol, owners, acme):
    membership_of(carol, acme, ADMIN)
    assert log_in(PASSWORD).status_code == 200
    client = client_for(carol)
    issued = services.start_session(carol)

    output = deactivate()

    assert "sessions ended: 3" in output
    for path in ("/monitors/", "/me/organizations"):
        response = client.get(path)
        assert response.status_code == 401
        assert response.json() == {"detail": "Invalid or expired token."}
    with pytest.raises(InvalidRefreshToken):
        services.refresh(issued.refresh_token)
    answers = [log_in(password) for password in (PASSWORD, "a wrong password")]
    assert [answer.status_code for answer in answers] == [401, 401]
    assert answers[0].json() == answers[1].json()
    assert not Session.objects.filter(user=carol, revoked_at=None).exists()


def test_a_password_checked_just_before_opens_no_session(carol, owners):
    checked = User.objects.get(pk=carol.pk)
    deactivate()

    with pytest.raises(InvalidCredentials):
        services.start_session(checked)


def test_the_previous_release_opens_it_to_nobody_either(carol, owners, mail_on):
    """It does not read is_active: to it, every account is active."""
    assert log_in(PASSWORD).status_code == 200
    deactivate()
    User.objects.filter(pk=carol.pk).update(is_active=True)

    assert log_in(PASSWORD).status_code == 401
    assert password_reset._mint(carol.pk, database_clock()) is None
    with pytest.raises(NoAccountToRecover):
        recovery.lock_account(EMAIL)


def test_neither_a_reset_link_nor_a_recovery_proof_opens_it(carol, owners, mail_on):
    before = password_reset._mint(carol.pk, database_clock())
    assert before is not None

    deactivate()

    assert not PasswordReset.objects.exists()
    assert password_reset._mint(carol.pk, database_clock()) is None
    with pytest.raises(NoAccountToRecover):
        recovery.issue(EMAIL, "Ops Dan", "dan")


@pytest.fixture
def mail_on(settings):
    settings.PULSE_EMAIL_HOST = "smtp.relay.test"
    settings.PULSE_EMAIL_FROM = "Pulse <alerts@pulse.test>"
    settings.PULSE_PUBLIC_URL = "https://pulse.example.com"


def test_they_are_no_contact_and_join_nothing_from_the_account_closing_on(
    carol, owners, acme
):
    """Before their memberships end too: a run stopped between the two."""
    membership_of(carol, acme, ADMIN)
    User.objects.filter(pk=carol.pk).update(is_active=False)

    assert log_in(PASSWORD).status_code == 401
    with pytest.raises(NoActiveMemberWithEmail):
        active_member_with_email(EMAIL)

    alice = Membership.objects.get(user__email="alice@example.com")
    new = invites.create_invite(
        alice,
        EMAIL,
        Membership.Role.MEMBER,
        recent_password=True,
        factor=SecondFactor.PROVEN,
    )
    with pytest.raises(InvalidInvite):
        invites.accept_invite(carol, handed(new))


def test_an_older_invite_does_not_work_were_the_account_active_again(
    carol, owners, acme
):
    """The account alone refuses it while closed; the invite must be revoked too."""
    alice = Membership.objects.get(user__email="alice@example.com")
    older = invites.create_invite(
        alice, EMAIL, ADMIN, recent_password=True, factor=SecondFactor.PROVEN
    )
    membership_of(carol, acme, Membership.Role.MEMBER)

    deactivate()
    User.objects.filter(pk=carol.pk).update(is_active=True)

    with pytest.raises(InvalidInvite):
        invites.accept_invite(carol, handed(older))


def test_an_invite_they_made_stops_working_with_the_account(carol, owners, acme):
    """Before it is revoked with their membership: a run stopped between the two."""
    made = invites.create_invite(
        membership_of(carol, acme, ADMIN),
        "dave@example.com",
        Membership.Role.MEMBER,
        recent_password=True,
        factor=SecondFactor.PROVEN,
    )
    dave = User.objects.create_user("dave@example.com", password=PASSWORD)
    User.objects.filter(pk=carol.pk).update(is_active=False)

    with pytest.raises(InvalidInvite):
        invites.accept_invite(dave, handed(made))

    assert not Membership.objects.filter(user=dave).exists()


def test_the_owner_of_active_organizations_is_refused_naming_them(
    carol, owners, acme, globex
):
    acme.memberships.all().delete()
    membership_of(carol, acme, OWNER)
    membership_of(carol, globex, ADMIN)

    with pytest.raises(CommandError, match=r"It owns acme: .*Nothing changed\."):
        deactivate()

    carol.refresh_from_db()
    assert carol.is_active
    assert Membership.objects.active().filter(user=carol).count() == 2
    assert not OperatorEvent.objects.filter(action="user.deactivated").exists()


def test_the_owner_of_a_deleted_organization_can_be_and_it_stays_deleted(carol, acme):
    """Nobody is made its owner in their place: its restore is refused, and the
    purge takes it at its time."""
    with acme:
        create_monitor(membership_of(carol, acme, OWNER))
    mark_deleted(acme)

    deactivate()

    assert not Membership.objects.active().filter(organization=acme).exists()
    with pytest.raises(RestoreRefused) as refused:
        plan_operator_restore(acme.public_id)
    assert refused.value.outcome == RestoreRefusal.NO_OWNER
    assert contact_problems() == []


def test_a_run_stopped_partway_is_finished_by_the_next(
    carol, owners, acme, globex, monkeypatch
):
    for org in (acme, globex):
        membership_of(carol, org, ADMIN)
    end = departures.end_for_deactivation

    def stops_at_globex(pk: int) -> str | None:
        if Membership.objects.get(pk=pk).organization == globex:
            raise ConnectionError("the operator's terminal closed")
        return end(pk)

    monkeypatch.setattr(departures, "end_for_deactivation", stops_at_globex)
    with pytest.raises(ConnectionError):
        deactivate()
    monkeypatch.undo()

    assert deactivate() == (
        f"{EMAIL} was already deactivated\nLeft: globex ({globex.public_id})\n"
    )
    assert deactivate() == (f"{EMAIL} was already deactivated\nLeft: no organization\n")
    with acme:
        assert AuditEvent.objects.count() == 1
    assert OperatorEvent.objects.filter(action="user.deactivated").count() == 1


def test_the_operator_log_names_the_account_by_id(carol, owners):
    deactivate()

    entry = OperatorEvent.objects.get(action="user.deactivated")
    assert (entry.actor, entry.ran_by) == ("Ops Dan", "dan")
    assert entry.changes == {"user_id": carol.pk, "sessions_ended": 0}


def test_an_unknown_email_is_refused(owners):
    with pytest.raises(CommandError, match=r"No account has this email\."):
        deactivate("nobody@example.com")
