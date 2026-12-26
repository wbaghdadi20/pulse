"""Business logic for monitors.

No HTTP in here: views and Celery tasks call the same functions.
Convention: every read starts from _monitors(caller), and get_monitor() turns an id
into a monitor (or raises MonitorNotFound). Every service that changes a monitor
takes the actor first and checks its own action against the monitor's team before
writing (orgs/policy.py, docs/adr/0036); the scheduled check and incident rules
take no actor. Everything here runs in the current organization's schema: other
organizations' monitors are not in reach at all.
"""

import logging
from datetime import datetime, timedelta
from typing import Any, Literal, TypedDict

from django.conf import settings
from django.contrib.postgres.expressions import ArraySubquery
from django.db import IntegrityError, connection, transaction
from django.db.models import (
    Case,
    DateTimeField,
    ExpressionWrapper,
    F,
    OuterRef,
    Prefetch,
    Q,
    QuerySet,
    Subquery,
    Value,
    When,
)
from django.db.models.functions import Coalesce, Greatest, JSONObject, Least
from django.db.models.lookups import GreaterThan
from django.utils import timezone

from audit import recording as audit
from audit.actions import Action as Audited
from audit.recording import Target
from core.db import check_at_each_statement, database_clock, violated_constraint
from core.shown_urls import shown_url
from notifications.models import Delivery
from orgs import policy
from orgs.members import active_member_with_email, require_active_member
from orgs.models import Membership
from orgs.policy import Action, Actor
from teams.errors import UnknownTeam
from teams.services import given_team

from . import (
    alerting,
    at_once,
    breakdown,
    incident_rules,
    reliability,
    status_page,
    target_history,
    thresholds,
    uptime,
    verdict,
)
from .checks import probe
from .errors import (
    DegradedNotBelowTimeout,
    MonitorNameTaken,
    MonitorNotFound,
    TimeoutNotBelowInterval,
)
from .models import (
    MAX_TIMEOUT_S,
    NEVER_DUE,
    TEAM_FOREIGN_KEY,
    Alert,
    Check,
    Incident,
    Monitor,
    MonitorTargetVersion,
)
from .report_sums import TeamFilter
from .state import state_of
from .thresholds import Threshold
from .verdict import Observation, Verdict

# How long a claim waits for a lock on the monitors table before its organization's
# tick gives up; the next tick tries again.
CLAIM_LOCK_TIMEOUT_MS = 1000
# ?team=none: the monitors in no team, the organization's own.
NO_TEAM = "none"
# ?contact=none: the monitors nobody is the contact of.
NO_CONTACT = "none"

log = logging.getLogger(__name__)


class CheckResult(TypedDict):
    """What one probe found, judged."""

    outcome: str
    ok: bool
    status_code: int | None
    latency_ms: int
    error_type: str | None


class OpenIncident(TypedDict):
    id: int
    kind: str
    cause: str
    opened_at: datetime


class CheckNowResult(CheckResult):
    """The answer of "check now": what this probe found, then the monitor as the
    scheduled checks left it."""

    recorded: Literal[False]
    state: str
    open_incidents: list[OpenIncident]
    next_check_at: datetime


def _monitors(caller: Actor) -> QuerySet[Monitor]:
    """Every monitor of the organization, whoever asks (docs/adr/0036): the one place
    a per-team "members only" switch would filter. Each with its team, its contact,
    its newest check as `latest_check`, the kinds of its open incidents as
    `open_incident_kinds` and its target's dates, in one query."""
    return _as_shown(Monitor.objects.all())


def _as_shown(monitors: QuerySet[Monitor]) -> QuerySet[Monitor]:
    """A correlated subquery builds the check as a JSON object. With LIMIT 1 over the
    (monitor_id, checked_at) index it reads one index entry per monitor."""
    newest_check = (
        Check.objects.filter(monitor=OuterRef("pk"))
        .order_by("-checked_at", "-id")
        .values(
            as_json=JSONObject(
                checked_at="checked_at",
                outcome="outcome",
                status_code="status_code",
                latency_ms="latency_ms",
                error_type="error_type",
            )
        )[:1]
    )
    open_kinds = Incident.objects.filter(
        monitor=OuterRef("pk"), resolved_at__isnull=True
    ).values("kind")
    targets = MonitorTargetVersion.objects.filter(monitor_id=OuterRef("pk"))
    return monitors.select_related(
        "team", "contact__user", "contact__organization"
    ).annotate(
        latest_check=Subquery(newest_check),
        open_incident_kinds=ArraySubquery(open_kinds),
        **target_history.dates(targets),
    )


