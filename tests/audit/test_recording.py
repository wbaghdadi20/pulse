"""record(): what an entry holds, and when it refuses."""

from datetime import UTC, datetime

import pytest
from django.core.serializers.json import DjangoJSONEncoder
from django.db import transaction
from django.utils import timezone

from audit import recording
from audit.actions import Action
from audit.models import AuditEvent
from audit.recording import SYSTEM, Target, record
from core import logs
from orgs.models import Membership
from orgs.policy import Actor, SecondFactor
from orgs.tenancy import in_public
from teams.models import TeamRole
from tests.conftest import create_api_key, create_team, membership_of

from .conftest import REQUEST_ID, entries, only_entry

WINDOW_END = datetime(2030, 1, 2, 3, 4, 5, tzinfo=UTC)


def test_outside_a_transaction_it_refuses_and_writes_nothing(committed):
    actor = Actor("owner", {}, membership_id=1, factor=SecondFactor.PROVEN)

    with pytest.raises(RuntimeError, match="transaction"):
        record(actor, Action.TEAM_CREATED, Target.team(1), after={"name": "ERP"})

    assert not AuditEvent.objects.exists()


def test_in_public_it_refuses(membership):
    actor = Actor.of(membership, SecondFactor.PROVEN)

    with in_public(), pytest.raises(RuntimeError, match="schema"):
        record(actor, Action.TEAM_CREATED, Target.team(1), after={"name": "ERP"})


def test_only_the_fields_that_changed_are_kept(membership):
    record(
        Actor.of(membership, SecondFactor.PROVEN),
        Action.TEAM_UPDATED,
        Target.team(7),
        before={"name": "ERP", "degraded_latency_ms": 300},
        after={"name": "Billing", "degraded_latency_ms": 300},
    )

    assert only_entry()["changes"] == {"name": {"before": "ERP", "after": "Billing"}}


def test_an_update_that_changes_nothing_writes_nothing(membership):
    found = record(
        Actor.of(membership, SecondFactor.PROVEN),
        Action.TEAM_UPDATED,
        Target.team(7),
        before={"name": "ERP"},
        after={"name": "ERP"},
    )

    assert found is None
    assert entries() == []


def test_a_creation_keeps_its_values_as_after_and_a_deletion_as_before(membership):
    actor = Actor.of(membership, SecondFactor.PROVEN)
    record(actor, Action.TEAM_CREATED, Target.team(7), after={"name": "ERP"})
    record(actor, Action.TEAM_DELETED, Target.team(7), before={"name": "ERP"})

    assert [e["changes"] for e in entries()] == [
        {"name": {"after": "ERP"}},
        {"name": {"before": "ERP"}},
    ]


def test_a_time_is_kept_as_iso_text_and_a_list_as_a_json_array(membership):
    record(
        Actor.of(membership, SecondFactor.PROVEN),
        Action.MONITOR_UPDATED,
        Target("monitor", 3),
        before={"maintenance_until": None, "expected_status_codes": []},
        after={"maintenance_until": WINDOW_END, "expected_status_codes": [200, 204]},
    )

    assert only_entry()["changes"] == {
        "maintenance_until": {
            "before": None,
            "after": DjangoJSONEncoder().default(WINDOW_END),
        },
        "expected_status_codes": {"before": [], "after": [200, 204]},
    }


def test_a_person_is_kept_by_account_id_email_and_role(user, membership):
    record(
        Actor.of(membership, SecondFactor.PROVEN),
        Action.TEAM_CREATED,
        Target.team(7),
        after={},
    )

    entry = only_entry()
    assert (entry["actor_id"], entry["actor_email"], entry["actor_role"]) == (
        user.pk,
        user.email,
        "owner",
    )
    assert entry["actor_team_role"] == ""


def test_a_person_whose_membership_ended_since_is_still_named(user, membership):
    """Removed while their change waited to be recorded."""
    actor = Actor.of(membership, SecondFactor.PROVEN)
    Membership.objects.filter(pk=membership.pk).update(
        removed_at=timezone.now(), user=None, former_user=user
    )

    record(actor, Action.TEAM_CREATED, Target.team(7), after={})

    entry = only_entry()
    assert (entry["actor_id"], entry["actor_email"]) == (user.pk, user.email)


