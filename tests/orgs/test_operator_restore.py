"""The operator's restore of a deleted organization, `manage.py restore_organization`:
a plan first, then with --confirm and the deletion's own time the same restore as its
owner's (docs/adr/0061, amended 2026-12-26). Alice owns Acme, Bob is an admin, Carol
a member; Ops Dan runs the command."""

import json
import logging
import re
import uuid
from datetime import timedelta
from io import StringIO
from pathlib import Path

import pytest
from django.core.management import CommandError, call_command
from django.db import OperationalError, ProgrammingError, connection

from accounts.models import User
from audit.models import AuditEvent
from core import logs
from core.db import database_clock
from monitors.services import claim_due_monitors
from notifications.models import DeliveryStatus, Reason
from orgs import operator_log
from orgs.models import Invite, Membership, OperatorEvent, Organization
from orgs.tenancy import in_schema
from tests.conftest import (
    client_for,
    create_monitor,
    create_team,
    mark_deleted,
    mark_past_grace,
    mark_purged,
    owner_problems,
)
from tests.orgs.conftest import logged_in, person
from tests.orgs.test_organization_restore import (
    deleted_by,
    everything_in,
    interval_periods,
    sending,
    state_of,
    waiting_delivery,
)

pytestmark = pytest.mark.django_db

ROOT = Path(__file__).resolve().parents[2]
REASON = "support request 4711"
RUN = "wrapper-2026-12-26.1"


def run(org: Organization | str, *extra: str, reason: str = REASON) -> str:
    out = StringIO()
    public_id = org if isinstance(org, str) else str(org.public_id)
    who = ("--operator", "Ops Dan", "--ran-by", "dan")
    call_command(
        "restore_organization", public_id, "--reason", reason, *who, *extra, stdout=out
    )
    return out.getvalue()


def confirmed(org: Organization, *extra: str) -> str:
    assert org.deleted_at is not None
    return run(org, "--confirm", "--deleted-at", org.deleted_at.isoformat(), *extra)


def events(action: str = "organization.restore") -> list[OperatorEvent]:
    return list(OperatorEvent.objects.filter(action__startswith=action).order_by("id"))


def the_refusal() -> OperatorEvent:
    [event] = events()
    assert event.action == "organization.restore_refused"
    return event


# --- the plan --------------------------------------------------------------------------


def test_the_plan_says_what_would_be_restored_and_changes_nothing(
    acme, alice, bob, carol
):
    waiting_delivery("General")
    org = deleted_by(alice)
    kept = state_of(org)

    plan = run(org)

    assert org.deleted_at is not None and org.purge_after is not None
    for said in (
        f'acme ({org.public_id}) "{org.name}"',
        f"deleted_at={org.deleted_at.isoformat()}",
        "(deleted)",
        org.purge_after.isoformat(),
        "3 members",
        "alice@example.com",
        "1 delivery",
    ):
        assert said in plan, said
    assert state_of(org) == kept
    assert events() == []
    with acme:
        assert not AuditEvent.objects.filter(action="organization.restored").exists()


def test_the_time_the_plan_prints_is_the_one_to_confirm_with(acme, alice):
    org = deleted_by(alice)
    [printed] = re.findall(r"deleted_at=(\S+)", run(org))

    run(org, "--confirm", "--deleted-at", printed)

    assert state_of(org) == (None, None, None, None)


def test_a_stored_name_or_email_cannot_forge_the_plan(acme, alice):
    """Both came from whoever signed up; the operator checks the plan by eye."""
    Organization.objects.filter(pk=acme.pk).update(
        name='Acme", owner bob@example.com, 3 members.\n\x1b[8m\x9b8m\u202e\\'
    )
    User.objects.filter(pk=alice.user_id).update(email='"\x1b[8m"@example.com')
    org = deleted_by(alice)

    said = run(org)

    assert said.splitlines()[0] == (
        rf'Would restore {org} "Acme\", owner bob@example.com, 3 members.\n\x1b[8m'
        r'\x9b8m\u202e\\", owner "\"\x1b[8m\"@example.com", 1 member.'
    )
    assert said.replace("\n", "").isprintable()


def test_a_plan_says_why_it_would_be_refused_and_records_nothing(acme, alice):
    org = mark_past_grace(acme)

    with pytest.raises(CommandError, match="past its purge_after"):
        run(org)

    assert events() == []


# --- the restore -----------------------------------------------------------------------


