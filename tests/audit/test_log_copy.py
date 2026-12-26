"""Each entry is also one `audit_event` line, for a copy of the log kept outside the
database (docs/adr/0044)."""

import json
from datetime import UTC, datetime
from decimal import Decimal

import pytest
from django.db import transaction

from audit.actions import Action
from audit.models import AuditEvent
from audit.recording import SYSTEM, Target, record
from core import logs
from orgs.policy import Actor, SecondFactor
from tests.conftest import create_api_key

from .conftest import REQUEST_ID, only_entry, person

WINDOW_END = datetime(2030, 1, 2, 3, 4, 5, tzinfo=UTC)


@pytest.fixture
def lines(logged, django_capture_on_commit_callbacks):
    """What `work` logs as audit events, once its transaction has committed."""

    def of(work):
        with django_capture_on_commit_callbacks(execute=True):
            work()
        return [line for line in logged() if line["message"] == "audit_event"]

    return of


def test_an_entry_is_one_line_naming_people_by_id(membership, lines):
    bob = person("bob@example.com")
    token = logs.request_id.set(REQUEST_ID)
    try:
        (line,) = lines(
            lambda: record(
                Actor.of(membership, SecondFactor.PROVEN),
                Action.MEMBER_PROMOTED,
                Target.member(bob),
                before={"role": "member"},
                after={"role": "admin"},
                subject=bob,
            )
        )
    finally:
        logs.request_id.reset(token)

    entry = only_entry()
    stored = AuditEvent.objects.get()
    emails = {"actor_email", "subject_email"}
    assert {name: line[name] for name in entry if name not in emails} == {
        name: value for name, value in entry.items() if name not in emails
    }
    assert line["subject_id"] == bob.user_id
    assert line["actor_key"] is None
    assert "@" not in json.dumps(line)
    assert line["audit_event_id"] == stored.pk
    assert datetime.fromisoformat(line["at"]) == stored.at
    assert line["changes_withheld"] == []
    assert line["organization"] == "acme"


def test_a_key_is_named_by_its_prefix_and_pulse_by_its_role(membership, lines):
    key, _ = create_api_key()

    by_key, by_pulse = lines(
        lambda: [
            record(actor, Action.TEAM_CREATED, Target.team(1), after={"team_id": 1})
            for actor in (Actor.of_key(key), SYSTEM)
        ]
    )

    assert (by_key["actor_id"], by_key["actor_key"]) == (None, key.prefix)
    assert (by_pulse["actor_key"], by_pulse["actor_role"]) == (None, "system")


def test_someone_invited_who_has_no_account_is_named_by_the_invite(membership, lines):
    (line,) = lines(
        lambda: record(
            SYSTEM,
            Action.INVITE_CREATED,
            Target("invite", 8),
            after={"email": "dan@example.com", "role": "member"},
            subject="dan@example.com",
        )
    )

    assert (line["target_id"], line["subject_id"]) == (8, None)
    assert "@" not in json.dumps(line)


def test_text_someone_typed_is_named_never_logged(membership, lines):
    (line,) = lines(
        lambda: record(
            Actor.of(membership, SecondFactor.PROVEN),
            Action.DESTINATION_UPDATED,
            Target("destination", 3),
            before={"name": "Carol's phone", "config": {"to": "carol@example.com"}},
            after={"name": "On call", "config": {"to": "dan@example.com"}},
        )
    )

    assert line["changes_withheld"] == ["config", "name"]
    assert line["changes"] == {}
    for typed in ("Carol", "carol@", "On call", "dan@"):
        assert typed not in json.dumps(line)


def test_a_text_field_nobody_has_judged_is_withheld(membership, lines):
    (line,) = lines(
        lambda: record(
            SYSTEM,
            Action.TEAM_CREATED,
            Target.team(1),
            after={"a_field_added_later": "0100 555 0100"},
        )
    )

    assert line["changes_withheld"] == ["a_field_added_later"]
    assert "555" not in json.dumps(line)


def test_numbers_times_ids_and_fixed_words_are_logged(membership, lines):
    after = {
        "interval_s": 60,
        "is_public": True,
        "availability_target": Decimal("99.9"),
        "maintenance_until": WINDOW_END,
        "closed_incidents": [4, 5],
        "contact_id": None,
        "method": "GET",
    }

    (line,) = lines(
        lambda: record(SYSTEM, Action.MONITOR_CREATED, Target("monitor", 3), {}, after)
    )

    assert line["changes"] == only_entry()["changes"]
    assert set(line["changes"]) == set(after)
    assert line["changes_withheld"] == []


def test_a_change_rolled_back_logs_nothing(membership, lines):
    def undone():
        with transaction.atomic():
            record(SYSTEM, Action.TEAM_CREATED, Target.team(1), after={"name": "ERP"})
            transaction.set_rollback(True)

    assert lines(undone) == []


def test_a_change_that_changed_nothing_logs_nothing(membership, lines):
    same = {"name": "ERP"}

    assert (
        lines(lambda: record(SYSTEM, Action.TEAM_UPDATED, Target.team(1), same, same))
        == []
    )