def test_an_entry_about_someone_who_left_names_them(user, membership):
    Membership.objects.filter(pk=membership.pk).update(
        removed_at=timezone.now(), user=None, former_user=user
    )

    record(
        SYSTEM,
        Action.MONITOR_CONTACT_CLEARED,
        Target("monitor", 7),
        before={"contact_id": membership.pk},
        after={"contact_id": None},
        subject=Membership.objects.get(pk=membership.pk),
    )

    assert only_entry()["subject_email"] == user.email


def test_a_persons_role_in_the_targets_team_is_kept(user):
    member = membership_of(user)
    team = create_team(people={member: TeamRole.LEAD})

    record(
        Actor.of(member, SecondFactor.PROVEN),
        Action.TEAM_UPDATED,
        Target.team(team.pk),
        {"a": 1},
        {},
    )

    assert only_entry()["actor_team_role"] == "lead"


def test_a_key_is_kept_by_its_prefix_and_no_account(user):
    key, secret = create_api_key("admin")

    record(Actor.of_key(key), Action.TEAM_CREATED, Target.team(7), after={})

    entry = only_entry()
    assert (entry["actor_id"], entry["actor_email"], entry["actor_role"]) == (
        None,
        f"key:{key.prefix}",
        "admin",
    )
    assert secret not in str(entry)


def test_a_team_key_is_a_member_of_the_organization_and_its_role_in_its_team(user):
    team = create_team()
    key, _ = create_api_key("lead", team=team)

    record(Actor.of_key(key), Action.TEAM_UPDATED, Target.team(team.pk), {"a": 1}, {})

    entry = only_entry()
    assert (entry["actor_role"], entry["actor_team_role"]) == ("member", "lead")


def test_pulse_itself_is_system(db):
    record(SYSTEM, Action.INVITE_REVOKED, Target("invite", 4), after={"x": 1})

    entry = only_entry()
    assert (entry["actor_id"], entry["actor_email"], entry["actor_role"]) == (
        None,
        "system",
        "system",
    )


def test_the_request_id_is_the_requests(membership):
    token = logs.request_id.set(REQUEST_ID)
    try:
        record(
            Actor.of(membership, SecondFactor.PROVEN),
            Action.TEAM_CREATED,
            Target.team(7),
            after={},
        )
    finally:
        logs.request_id.reset(token)

    assert only_entry()["request_id"] == REQUEST_ID


class _Task:
    class request:
        id = "task-0f3c"


def test_without_a_request_the_running_tasks_id(membership, monkeypatch):
    monkeypatch.setattr(logs, "current_task", _Task())

    record(
        Actor.of(membership, SecondFactor.PROVEN),
        Action.TEAM_CREATED,
        Target.team(7),
        after={},
    )

    assert only_entry()["request_id"] == "task-0f3c"


def test_without_either_none(membership):
    record(
        Actor.of(membership, SecondFactor.PROVEN),
        Action.TEAM_CREATED,
        Target.team(7),
        after={},
    )

    assert only_entry()["request_id"] == ""


def test_the_database_refuses_an_unknown_role(db):
    from django.db import IntegrityError

    with pytest.raises(IntegrityError), transaction.atomic():
        AuditEvent.objects.create(
            actor_email="x",
            actor_role="root",
            action="team.created",
            target_type="team",
            changes={},
        )


def test_the_database_refuses_changes_that_are_not_an_object(db):
    from django.db import IntegrityError

    with pytest.raises(IntegrityError), transaction.atomic():
        AuditEvent.objects.create(
            actor_email="x",
            actor_role="system",
            action="team.created",
            target_type="team",
            changes=[1, 2],
        )


def test_entries_are_timed_on_the_database_clock(membership):
    from core.db import database_clock

    before = database_clock()
    record(
        Actor.of(membership, SecondFactor.PROVEN),
        Action.TEAM_CREATED,
        Target.team(7),
        after={},
    )

    (at,) = AuditEvent.objects.values_list("at", flat=True)
    assert before <= at <= database_clock()


def test_nothing_from_drf_is_imported_by_audit():
    import ast
    from pathlib import Path

    for path in Path(recording.__file__).parent.glob("*.py"):
        tree = ast.parse(path.read_text())
        imported = {
            getattr(node, "module", None) or ""
            for node in ast.walk(tree)
            if isinstance(node, ast.ImportFrom)
        } | {
            alias.name
            for node in ast.walk(tree)
            if isinstance(node, ast.Import)
            for alias in node.names
        }
        assert not any(name.startswith("rest_framework") for name in imported), path
