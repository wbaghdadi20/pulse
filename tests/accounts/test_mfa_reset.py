"""make mfa-reset: the operator removes a person's second factor, once acksession has
checked it is them (docs/adr/0056-mfa.md). Every session ends, the account and the
operator log record it, the person is mailed, and their next change as an owner or
admin asks for a new factor."""

import logging
from datetime import timedelta
from io import StringIO
from typing import Any

import kombu.exceptions
import pytest
from django.core.management import call_command
from django.core.management.base import CommandError
from django.utils import timezone

from accounts import mfa, services, tasks
from accounts.models import AccountEvent, MfaFactor, MfaRecoveryCode, Session, User
from orgs.models import Membership, OperatorEvent
from tests.conftest import (
    MONITOR_PAYLOAD,
    TenantClient,
    enrol,
    membership_of,
    token_for,
    totp,
)

pytestmark = pytest.mark.django_db

EMAIL = "carol@acme.example"
PASSWORD = "a long passphrase only carol knows"
NO_ACCOUNT = "No account that can log in has this email."


@pytest.fixture
def carol() -> User:
    user = User.objects.create_user(EMAIL, PASSWORD)
    membership_of(user, role=Membership.Role.ADMIN)
    return user


@pytest.fixture
def notices(monkeypatch) -> list[tuple[Any, ...]]:
    sent: list[tuple[Any, ...]] = []
    monkeypatch.setattr(tasks.send_mfa_notice, "delay", lambda *a: sent.append(a))
    return sent


def reset(email: str = EMAIL) -> str:
    out = StringIO()
    call_command(
        "reset_mfa",
        email,
        "--operator",
        "Ops Dan",
        "--ran-by",
        "dan",
        stdout=out,
    )
    return out.getvalue()


def test_it_removes_the_factor_and_codes_and_ends_every_session(
    carol, notices, django_capture_on_commit_callbacks
):
    token_for(carol)
    token_for(carol)
    mfa.new_recovery_codes(carol.pk, carol.created_at)

    with django_capture_on_commit_callbacks(execute=True):
        output = reset()

    assert output == f"Second factor reset for {EMAIL}; sessions ended: 2\n"
    assert not MfaFactor.objects.filter(user=carol).exists()
    assert not MfaRecoveryCode.objects.filter(user=carol).exists()
    assert not Session.objects.filter(user=carol, revoked_at__isnull=True).exists()


def test_an_expired_session_is_not_counted_as_ended(carol, notices):
    enrol(carol)
    services.start_session(carol, now=timezone.now() - timedelta(days=31))
    token_for(carol)

    output = reset()

    assert output == f"Second factor reset for {EMAIL}; sessions ended: 1\n"
    entry = OperatorEvent.objects.get(action="mfa.reset")
    assert entry.changes == {"user_id": carol.pk, "sessions_ended": 1}


def test_the_tokens_of_a_session_from_before_are_refused_after(carol, notices, anon):
    enrol(carol)
    before = services.start_session(carol)

    reset()

    client = TenantClient("acme")
    client.credentials(HTTP_AUTHORIZATION=f"Bearer {before.access_token}")
    assert client.get("/monitors/").status_code == 401
    refreshed = anon.post("/token/refresh", {"refresh_token": before.refresh_token})
    assert refreshed.status_code == 401


def test_it_records_an_account_event_and_an_operator_entry_and_mails_the_person(
    carol, notices, django_capture_on_commit_callbacks
):
    token_for(carol)

    with django_capture_on_commit_callbacks(execute=True):
        reset()

    event = AccountEvent.objects.get(
        user=carol, action=AccountEvent.Action.MFA_RESET_BY_OPERATOR
    )
    entry = OperatorEvent.objects.get(action="mfa.reset")
    assert (entry.actor, entry.ran_by, entry.organization_id) == (
        "Ops Dan",
        "dan",
        None,
    )
    assert entry.changes == {"user_id": carol.pk, "sessions_ended": 1}
    assert notices == [(event.pk,)]