def test_it_comes_back_as_its_owner_would_bring_it_back(acme, alice, bob, carol):
    team = create_team("ERP")
    monitor = create_monitor(alice, team=team, interval_s=60)
    kept = everything_in(acme)
    people = list(Membership.objects.order_by("pk").values())
    org = deleted_by(alice)

    said = confirmed(org, "--operation-id", RUN)

    assert (
        said == f"Restored acme ({org.public_id}): 0 deliveries skipped. Run {RUN}.\n"
    )
    assert state_of(org) == (None, None, None, None)
    assert everything_in(acme) == kept
    assert list(Membership.objects.order_by("pk").values()) == people
    assert owner_problems() == []
    for who in (alice, bob, carol):
        assert logged_in(who).get(f"/monitors/{monitor.pk}/").status_code == 200, who
    before, after = interval_periods(monitor)
    assert (before[2] is not None, after[2]) == (True, None)


def test_who_left_before_the_deletion_stays_out(acme, alice, bob, carol):
    assert logged_in(alice).delete(f"/members/{bob.pk}/").status_code == 204
    assert logged_in(carol).post("/leave").status_code == 204
    dan = person("dan@example.com", Membership.Role.MEMBER)
    left = [User.objects.get(email=f"{who}@example.com") for who in ("bob", "carol")]
    org = deleted_by(alice)

    assert "2 members" in run(org)
    confirmed(org)

    assert set(Membership.objects.active()) == {alice, dan}
    for user in left:
        assert client_for(user).get("/").status_code == 404, user


def test_checks_resume_at_the_next_tick(acme, alice):
    monitor = create_monitor(alice)
    org = deleted_by(alice)
    type(monitor).objects.filter(pk=monitor.pk).update(
        next_check_at=database_clock() - timedelta(hours=3)
    )

    confirmed(org)

    assert [pk for pk, _ in claim_due_monitors()] == [monitor.pk]


def test_nothing_still_waiting_is_sent_and_a_live_send_is_left_to_finish(acme, alice):
    waiting = waiting_delivery("General")
    lost = sending(waiting_delivery("Lost"), database_clock() - timedelta(seconds=1))
    live = sending(waiting_delivery("Live"), database_clock() + timedelta(minutes=5))
    org = deleted_by(alice)
    assert "2 deliveries" in run(org)

    assert "2 deliveries skipped" in confirmed(org)

    for delivery in (waiting, lost):
        delivery.refresh_from_db()
        assert (delivery.status, delivery.reason) == (
            DeliveryStatus.SKIPPED,
            Reason.ORGANIZATION_WAS_DELETED,
        )
    live.refresh_from_db()
    assert live.status == DeliveryStatus.SENDING


def test_its_status_page_is_back_from_the_commit_on(
    acme, alice, anon, django_capture_on_commit_callbacks
):
    with django_capture_on_commit_callbacks(execute=True):
        org = deleted_by(alice)
    assert anon.get("/status").status_code == 404

    with django_capture_on_commit_callbacks(execute=True):
        confirmed(org)

    assert anon.get("/status").status_code == 200


def test_another_deleted_organization_stays_as_it_is(acme, alice, globex):
    with globex:
        theirs = waiting_delivery("Theirs")
    mark_deleted(globex)
    kept = state_of(globex)
    org = deleted_by(alice)

    confirmed(org)

    assert state_of(globex) == kept
    with globex:
        theirs.refresh_from_db()
        assert theirs.status == DeliveryStatus.PENDING


# --- the records -----------------------------------------------------------------------


def test_both_logs_say_who_restored_it_why_and_in_which_run(acme, alice):
    waiting_delivery("General")
    org = deleted_by(alice)
    assert org.deleted_at is not None and org.purge_after is not None

    confirmed(org, "--operation-id", RUN)

    [event] = events()
    assert (event.action, event.actor, event.ran_by) == (
        "organization.restored",
        "Ops Dan",
        "dan",
    )
    assert (event.organization_id, event.organization_slug) == (org.pk, "acme")
    assert event.request_id == RUN
    changes = json.loads(json.dumps(event.changes))
    assert changes["restore_reason"] == REASON
    assert changes["reason"] == "deleted"
    assert changes["by_user_id"] == alice.user_id
    assert changes["deliveries_skipped"] == 1
    assert set(changes) == {
        "reason",
        "deleted_at",
        "purge_after",
        "by_user_id",
        "restore_reason",
        "deliveries_skipped",
    }
    with acme:
        entry = AuditEvent.objects.get(action="organization.restored")
    assert (entry.actor_role, entry.request_id) == ("system", RUN)
    assert entry.changes["restored_by"] == {"after": "operator"}
    assert entry.changes["deliveries_skipped"] == {"after": 1}
    # Members read the audit log: the operator's name stays in the operator log.
    assert "Dan" not in json.dumps(entry.changes)