def list_monitors(
    caller: Actor,
    team: int | Literal["none"] | None = None,
    in_maintenance: bool | None = None,
    contact: Literal["none"] | None = None,
) -> QuerySet[Monitor]:
    """`team`: a team's id, NO_TEAM for the monitors in none, None for every one.
    `in_maintenance`: true for the monitors in a window now, false for the others,
    None for every one. `contact`: NO_CONTACT for the monitors without one."""
    monitors = _monitors(caller)
    if isinstance(team, int):
        monitors = monitors.filter(team=given_team(team, "team"))
    elif team == NO_TEAM:
        monitors = monitors.filter(team=None)
    if in_maintenance is not None:
        in_a_window = Q(maintenance_until__gt=timezone.now())
        monitors = (
            monitors.filter(in_a_window)
            if in_maintenance
            else monitors.exclude(in_a_window)
        )
    if contact == NO_CONTACT:
        monitors = monitors.filter(contact=None)
    # Lazy: the paginator adds COUNT(*) and LIMIT/OFFSET before anything runs.
    return monitors.order_by("id")


def list_deleted_monitors(caller: Actor) -> QuerySet[Monitor]:
    """The deleted monitors that can still be restored, newest deletion first, with
    what the monitor list carries (docs/adr/0048)."""
    deleted = Monitor.all_objects.filter(
        deleted_at__isnull=False, purge_after__gt=database_clock()
    )
    return _as_shown(deleted).order_by("-deleted_at", "-id")


def get_monitor(pk: int, caller: Actor) -> Monitor:
    try:
        return _monitors(caller).get(pk=pk)
    except Monitor.DoesNotExist:
        raise MonitorNotFound(pk) from None


def alerts_of(pk: int, caller: Actor) -> QuerySet[Alert]:
    """The alerts of a monitor the caller can read, lazy, each with its notification's
    deliveries and their destinations: a page is three queries with the monitor's,
    however many alerts. Shows what was sent where, never to which address."""
    monitor = get_monitor(pk, caller)
    deliveries = (
        Delivery.objects.select_related("destination")
        .defer("destination__credentials_ciphertext", "destination__config")
        .order_by("pk")
    )
    return (
        Alert.objects.filter(incident__monitor=monitor)
        .select_related("notification")
        .defer("notification__payload")
        .prefetch_related(Prefetch("notification__deliveries", queryset=deliveries))
    )


def create_monitor(actor: Actor, data: dict[str, Any]) -> Monitor:
    """`data` names its team, `team_id`: a team's id, or None for the organization's
    own monitor, checked before the actor's right to create there. Its contact is
    `contact_id` if given, else the actor's membership; a key's monitor has none.
    Naming anyone else, or nobody, is setting the contact."""
    fields = _with_window_start(dict(data), None)
    team_id = fields.pop("team_id")
    contact_id = fields.pop("contact_id", actor.membership_id)
    with transaction.atomic():
        check_at_each_statement(TEAM_FOREIGN_KEY)
        team = None if team_id is None else given_team(team_id, "team_id")
        policy.require(actor, Action.CREATE_MONITOR, team_id)
        if contact_id != actor.membership_id:
            policy.require(actor, Action.SET_CONTACT, team_id)
        _require_to_name_by_id(actor, contact_id)
        contact = (
            None if contact_id is None else require_active_member(contact_id, lock=True)
        )
        if _past_member_limit(fields, None):
            policy.require(actor, Action.LONG_MAINTENANCE, team_id)
        monitor = Monitor(contact=contact, team=team, **fields)
        if monitor.is_public:
            policy.require(actor, Action.PUBLISH_MONITOR, team_id)
            monitor.public_since = timezone.now()
        _save(monitor)
        audit.record(
            actor,
            Audited.MONITOR_CREATED,
            Target.monitor(monitor),
            after=_audited(monitor),
            subject=contact,
        )
        if monitor.availability_target is not None:
            target_history.start(monitor)
            monitor = get_monitor(monitor.pk, actor)
    if monitor.is_public:
        status_page.invalidate()
    return monitor


