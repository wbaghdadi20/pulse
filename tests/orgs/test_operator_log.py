"""The operator log: organizations created, recovery proofs issued and ended, every
session ended; kept after an organization's schema is gone, read with operator_log."""

import hashlib
import json
import re
from datetime import UTC, datetime
from io import StringIO
from pathlib import Path

import pytest
from django.core.management import CommandError, call_command
from django.core.serializers.json import DjangoJSONEncoder
from django.db import connection
from psycopg import sql

from accounts import recovery
from accounts.models import User
from orgs import onboarding, operator_log, services
from orgs.models import OperatorEvent, Organization
from orgs.operator_log import OperatorAction
from tests.accounts.test_signup_organization import SIGNUP
from tests.conftest import delete_with_events, handed

pytestmark = pytest.mark.starts_in_public

ROOT = Path(__file__).resolve().parents[2]

FIELDS = (
    "actor",
    "ran_by",
    "action",
    "organization_id",
    "organization_slug",
    "changes",
    "request_id",
)


def events() -> list[dict[str, object]]:
    return list(OperatorEvent.objects.order_by("at", "id").values(*FIELDS))


def new_events(before: set[int]) -> list[dict[str, object]]:
    return [
        e
        for e in OperatorEvent.objects.exclude(pk__in=before)
        .order_by("at", "id")
        .values(*FIELDS)
    ]


@pytest.fixture
def before(db) -> set[int]:
    """The events committed tests left, which these tests do not count."""
    return set(OperatorEvent.objects.values_list("pk", flat=True))


def test_creating_an_organization_names_who_did_it(before):
    org = services.create_organization("Initech", "initech", by="seed_demo")

    assert new_events(before) == [
        {
            "actor": "seed_demo",
            "ran_by": "",
            "action": "organization.created",
            "organization_id": org.pk,
            "organization_slug": "initech",
            "changes": {"name": "Initech", "slug": "initech"},
            "request_id": "",
        }
    ]


@pytest.mark.usefixtures("open_signup")
def test_signup_is_the_actor_and_the_owner_is_kept_by_account_id_only(anon, before):
    response = anon.post(
        "/signup", SIGNUP, format="json", HTTP_X_REQUEST_ID="req-signup-1"
    )

    assert response.status_code == 201
    owner = User.objects.get(email=SIGNUP["email"])
    org = Organization.objects.get(slug="initech")
    (event,) = new_events(before)
    assert event == {
        "actor": "signup",
        "ran_by": "",
        "action": "organization.created",
        "organization_id": org.pk,
        "organization_slug": "initech",
        "changes": {"name": "Initech", "slug": "initech", "owner_user_id": owner.pk},
        "request_id": "req-signup-1",
    }
    assert SIGNUP["email"] not in json.dumps(event)


@pytest.mark.usefixtures("open_signup")
def test_a_refused_signup_writes_no_event(anon, before):
    services.create_organization("Taken", "initech", by="test")
    known = set(OperatorEvent.objects.values_list("pk", flat=True))

    response = anon.post("/signup", SIGNUP, format="json")

    assert response.status_code == 409
    assert new_events(known) == []


def test_issuing_a_recovery_proof_names_the_operator_and_the_login(before):
    user = User.objects.create_user("bob@example.com", "a long passphrase")

    issued = recovery.issue("bob@example.com", "Ops Carol", "carol")

    (event,) = new_events(before)
    assert {k: event[k] for k in ("actor", "ran_by", "action")} == {
        "actor": "Ops Carol",
        "ran_by": "carol",
        "action": "recovery.issued",
    }
    assert event["organization_id"] is None
    assert event["changes"] == {
        "user_id": user.pk,
        "proof_id": issued.proof_id,
        "expires_at": DjangoJSONEncoder().default(issued.expires_at),
    }
    text = json.dumps(event)
    assert issued.proof not in text
    assert hashlib.sha256(issued.proof.encode()).hexdigest() not in text
    assert "bob@example.com" not in text


def test_ending_a_live_proof_is_an_event_and_ending_none_is_not(before):
    user = User.objects.create_user("bob@example.com", "a long passphrase")
    recovery.issue("bob@example.com", "Ops Carol", "carol")

    assert recovery.end("bob@example.com", "Ops Dave", "dave") == 1
    assert recovery.end("bob@example.com", "Ops Dave", "dave") == 0

    assert [(e["action"], e["actor"], e["changes"]) for e in new_events(before)] == [
        ("recovery.issued", "Ops Carol", new_events(before)[0]["changes"]),
        ("recovery.ended", "Ops Dave", {"user_id": user.pk, "proofs_ended": 1}),
    ]


def test_ending_every_session_names_the_operator(before):
    call_command(
        "end_sessions",
        "--operator",
        "Ops Carol",
        "--ran-by",
        "carol",
        stdout=StringIO(),
    )

    (event,) = new_events(before)
    assert (event["action"], event["actor"], event["ran_by"]) == (
        "sessions.ended",
        "Ops Carol",
        "carol",
    )
    assert event["changes"] == {"sessions_ended": 0}


def test_without_an_operators_name_the_login_is_the_actor(before):
    call_command("end_sessions", "--ran-by", "carol", stdout=StringIO())

    (event,) = new_events(before)
    assert (event["actor"], event["ran_by"]) == ("carol", "carol")