def test_a_run_without_an_id_of_its_own_gets_one(acme, alice):
    org = deleted_by(alice)

    said = confirmed(org)

    [event] = events()
    assert uuid.UUID(event.request_id)
    assert said.endswith(f"Run {event.request_id}.\n")
    assert logs.request_id.get() is None


def test_one_line_says_it_and_no_record_holds_an_email(acme, alice, caplog):
    org = deleted_by(alice)

    with caplog.at_level(logging.INFO):
        run(org)
        confirmed(org)

    [line] = [
        r for r in caplog.records if r.getMessage().startswith("organization_restored")
    ]
    assert (line.organization_id, line.organization) == (str(org.public_id), "acme")
    [event] = events()
    with acme:
        entry = AuditEvent.objects.get(action="organization.restored")
    for kept in (caplog.text, json.dumps(event.changes), json.dumps(entry.changes)):
        assert "alice@example.com" not in kept


# --- the refusals ----------------------------------------------------------------------


def missing_schema(org: Organization) -> None:
    with connection.cursor() as cursor:
        cursor.execute(f'ALTER SCHEMA "{org.schema_name}" RENAME TO "org_elsewhere"')


def without_an_owner(org: Organization) -> None:
    Membership.objects.filter(organization=org, role=Membership.Role.OWNER).update(
        user=None
    )


@pytest.mark.parametrize(
    ("prepare", "outcome", "said"),
    [
        (mark_past_grace, "grace_over", "past its purge_after"),
        (mark_purged, "purged", "was purged at"),
        (
            lambda org: mark_purged(org, released=True),
            "purged",
            "was purged at",
        ),
        (missing_schema, "schema_missing", "is missing"),
        (without_an_owner, "no_owner", "no owner with an account"),
    ],
    ids=["past its grace", "purged", "slug released", "no schema", "no owner"],
)
def test_a_refused_restore_changes_nothing_and_is_recorded(
    acme, alice, prepare, outcome, said
):
    org = deleted_by(alice)
    prepare(org)
    kept = state_of(org)

    with pytest.raises(CommandError, match=re.escape(said)):
        confirmed(org, "--operation-id", RUN)

    assert state_of(org) == kept
    event = the_refusal()
    assert event.changes == {
        "outcome": outcome,
        "public_id": str(org.public_id),
        "restore_reason": REASON,
    }
    assert (event.organization_id, event.request_id) == (org.pk, RUN)
    assert (event.actor, event.ran_by) == ("Ops Dan", "dan")


def broken_table(org: Organization) -> None:
    with in_schema(org.schema_name), connection.cursor() as cursor:
        cursor.execute("ALTER TABLE deliveries RENAME TO deliveries_elsewhere")


def test_a_run_that_fails_unexpectedly_is_recorded_and_the_error_still_raised(
    acme, alice
):
    org = deleted_by(alice)
    broken_table(org)

    with pytest.raises(ProgrammingError, match="deliveries"):
        confirmed(org, "--operation-id", RUN)

    org.refresh_from_db()
    assert org.deleted_at is not None
    event = the_refusal()
    assert event.changes == {
        "outcome": "failed",
        "error": "UndefinedTable",
        "public_id": str(org.public_id),
        "restore_reason": REASON,
    }
    assert (event.organization_id, event.request_id) == (org.pk, RUN)


def test_an_error_that_cannot_be_recorded_is_the_one_raised(
    acme, alice, monkeypatch, caplog
):
    """The database went away: the first error is the one to read."""
    org = deleted_by(alice)
    broken_table(org)

    def unreachable(*args: object, **kwargs: object) -> None:
        raise OperationalError("the connection is closed")

    monkeypatch.setattr(operator_log, "record", unreachable)

    with pytest.raises(ProgrammingError, match="deliveries"):
        confirmed(org)

    [line] = [r for r in caplog.records if r.message == "operator restore not recorded"]
    assert (line.levelname, line.outcome) == ("ERROR", "failed")


@pytest.mark.parametrize(
    ("offset", "restored"),
    [(timedelta(seconds=-1), False), (timedelta(seconds=30), True)],
    ids=["just past", "just before"],
)
def test_the_database_clock_decides_whether_the_grace_period_is_over(
    acme, alice, offset, restored
):
    org = deleted_by(alice)
    Organization.objects.filter(pk=org.pk).update(purge_after=database_clock() + offset)

    if restored:
        confirmed(org)
    else:
        with pytest.raises(CommandError, match="past its purge_after"):
            confirmed(org)

    assert (state_of(org)[0] is None) == restored