def update_monitor(actor: Actor, monitor: Monitor, changes: dict[str, Any]) -> Monitor:
    with transaction.atomic():
        before = _read_again_locked(monitor)
        changes = _with_window_start(changes, monitor)
        _require_to_change(actor, monitor, changes)
        was_public, was_shown = monitor.is_public, _shown_on_the_page(monitor)
        for field, value in changes.items():
            setattr(monitor, field, value)
        fields = list(changes)
        if monitor.is_public != was_public:
            monitor.public_since = database_clock() if monitor.is_public else None
            fields.append("public_since")
        _save(monitor, update_fields=fields)
        if monitor.interval_s != before["interval_s"]:
            _due_by_the_new_interval(monitor)
        audit.record(
            actor,
            Audited.MONITOR_UPDATED,
            Target.monitor(monitor),
            _for_audit(before),
            _audited(monitor)
            | ({"url_changed": True} if monitor.url != before["url"] else {}),
        )
        if monitor.availability_target != before["availability_target"]:
            target_history.change(
                MonitorTargetVersion,
                monitor.availability_target,
                monitor_id=monitor.pk,
            )
        # Its row is still locked: a deletion meanwhile cannot make this a 404.
        monitor = get_monitor(monitor.pk, actor)
    # A monitor made private must leave the page now, not when the cache expires. A
    # change the page does not show must not move it: generated_at would tell of it.
    if _shown_on_the_page(monitor) != was_shown:
        status_page.invalidate()
    return monitor


def _shown_on_the_page(monitor: Monitor) -> tuple[Any, ...] | None:
    """What a change can move on the public page; None while the monitor is private."""
    if not monitor.is_public:
        return None
    return monitor.name, monitor.interval_s, monitor.maintenance_until


def _due_by_the_new_interval(monitor: Monitor) -> None:
    """Due one new interval after its last result if that is sooner than its next
    slot: a shorter interval is checked at once when already overdue. Never before
    now unless it was already due, so lateness stays the scheduler's (docs/adr/0058).
    From the row as stored: _read_again_locked does not read these two fields."""
    now = Value(database_clock(), output_field=DateTimeField())
    one_interval_after_the_last = ExpressionWrapper(
        F("last_checked_at") + Value(timedelta(seconds=monitor.interval_s)),
        output_field=DateTimeField(),
    )
    Monitor.objects.filter(pk=monitor.pk).update(
        next_check_at=Greatest(
            Least(F("next_check_at"), Coalesce(one_interval_after_the_last, now)),
            Least(F("next_check_at"), now),
        )
    )
    monitor.refresh_from_db(fields=["next_check_at"])


def _with_window_start(
    changes: dict[str, Any], monitor: Monitor | None
) -> dict[str, Any]:
    """An end given while no window is open starts one now, on the database clock
    an incident opens on (verdict.opened_before_window compares the two); a new end
    for an open window keeps its start, unless none was ever stored."""
    if changes.get("maintenance_until") is None:
        return changes
    if (
        monitor is not None
        and monitor.in_maintenance()
        and monitor.maintenance_started_at is not None
    ):
        return changes
    return {**changes, "maintenance_started_at": database_clock()}


def _require_to_change(actor: Actor, monitor: Monitor, changes: dict[str, Any]) -> None:
    team = monitor.team_id
    policy.require(actor, Action.CHANGE_MONITOR, team)
    if _changes_the_public_page(monitor, changes):
        policy.require(actor, Action.PUBLISH_MONITOR, team)
    if _past_member_limit(changes, monitor):
        policy.require(actor, Action.LONG_MAINTENANCE, team)