def test_make_passes_the_operator_in_the_environment(before, monkeypatch):
    monkeypatch.setenv("PULSE_OPERATOR", "Ops Carol")
    monkeypatch.setenv("PULSE_RAN_BY", "carol")

    call_command("end_sessions", stdout=StringIO())

    (event,) = new_events(before)
    assert (event["actor"], event["ran_by"]) == ("Ops Carol", "carol")


def test_the_options_win_over_the_environment(before, monkeypatch):
    monkeypatch.setenv("PULSE_OPERATOR", "Ops Carol")
    monkeypatch.setenv("PULSE_RAN_BY", "carol")

    call_command(
        "end_sessions", "--operator", "Ops Dan", "--ran-by", "dan", stdout=StringIO()
    )

    (event,) = new_events(before)
    assert (event["actor"], event["ran_by"]) == ("Ops Dan", "dan")


def test_make_end_sessions_gives_the_command_no_option():
    """The api may run the release before this one, whose end_sessions takes none:
    after a rollback (docs/RESTORE.md, A0), its A7 must still end every session."""
    makefile = (ROOT / "Makefile").read_text()
    (recipe,) = re.findall(r"^end-sessions:.*\n\t(.*)$", makefile, re.M)

    assert recipe.endswith("python manage.py end_sessions"), recipe
    assert "$(OPERATOR_ENV)" in recipe


def test_an_operator_name_on_two_lines_is_refused(before):
    with pytest.raises(CommandError, match="--operator"):
        call_command("end_sessions", "--operator", "Ops\nCarol", stdout=StringIO())

    assert new_events(before) == []


def test_outside_a_transaction_it_refuses(committed):
    with pytest.raises(RuntimeError, match="transaction"):
        operator_log.record(
            "Ops Carol",
            OperatorAction.SESSIONS_ENDED,
            organization=None,
            changes={},
        )


def test_the_event_outlives_the_organizations_schema(before):
    org = services.create_organization("Initech", "initech", by="test")
    with connection.cursor() as cursor:
        cursor.execute(
            sql.SQL("DROP SCHEMA {} CASCADE").format(sql.Identifier(org.schema_name))
        )
    Organization.objects.filter(pk=org.pk).delete()
    out = StringIO()

    call_command("operator_log", "--org", "initech", stdout=out)

    (line,) = out.getvalue().splitlines()
    assert "organization.created  initech  actor=test" in line


def test_the_log_is_read_oldest_first_one_line_each(before):
    delete_with_events(OperatorEvent.objects.all())
    services.create_organization("Initech", "initech", by="test")
    services.create_organization("Umbrella", "umbrella", by="seed_demo")
    out = StringIO()

    call_command("operator_log", stdout=out)

    first, second = out.getvalue().splitlines()
    assert first.split("  ")[1:3] == ["organization.created", "initech"]
    assert second.split("  ")[1:3] == ["organization.created", "umbrella"]
    at = datetime.fromisoformat(first.split("  ")[0])
    assert at.tzinfo == UTC
    assert first.endswith('{"name":"Initech","slug":"initech"}')
    assert "actor=test ran_by=" in first


def test_the_log_filters_by_organization_and_day(before):
    delete_with_events(OperatorEvent.objects.all())
    services.create_organization("Initech", "initech", by="test")
    OperatorEvent.objects.create(
        actor="test",
        action="organization.created",
        organization_slug="umbrella",
        changes={},
        at=datetime(2020, 1, 1, tzinfo=UTC),
    )

    def lines(*args: str) -> list[str]:
        out = StringIO()
        call_command("operator_log", *args, stdout=out)
        return out.getvalue().splitlines()

    assert len(lines("--org", "umbrella")) == 1
    assert len(lines("--org", "nobody")) == 0
    (line,) = lines("--since", "2021-01-01")
    assert "initech" in line
    assert len(lines("--since", "2020-01-01")) == 2


def test_a_day_that_is_not_one_is_refused(db):
    with pytest.raises(CommandError, match="YYYY-MM-DD"):
        call_command("operator_log", "--since", "yesterday", stdout=StringIO())


def test_the_log_shows_an_owner_invitation_issued_and_an_organization_dropped(before):
    delete_with_events(OperatorEvent.objects.all())
    made = onboarding.create_with_owner_invite(
        "Initech", "initech", "carol@globex.test", operator="Ops Dan", ran_by="dan"
    )
    onboarding.drop_unclaimed("initech", operator="Ops Dan", ran_by="dan", confirm=True)
    out = StringIO()

    call_command("operator_log", "--org", "initech", stdout=out)

    created, issued, dropped = out.getvalue().splitlines()
    assert created.split("  ")[1:3] == ["organization.created", "initech"]
    assert issued.split("  ")[1:3] == ["owner_invite.issued", "initech"]
    assert dropped.split("  ")[1:3] == ["organization.dropped_unclaimed", "initech"]
    assert "actor=Ops Dan ran_by=dan" in issued
    assert f'"invite_id":{made.invite.invite.pk}' in issued
    assert f'"public_id":"{made.organization.public_id}"' in dropped
    for line in (created, issued, dropped):
        assert "carol" not in line
        assert handed(made.invite) not in line