@pytest.mark.after_commit_may_fail
def test_it_prints_its_line_while_the_broker_is_down(
    carol, monkeypatch, caplog, django_capture_on_commit_callbacks
):
    enrol(carol)

    def broker_down(*args):
        raise kombu.exceptions.OperationalError("Error 111 connecting to redis:6379")

    monkeypatch.setattr(tasks.send_mfa_notice, "delay", broker_down)

    with django_capture_on_commit_callbacks(execute=True):
        output = reset()

    assert output == f"Second factor reset for {EMAIL}; sessions ended: 0\n"
    assert not MfaFactor.objects.filter(user=carol).exists()
    assert AccountEvent.objects.filter(
        user=carol, action=AccountEvent.Action.MFA_RESET_BY_OPERATOR
    ).exists()
    assert [r.getMessage() for r in caplog.records if r.levelno == logging.ERROR] == [
        "after_commit_failed: accounts.mfa_notices.queue.<locals>.<lambda> OperationalError"
    ]


def test_it_logs_a_warning_naming_who_reset_it(carol, notices, caplog):
    enrol(carol)
    caplog.set_level(logging.INFO)

    reset()

    (record,) = [r for r in caplog.records if r.getMessage() == "second factor reset"]
    assert record.levelno == logging.WARNING
    assert (record.operator, record.ran_by, record.user_id) == (
        "Ops Dan",
        "dan",
        carol.pk,
    )
    assert record.sessions_ended == 0


def test_the_next_change_as_an_admin_asks_for_a_new_factor(carol, notices):
    token_for(carol)
    reset()
    logged_in = TenantClient().post(
        "/login", {"email": EMAIL, "password": PASSWORD}, format="json"
    )
    client = TenantClient("acme")
    client.credentials(HTTP_AUTHORIZATION=f"Bearer {logged_in.json()['access_token']}")

    response = client.post("/monitors/", MONITOR_PAYLOAD, format="json")

    assert response.status_code == 403
    assert response.json()["code"] == "mfa_enrollment_required"


def test_a_login_waiting_for_its_code_cannot_finish_after_the_reset(carol, notices):
    enrol(carol)
    waiting = TenantClient().post(
        "/login", {"email": EMAIL, "password": PASSWORD}, format="json"
    )
    assert waiting.json()["code"] == "mfa_code_required"

    reset()
    finished = TenantClient().post(
        "/login/mfa",
        {"challenge": waiting.json()["challenge"], "code": totp()},
        format="json",
    )

    assert finished.status_code == 401
    assert finished.json()["code"] == "mfa_challenge_expired"


def test_a_second_run_changes_nothing(carol, notices):
    token_for(carol)
    reset()
    events = AccountEvent.objects.count()
    entries = OperatorEvent.objects.count()

    with pytest.raises(CommandError, match="This account has no second factor."):
        reset()

    assert AccountEvent.objects.count() == events
    assert OperatorEvent.objects.count() == entries


def test_an_unknown_email_changes_nothing(carol, notices):
    enrol(carol)

    with pytest.raises(CommandError, match=NO_ACCOUNT):
        reset("nobody@acme.example")

    assert MfaFactor.objects.filter(user=carol).exists()
    assert not OperatorEvent.objects.filter(action="mfa.reset").exists()


def test_another_case_of_the_email_is_the_same_account(carol, notices):
    enrol(carol)

    assert reset(" Carol@ACME.example").startswith(f"Second factor reset for {EMAIL};")
    assert not MfaFactor.objects.filter(user=carol).exists()


def test_the_operators_name_is_one_short_line(carol, notices):
    enrol(carol)

    with pytest.raises(CommandError, match="--operator"):
        call_command("reset_mfa", EMAIL, "--operator", "two\nlines", "--ran-by", "dan")

    assert MfaFactor.objects.filter(user=carol).exists()