def _past_member_limit(changes: dict[str, Any], monitor: Monitor | None) -> bool:
    """After _with_window_start: a new window carries its start in `changes`, an open
    one keeps the monitor's, and then only an end past its current one counts."""
    end = changes.get("maintenance_until")
    if end is None:
        return False
    if "maintenance_started_at" in changes:
        start, current = changes["maintenance_started_at"], None
    else:
        assert monitor is not None and monitor.maintenance_started_at is not None
        start, current = monitor.maintenance_started_at, monitor.maintenance_until
    beyond = end > start + policy.MEMBER_MAINTENANCE_LIMIT
    return beyond and (current is None or end > current)


def _changes_the_public_page(monitor: Monitor, changes: dict[str, Any]) -> bool:
    if changes.get("is_public", monitor.is_public) != monitor.is_public:
        return True
    return monitor.is_public and changes.get("name", monitor.name) != monitor.name


def delete_monitor(actor: Actor, monitor: Monitor) -> None:
    """Hidden and no longer checked from the commit on, kept with its history until
    purge_after. Its open incidents close as monitor_deleted."""
    with transaction.atomic():
        before = _read_again_locked(monitor)
        policy.require(actor, Action.DELETE_MONITOR, monitor.team_id)
        monitor.deleted_at = database_clock()
        monitor.purge_after = monitor.deleted_at + timedelta(
            days=settings.PULSE_GRACE_DAYS
        )
        monitor.next_check_at = NEVER_DUE
        monitor.save(update_fields=["deleted_at", "purge_after", "next_check_at"])
        closed = list(
            Incident.objects.select_for_update(no_key=True)
            .filter(monitor=monitor, resolved_at__isnull=True)
            .order_by("pk")
        )
        Incident.objects.filter(pk__in=[i.pk for i in closed]).update(
            resolved_at=monitor.deleted_at,
            closed_reason=Incident.ClosedReason.MONITOR_DELETED,
        )
        for incident in closed:
            incident.resolved_at = monitor.deleted_at
            incident.closed_reason = Incident.ClosedReason.MONITOR_DELETED
        alerting.close_alerts_of_deleted(monitor, closed, actor)
        audit.record(
            actor,
            Audited.MONITOR_DELETED,
            Target.monitor(monitor),
            before=_for_audit(before),
            after={
                "deleted_at": monitor.deleted_at,
                "purge_after": monitor.purge_after,
                "closed_incidents": [incident.pk for incident in closed],
            },
        )
    if monitor.is_public:
        status_page.invalidate()


def restore_monitor(actor: Actor, pk: int) -> None:
    """Live again, with its history, until purge_after, by whoever may delete it.
    The incidents its deletion closed stay closed; checks resume at the next tick."""
    with transaction.atomic():
        monitor = (
            Monitor.all_objects.select_for_update(no_key=True)
            .filter(pk=pk, deleted_at__isnull=False, purge_after__gt=database_clock())
            .first()
        )
        if monitor is None:
            raise MonitorNotFound(pk)
        policy.require(actor, Action.DELETE_MONITOR, monitor.team_id)
        before = {
            "deleted_at": monitor.deleted_at,
            "purge_after": monitor.purge_after,
            "restored_at": monitor.restored_at,
        }
        monitor.deleted_at = monitor.purge_after = None
        monitor.restored_at = monitor.next_check_at = database_clock()
        _save(
            monitor,
            update_fields=["deleted_at", "purge_after", "restored_at", "next_check_at"],
        )
        audit.record(
            actor,
            Audited.MONITOR_RESTORED,
            Target.monitor(monitor),
            before=before,
            after={
                "deleted_at": None,
                "purge_after": None,
                "restored_at": monitor.restored_at,
            },
        )
    if monitor.is_public:
        status_page.invalidate()