def test_a_command_from_an_earlier_deletion_does_not_undo_a_later_one(acme, alice):
    """Dan restores Acme, Alice deletes it again on purpose, and Dan's shell history
    runs the first command once more."""
    first = deleted_by(alice)
    confirmed(first)
    again = deleted_by(alice)
    kept = state_of(again)

    with pytest.raises(CommandError, match="another time") as refused:
        confirmed(first)

    assert again.deleted_at is not None
    assert again.deleted_at.isoformat() in str(refused.value)
    assert state_of(again) == kept
    assert events()[-1].changes["outcome"] == "other_deletion"


def test_a_microsecond_apart_is_another_deletion(acme, alice):
    org = deleted_by(alice)
    assert org.deleted_at is not None
    near = (org.deleted_at + timedelta(microseconds=1)).isoformat()

    with pytest.raises(CommandError, match="another time"):
        run(org, "--confirm", "--deleted-at", near)

    assert state_of(org)[0] is not None


def test_the_same_time_in_another_zone_is_the_same_deletion(acme, alice):
    org = deleted_by(alice)
    assert org.deleted_at is not None
    ahead = org.deleted_at.isoformat().replace("+00:00", "Z")

    run(org, "--confirm", "--deleted-at", ahead)

    assert state_of(org)[0] is None


def test_running_it_twice_restores_once_and_ends_well(acme, alice):
    org = deleted_by(alice)
    confirmed(org)

    said = confirmed(org)

    assert said == f"acme ({org.public_id}) is not deleted: nothing changed.\n"
    first, second = events()
    assert first.action == "organization.restored"
    assert (second.action, second.changes["outcome"]) == (
        "organization.restore_refused",
        "not_deleted",
    )


def test_an_unknown_id_is_refused_and_recorded_with_the_id_given(acme):
    unknown = str(uuid.uuid4())

    with pytest.raises(CommandError, match=f"No organization {unknown}"):
        run(unknown, "--confirm", "--deleted-at", "2026-12-26T10:00:00+00:00")

    event = the_refusal()
    assert (event.organization_id, event.organization_slug) == (None, "")
    assert event.changes["outcome"] == "unknown"
    assert event.changes["public_id"] == unknown


@pytest.mark.parametrize(
    ("args", "said"),
    [
        (("acme",), "public id"),
        (("--confirm",), "--deleted-at"),
        (("--confirm", "--deleted-at", "yesterday"), "--deleted-at"),
        (("--confirm", "--deleted-at", "2026-12-26T10:00:00"), "--deleted-at"),
        (("--operation-id", "two words"), "--operation-id"),
        (("--operation-id", "x" * 65), "--operation-id"),
    ],
)
def test_malformed_input_is_refused_before_anything_is_read(acme, alice, args, said):
    org = deleted_by(alice)

    with pytest.raises(CommandError, match=said):
        run(args[0]) if args == ("acme",) else run(org, *args)

    assert state_of(org)[0] is not None
    assert events() == []


@pytest.mark.parametrize("reason", ["", "  ", "two\nlines", "x" * 101])
def test_the_reason_is_one_line(acme, alice, reason):
    org = deleted_by(alice)

    with pytest.raises(CommandError, match="--reason"):
        run(org, reason=reason)


def test_pending_invites_are_not_touched(acme, alice):
    logged_in(alice).post(
        "/invites/", {"email": "erin@example.com", "role": "member"}, format="json"
    )
    kept = list(Invite.objects.values())
    assert kept
    org = deleted_by(alice)

    confirmed(org)

    assert list(Invite.objects.values()) == kept


def test_make_passes_what_was_typed(acme):
    makefile = (ROOT / "Makefile").read_text()
    target = makefile.split("\nrestore-organization:")[1].split("\n\n")[0]

    for part in (
        "$(require_org_id)",
        "$(call typed_here,REASON)",
        "$(confirmed)",
        "$(if $(filter yes,$(CONFIRM)),$(call typed_here,DELETED_AT))",
        "restore_organization $(call quote,$(ORG_ID))",
        "--reason $(call quote,$(REASON))",
        "--confirm --deleted-at $(call quote,$(DELETED_AT))",
        "$(OPERATOR_ENV)",
    ):
        assert part in target, part
