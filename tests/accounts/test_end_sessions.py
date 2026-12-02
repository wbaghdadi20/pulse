"""make end-sessions: every open session ends, once, and nothing else changes."""

from datetime import timedelta
from io import StringIO

import pytest
from django.core.management import call_command
from django.utils import timezone

from accounts import services
from accounts.models import AccountEvent, Session, User
from tests.conftest import TenantClient, membership_of

pytestmark = pytest.mark.django_db


def works(access_token: str) -> bool:
    client = TenantClient()
    client.credentials(HTTP_AUTHORIZATION=f"Bearer {access_token}")
    return client.get("/monitors/").status_code == 200


def test_every_open_session_ends_and_its_tokens_stop(anon, caplog):
    alice, bob = (User.objects.create_user(f"{n}@example.com") for n in ("a", "b"))
    for person in (alice, bob):
        membership_of(person)
    laptop, phone = services.start_session(alice), services.start_session(alice)
    bobs = services.start_session(bob)
    out = StringIO()

    call_command("end_sessions", stdout=out)

    assert out.getvalue() == "Sessions ended: 3\n"
    assert not Session.objects.filter(revoked_at__isnull=True).exists()
    assert not any(works(i.access_token) for i in (laptop, phone, bobs))
    refreshed = anon.post("/token/refresh", {"refresh_token": phone.refresh_token})
    assert refreshed.status_code == 401
    # Account events record what a person did; an operator's run is in the log.
    assert set(AccountEvent.objects.values_list("action", flat=True)) == {"login"}
    (line,) = [r for r in caplog.records if r.name == "accounts.services"]
    assert line.levelname == "WARNING"
    assert line.getMessage() == "every open session ended: 3"


def test_an_ended_session_is_left_as_it_was_and_a_second_run_ends_nothing():
    alice = User.objects.create_user("a@example.com")
    services.start_session(alice)
    services.start_session(alice, now=timezone.now() - timedelta(days=31))
    call_command("end_sessions", stdout=StringIO())
    revoked_at = set(Session.objects.values_list("revoked_at", flat=True))
    out = StringIO()

    call_command("end_sessions", stdout=out)

    assert out.getvalue() == "Sessions ended: 0\n"
    assert set(Session.objects.values_list("revoked_at", flat=True)) == revoked_at
    assert None in revoked_at, "the expired session is left unrevoked"