def set_contact(
    actor: Actor,
    monitor: Monitor,
    contact_id: int | None = None,
    email: str | None = None,
) -> Monitor:
    """The active member with this membership id, or this email, made its contact;
    with neither, nobody. The roles are checked before anyone is looked up: whether
    an email or an id is a member's is not for a caller who may not set it to
    learn. Again under the monitor's lock: it may have moved to another team."""
    with transaction.atomic():
        policy.require(actor, Action.SET_CONTACT, monitor.team_id)
        _require_to_name_by_id(actor, contact_id)
        contact = None
        if email is not None:
            contact = active_member_with_email(email, lock=True)
        elif contact_id is not None:
            contact = require_active_member(contact_id, lock=True)
        _read_again_locked(monitor)
        policy.require(actor, Action.SET_CONTACT, monitor.team_id)
        contact_id = None if contact is None else contact.pk
        previous = monitor.contact_id
        if contact_id == previous:
            return monitor
        monitor.contact_id = contact_id
        _save(monitor, update_fields=["contact"])
        _record_contact(actor, monitor, previous, contact)
    action = "monitor_contact_set" if contact_id else "monitor_contact_cleared"
    _log_contact(action, actor, monitor, previous)
    return monitor


def _require_to_name_by_id(actor: Actor, contact_id: int | None) -> None:
    """Naming someone else by membership id: an id that answers with its member's
    email would read the member list to a caller without SEE_MEMBERS."""
    if contact_id is not None and contact_id != actor.membership_id:
        policy.require(actor, Action.NAME_CONTACT_BY_ID)


def clear_contact(actor: Actor, monitor: Monitor) -> None:
    """Nobody made its contact: by the contact themselves, stepping down, or by
    whoever may set it."""
    with transaction.atomic():
        _read_again_locked(monitor)
        previous = monitor.contact_id
        stepping_down = actor.membership_id is not None and (
            actor.membership_id == previous
        )
        if stepping_down:
            policy.require_own_change(actor)
        else:
            policy.require(actor, Action.SET_CONTACT, monitor.team_id)
        if previous is None:
            return
        monitor.contact_id = None
        _save(monitor, update_fields=["contact"])
        _record_contact(actor, monitor, previous, None)
    action = "monitor_contact_released" if stepping_down else "monitor_contact_cleared"
    _log_contact(action, actor, monitor, previous)


def _record_contact(
    actor: Actor, monitor: Monitor, previous: int | None, contact: Membership | None
) -> None:
    """Set when someone is the contact now; cleared when nobody is, about whoever
    was."""
    if contact is None:
        assert previous is not None, "clearing nobody changes nothing"
        action = Audited.MONITOR_CONTACT_CLEARED
        subject = Membership.objects.select_related("user").filter(pk=previous).first()
    else:
        action, subject = Audited.MONITOR_CONTACT_SET, contact
    audit.record(
        actor,
        action,
        Target.monitor(monitor),
        {"contact_id": previous},
        {"contact_id": monitor.contact_id},
        subject=subject,
    )


def _log_contact(
    action: str, actor: Actor, monitor: Monitor, previous: int | None
) -> None:
    """Until "Audit recording": one line per change of contact. The organization
    comes from core.logs.ContextFilter."""
    log.info(
        "%s: monitor %s",
        action,
        monitor.pk,
        extra={
            "action": action,
            "actor_membership_id": actor.membership_id,
            "api_key_id": actor.key_id,
            "monitor_id": monitor.pk,
            "previous_contact_id": previous,
            "contact_id": monitor.contact_id,
        },
    )


def move_monitor(actor: Actor, monitor: Monitor, team_id: int | None) -> Monitor:
    """Into the team with this id, or to organization level with None."""
    with transaction.atomic():
        check_at_each_statement(TEAM_FOREIGN_KEY)
        _read_again_locked(monitor)
        team = None if team_id is None else given_team(team_id, "team_id")
        policy.require(actor, Action.MOVE_MONITOR)
        if team_id != monitor.team_id:
            target, before = Target.monitor(monitor), monitor.team_id
            monitor.team = team
            _save(monitor, update_fields=["team"])
            audit.record(
                actor,
                Audited.MONITOR_MOVED,
                target,
                {"team_id": before},
                {"team_id": team_id},
            )
        return get_monitor(monitor.pk, actor)


def check_monitor_now(actor: Actor, monitor: Monitor) -> CheckNowResult:
    """A diagnostic: probes and judges as a scheduled check does, and writes nothing
    (docs/adr/0002)."""
    policy.require(actor, Action.CHECK_MONITOR, monitor.team_id)
    with at_once.place_for_a_check_now():
        found = _probe_and_judge(monitor, thresholds.degraded_latency(monitor))
    result = _result(*found)
    log.info(
        "check_now: monitor %d outcome=%s error=%s, not recorded",
        monitor.pk,
        result["outcome"],
        result["error_type"],
    )
    # The probe can take a while: the monitor as it is now, or its 404.
    monitor = get_monitor(monitor.pk, actor)
    open_incidents = [
        OpenIncident(
            id=incident.pk,
            kind=incident.kind,
            cause=incident.cause,
            opened_at=incident.opened_at,
        )
        for incident in Incident.objects.filter(
            monitor=monitor, resolved_at__isnull=True
        ).order_by("opened_at", "id")
    ]
    status = state_of(
        monitor, [incident["kind"] for incident in open_incidents], timezone.now()
    )
    return {
        **result,
        "recorded": False,
        "state": str(status.state),
        "open_incidents": open_incidents,
        "next_check_at": monitor.next_check_at,
    }


def open_incident_by_hand(
    actor: Actor,
    monitor: Monitor,
    cause: str = "",
    kind: str = Incident.Kind.AVAILABILITY,
) -> Incident:
    """The monitor's row is locked first. A lead publishing it meanwhile waits, and
    this incident opened before `public_since` is never listed; published before,
    the cause is text on the public page, and needs PUBLISH_MONITOR."""
    with transaction.atomic():
        _read_again_locked(monitor)
        policy.require(actor, Action.OPEN_INCIDENT, monitor.team_id)
        if monitor.is_public:
            policy.require(actor, Action.PUBLISH_MONITOR, monitor.team_id)
        incident = incident_rules.open_incident_for(
            monitor, cause=cause, kind=kind, opened_at=database_clock()
        )
        audit.record(
            actor,
            Audited.INCIDENT_OPENED,
            Target.monitor(monitor),
            after={"incident_id": incident.pk, "kind": kind, "cause": cause},
        )
    return incident


# What an audit entry keeps of a monitor (docs/adr/0044); never Pulse's own
# bookkeeping (created_at, last_checked_at, next_check_at).
AUDITED_FIELDS = (
    "name",
    "url",
    "method",
    "is_public",
    "public_since",
    "expected_status_classes",
    "expected_status_codes",
    "timeout_s",
    "interval_s",
    "degraded_latency_ms",
    "availability_target",
    "assertions",
    "maintenance_until",
    "maintenance_started_at",
    "team_id",
    "contact_id",
)


def _audited(monitor: Monitor) -> dict[str, Any]:
    return _for_audit({field: getattr(monitor, field) for field in AUDITED_FIELDS})


def _for_audit(values: dict[str, Any]) -> dict[str, Any]:
    """The URL as its origin only: a token anywhere after the host never enters the
    log (docs/adr/0044)."""
    return {**values, "url": shown_url(values["url"])}


def _read_again_locked(monitor: Monitor) -> dict[str, Any]:
    """Read the monitor again, locking its row until the transaction ends: a change
    waits for, or is judged on, any other one, and its audit entry's "before" is
    what that one left."""
    current: dict[str, Any] | None = (
        Monitor.objects.select_for_update(no_key=True)
        .filter(pk=monitor.pk)
        .values(*AUDITED_FIELDS)
        .first()
    )
    if current is None:
        raise MonitorNotFound(monitor.pk)
    for field, value in current.items():
        setattr(monitor, field, value)
    return current


def claim_due_monitors(now: datetime | None = None) -> list[tuple[int, int]]:
    """(id, interval_s) of every monitor that is due, each claimed for this worker.

    Claiming moves next_check_at to the monitor's next slot in the same transaction
    that found it due, so it is handed out once per interval however many workers
    ask. Rows another worker is claiming right now are skipped, not waited for.
    """
    now = now or timezone.now()
    interval = F("interval_s") * timedelta(seconds=1)
    following_slot = ExpressionWrapper(
        F("next_check_at") + interval, output_field=DateTimeField()
    )
    one_interval_from_now = ExpressionWrapper(
        Value(now) + interval, output_field=DateTimeField()
    )
    with transaction.atomic():
        with connection.cursor() as cursor:
            # SKIP LOCKED skips locked rows, not a locked table: a migration's LOCK
            # TABLE would hold up the tick for every organization after this one.
            cursor.execute(
                "SELECT set_config('lock_timeout', %s, true)",
                [f"{CLAIM_LOCK_TIMEOUT_MS}ms"],
            )
        due = list(
            Monitor.objects.select_for_update(skip_locked=True)
            .filter(next_check_at__lte=now)
            .values_list("id", "interval_s")
        )
        Monitor.objects.filter(pk__in=[pk for pk, _ in due]).update(
            # Slots stay on a fixed grid (previous slot + interval), so a 10 s monitor
            # is due at every 10 s tick. Only when a whole slot was missed (workers
            # were down) does the grid restart from now, instead of catching up.
            next_check_at=Case(
                When(GreaterThan(following_slot, Value(now)), then=following_slot),
                default=one_interval_from_now,
            )
        )
    return due


def check_monitor(monitor: Monitor) -> CheckResult:
    """Check once, judge and record the result, then let the incident rules react."""
    threshold = thresholds.degraded_latency(monitor)
    # Dated when the probe starts, on the clock every worker shares: a result that
    # finishes late is not newer than one that started after it.
    checked_at = database_clock()
    observation, found = _probe_and_judge(monitor, threshold)
    if verdict.may_be_our_pause(found, observation):
        why_not = _why_not_again(monitor, observation)
        log.warning(
            "monitor %d: the worker stood still for %d ms during its check (%s), %s",
            monitor.pk,
            observation.stood_still_ms,
            found.error_type or found.outcome,
            why_not or "checking again",
        )
        if why_not is None:
            # This one counts, whatever it says: a real failure fails twice.
            checked_at = database_clock()
            observation, found = _probe_and_judge(monitor, threshold)
    # Before the check is saved: in a window, the open outage decides its mark.
    standing = incident_rules.reread_window(monitor)
    if standing is None:
        raise MonitorNotFound(monitor.pk)
    Check.objects.create(
        monitor=monitor,
        checked_at=checked_at,
        outcome=found.outcome,
        status_code=observation.status_code,
        latency_ms=observation.latency_ms,
        error_type=found.error_type,
        during_maintenance=verdict.during_maintenance(
            monitor, checked_at, standing.open_now.get(Incident.Kind.AVAILABILITY)
        ),
    )
    _checked(monitor.pk, checked_at)
    incident_rules.evaluate(monitor, standing, checked_at, threshold)
    return _result(observation, found)


# A second probe with the old values of these would be judged by outdated rules.
_READ_BY_A_CHECK = (
    "url",
    "method",
    "timeout_s",
    "assertions",
    "expected_status_codes",
    "expected_status_classes",
    "degraded_latency_ms",
)


def _why_not_again(monitor: Monitor, first: Observation) -> str | None:
    """Why no second probe follows the first; None: it may (docs/adr/0010). Both must
    fit in what one probe with the longest timeout may take, twice its timeout_s: the
    task's time limit allows for that."""
    if first.latency_ms / 1000 + 2 * monitor.timeout_s > 2 * MAX_TIMEOUT_S:
        return "no time to check again"
    now = Monitor.objects.filter(pk=monitor.pk).values(*_READ_BY_A_CHECK).first()
    if now != {name: getattr(monitor, name) for name in _READ_BY_A_CHECK}:
        return "not checking again: the monitor changed meanwhile"
    return None


def _probe_and_judge(
    monitor: Monitor, threshold: Threshold | None
) -> tuple[Observation, Verdict]:
    observation = probe(monitor)
    return observation, verdict.judge(
        observation, monitor, None if threshold is None else threshold.ms
    )


def _result(observation: Observation, found: Verdict) -> CheckResult:
    return {
        "outcome": found.outcome,
        "ok": verdict.passed(found.outcome),
        "status_code": observation.status_code,
        "latency_ms": observation.latency_ms,
        "error_type": found.error_type,
    }


def _checked(monitor_id: int, checked_at: datetime) -> None:
    """last_checked_at never moves back, whichever result commits last."""
    # Postgres's GREATEST ignores NULL, so a first check sets it.
    Monitor.objects.filter(pk=monitor_id).update(
        last_checked_at=Greatest(F("last_checked_at"), Value(checked_at))
    )


def get_uptime(
    monitor: Monitor, days: int, now: datetime | None = None
) -> dict[str, Any]:
    """Uptime, coverage and p95 latency over the last `days` days, by Postgres.

    No check rows are loaded into Python.
    `now` is injectable so tests can pin the clock; production leaves it None.
    """
    now = now or timezone.now()
    totals = uptime.totals(Q(monitor=monitor), days, now).get(monitor.pk)
    times = uptime.time_per_day(Q(pk=monitor.pk), days, now).get(monitor.pk)
    return {"days": days, **uptime.summarise(totals, uptime.in_all(times))}


def get_breakdown(
    monitor: Monitor, days: int, *, per_day: bool = False, now: datetime | None = None
) -> dict[str, Any]:
    """The monitor's checks over the last `days` days by outcome, status class and
    code, and cause, with uptime and its p95s; with `per_day`, the same per UTC day.
    `now` is injectable, as for get_uptime()."""
    return breakdown.read(monitor, days, per_day, now or timezone.now())


def get_reliability(
    days: int | None = None,
    month: str | None = None,
    team: TeamFilter = None,
    now: datetime | None = None,
) -> dict[str, Any]:
    """The reliability report over `days` UTC days or a UTC `month` (YYYY-MM), of
    every monitor, one team's part (`team`, its id) or the part in no team
    (NO_TEAM). Every member and API key reads it (docs/adr/0036). `now` is
    injectable, as for get_uptime()."""
    return reliability.report(*_reported(days, month, team, now))


def reliability_of_teams(
    limit: int, offset: int, **asked: Any
) -> tuple[int, list[dict[str, Any]]]:
    """The count of the report's teams and a page of them; `asked` as for
    get_reliability()."""
    return reliability.teams(*_reported(**asked), limit, offset)


def reliability_of_monitors(
    limit: int, offset: int, **asked: Any
) -> tuple[int, list[dict[str, Any]]]:
    """As reliability_of_teams(), of its monitors."""
    return reliability.monitors(*_reported(**asked), limit, offset)


def _reported(
    days: int | None = None,
    month: str | None = None,
    team: TeamFilter = None,
    now: datetime | None = None,
) -> tuple[reliability.Period, TeamFilter, datetime]:
    now = now or timezone.now()
    period = reliability.period(days, month, now)
    if isinstance(team, int):
        team = given_team(team, "team").pk
    return period, team, now


def _save(monitor: Monitor, update_fields: list[str] | None = None) -> None:
    """Save, turning a violated constraint into its domain error.

    There is no "is the name free?" query first: two requests could both see "free".
    The unique constraint decides. atomic() wraps the INSERT/UPDATE in a savepoint,
    so a failure doesn't break a surrounding transaction (e.g. in tests).
    """
    try:
        with transaction.atomic():
            monitor.save(update_fields=update_fields)
    except IntegrityError as exc:
        constraint = violated_constraint(exc)
        if constraint == "uq_monitor_name":
            raise MonitorNameTaken(monitor.name) from exc
        if constraint == TEAM_FOREIGN_KEY:
            raise UnknownTeam("team_id") from exc
        if constraint == "ck_monitor_timeout_below_interval":
            _read_unwritten(monitor, "interval_s", update_fields)
            raise TimeoutNotBelowInterval(monitor.interval_s) from exc
        if constraint == "ck_monitor_degraded_below_timeout":
            _read_unwritten(monitor, "timeout_s", update_fields)
            raise DegradedNotBelowTimeout(monitor.timeout_s) from exc
        raise


def _read_unwritten(
    monitor: Monitor, field: str, update_fields: list[str] | None
) -> None:
    """The stored value of a field the save did not write: another request may have
    stored a new one after this one read it."""
    if update_fields is None or field in update_fields:
        return
    try:
        monitor.refresh_from_db(fields=[field])
    except Monitor.DoesNotExist:
        raise MonitorNotFound(monitor.pk) from None
