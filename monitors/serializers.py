import re
from datetime import datetime
from typing import Any, cast

import httpx
from django.conf import settings
from django.utils import timezone
from django.utils.dateparse import parse_datetime
from drf_spectacular.utils import extend_schema_field, extend_schema_serializer
from rest_framework import serializers
from rest_framework.fields import empty
from rest_framework.renderers import JSONRenderer

from core import lookups, ssrf
from notifications import fallback
from notifications import log as delivery_log
from notifications.models import Delivery, Destination, Reason, Scope
from notifications.strategies import ConfirmedBy
from orgs.policy import MAX_MAINTENANCE, Actor
from orgs.serializers import MemberSerializer
from teams.serializers import TeamSummarySerializer

from . import breakdown, targets, thresholds
from .models import (
    EXPECTABLE_CODES,
    MAX_EXPECTED_CODES,
    Alert,
    Check,
    CheckOutcome,
    Incident,
    Monitor,
    Severity,
    StatusClass,
)
from .reliability import WINDOWS_DAYS as RELIABILITY_DAYS
from .report_sums import LOW_NAMED
from .services import NO_CONTACT, NO_TEAM
from .state import State, Status, state_of
from .thresholds import ThresholdSource
from .verdict import passed

OUTCOME_HELP = (
    "`up`: answered as expected; `degraded`: answered as expected, but slower than "
    "the monitor's slow-response threshold (`latency_threshold`); `down`: anything "
    "else, the reason in `error_type`; `invalid`: judged nothing, because the "
    "connection failed while Pulse's own path to that network failed too (what was "
    "seen in `error_type`). What Pulse's own request got, not the traffic of the "
    "service's users. Values may be added."
)
OK_HELP = "Whether the check passed: `outcome` is `up` or `degraded`."
STATE_HELP = (
    "`down` while an `availability` incident is open; else `degraded` while a "
    "`latency` one is; else `maintenance` while a window is; else `unknown` when "
    "Pulse has no result newer than its freshness limit, the larger of 3 × "
    "`interval_s` and 180 s, or none at all; else `up`. Values may be added: show "
    "one you do not know as unknown."
)
PUBLIC_STATE_HELP = (
    "`down` while an `availability` incident is open; else `degraded` while a "
    "`latency` one is; else `maintenance` while a window is; else `unknown` when "
    "Pulse has no result recent enough for how often the monitor is checked (three "
    "of its check intervals, never less than 180 s), or none at all; else `up`. "
    "Values may be added: show one you do not know as unknown."
)
STALE_HELP = (
    "True when the state is `down` or `degraded` and Pulse has no result recent "
    "enough, by the rule `state` gives for `unknown`: the incident is still open, "
    "and nobody is watching it now."
)
ROUTED_HELP = (
    "Whether an `availability` incident opening now, at the monitor's severity, would "
    "be told to a destination of the organization or of the monitor, a fallback one "
    "included; its contact's own does not count. "
    "`GET /t/<slug>/monitors/<id>/routing/` says which. Neither an open incident nor a "
    "maintenance window changes it."
)
AVAILABILITY_TARGET_HELP = (
    "Its availability target in percent, from 90 to 99.999 with at most 3 "
    "decimals: the reliability report says whether it was met and how much of its "
    "error budget was used. Information, not a contractual SLA. Its team's target "
    "does not apply to it. null: none, the default."
)

AVAILABILITY_TARGET_FROM_HELP = (
    "The UTC day `availability_target` applies from: the day after it was set, or the "
    "day the monitor was created with it. Until then another change replaces "
    "it, and the target in force sent again cancels it. When `availability_target` is "
    "null, the first day without one; null when there never was one. The reliability "
    "report judges each day by the target in force on it."
)
AVAILABILITY_TARGET_IN_FORCE_HELP = (
    "The target that applies today (UTC), in percent: `availability_target` once its "
    "day has come, the one before it until then. null: none."
)


# The JSON object services._monitors() builds in SQL.
class LatestCheckSerializer(serializers.Serializer[dict[str, Any]]):
    """The monitor's newest check. null before its first one."""

    checked_at = serializers.DateTimeField()
    outcome = serializers.ChoiceField(
        choices=CheckOutcome.choices, help_text=OUTCOME_HELP
    )
    ok = serializers.BooleanField(help_text=OK_HELP)
    status_code = serializers.IntegerField(allow_null=True)
    latency_ms = serializers.IntegerField()
    error_type = serializers.ChoiceField(
        choices=Check.ErrorType.choices, allow_null=True
    )

    def to_representation(self, instance: dict[str, Any]) -> dict[str, Any]:
        # JSON has no timestamp type, so Postgres sends checked_at as text. Parsed
        # here, it is rendered like every other timestamp in the API.
        checked_at = parse_datetime(instance["checked_at"])
        return super().to_representation(
            {**instance, "checked_at": checked_at, "ok": passed(instance["outcome"])}
        )


# What no Postgres text can hold: NUL, and half of a surrogate pair.
UNSTORABLE = re.compile("[\x00\ud800-\udfff]")
MAX_ASSERTIONS = 20
MAX_ASSERTIONS_BYTES = 2048  # docs/adr/0023-json-assertions.md, amended 2026-12-26


class MonitorTagSerializer(serializers.Serializer[dict[str, Any]]):
    """A tag on a monitor."""

    id = serializers.IntegerField()
    name = serializers.CharField()


@extend_schema_field(
    {
        "type": "object",
        "additionalProperties": {"type": "string"},
        "minProperties": 1,
        "maxProperties": MAX_ASSERTIONS,
        "example": {"status": "ok"},
    }
)
class AssertionsField(serializers.JSONField):
    """Any JSON here; validate_assertions refuses all but a flat object of strings."""


class SeverityField(serializers.ChoiceField):
    """A Severity, stored as a number, by its name."""

    def __init__(self, **kwargs: Any) -> None:
        super().__init__(choices=[(name, name) for name in Severity.labels], **kwargs)

    def to_internal_value(self, data: Any) -> Severity:  # type: ignore[override]
        return Severity[super().to_internal_value(data).upper()]

    def to_representation(self, value: int) -> str:  # type: ignore[override]
        return str(Severity(value).label)


class ListInEveryWrite(serializers.ListField):
    """Required in a PATCH too, where DRF would skip it: a write replaces the pair."""

    def validate_empty_values(self, data: Any) -> tuple[bool, Any]:
        if data is empty:
            self.fail("required")
        return super().validate_empty_values(data)


class ExpectedStatusSerializer(serializers.Serializer[Monitor]):
    """The statuses a passing check answers."""

    classes = ListInEveryWrite(
        child=serializers.ChoiceField(choices=StatusClass.choices),
        max_length=len(StatusClass),
        source="expected_status_classes",
    )
    codes = ListInEveryWrite(
        child=serializers.IntegerField(
            min_value=EXPECTABLE_CODES.start, max_value=EXPECTABLE_CODES.stop - 1
        ),
        max_length=MAX_EXPECTED_CODES,
        source="expected_status_codes",
    )

    def validate(self, attrs: dict[str, Any]) -> dict[str, Any]:
        classes = sorted(set(attrs["expected_status_classes"]))
        codes = sorted(set(attrs["expected_status_codes"]))
        if not classes and not codes:
            raise serializers.ValidationError("Expect at least one class or code.")
        return {"expected_status_classes": classes, "expected_status_codes": codes}


class LatencyThresholdSerializer(serializers.Serializer[thresholds.Threshold]):
    """The slow-response threshold that applies: a correct answer slower than `ms`
    is `degraded`."""

    ms = serializers.IntegerField()
    # The metaclass takes declared fields off the class: this is not Field.source.
    source = serializers.ChoiceField(  # type: ignore[assignment]
        choices=ThresholdSource.choices,
        help_text="`monitor`: its own `degraded_latency_ms`; `team`: its team's "
        "default.",
    )


# Fields, limits and the URL validator all come from the Monitor model.
class MonitorSerializer(serializers.ModelSerializer[Monitor]):
    """A URL Pulse checks every `interval_s` seconds."""

    # Read only, loaded with the monitor (services._monitors), or given to a new one.
    team = TeamSummarySerializer(
        read_only=True,
        allow_null=True,
        help_text="The team it belongs to. null: the organization's own.",
    )
    contact = MemberSerializer(
        read_only=True,
        allow_null=True,
        help_text="The person to ask about it; it gives no access. The creator, "
        "unless creation named someone else (`contact_id`); null: nobody. "
        "`PUT /t/<slug>/monitors/<id>/contact/` changes it.",
    )
    # Absent on a monitor that was not loaded through services._monitors(), which
    # is only one just created: it has no checks, and allow_null renders null.
    latest_check = LatestCheckSerializer(read_only=True, allow_null=True)
    # From target_history.dates(). Absent on a monitor just created without a target,
    # as latest_check is.
    availability_target_from = serializers.DateField(
        read_only=True, allow_null=True, help_text=AVAILABILITY_TARGET_FROM_HELP
    )
    availability_target_in_force = serializers.DecimalField(
        max_digits=6,
        decimal_places=3,
        read_only=True,
        allow_null=True,
        help_text=AVAILABILITY_TARGET_IN_FORCE_HELP,
    )

    # What ModelSerializer would make of the model's JSONField, documented as the
    # object validate_assertions accepts.
    assertions = AssertionsField(
        required=False,
        allow_null=True,
        help_text=(
            "JSON keys and the string each must equal: at most 20, and at most "
            "2,048 bytes in all, as this API writes them. When set, a check asks for "
            "JSON, ignores the status code and passes only if every key has its "
            "value. A body over 1 MiB, decompressed, fails: only its first MiB is "
            "read. null: judge by `expected_status`."
        ),
    )

    expected_status = ExpectedStatusSerializer(
        source="*",
        required=False,
        help_text=(
            "An answer passes when its code is in `codes` or its class is in "
            "`classes`. Any code from 200 to 599, registered or not; 1xx is never "
            "a final answer. Ignored when `assertions` is set; an answer from 600 "
            "to 999 never passes. Redirects are not followed. Both lists in every "
            "write, which replaces them; repeats are removed and both are sorted. "
            'A new monitor without it expects any 2xx: `{"classes": ["2xx"], '
            '"codes": []}`.'
        ),
    )

    latency_threshold = serializers.SerializerMethodField(
        help_text="The slow-response threshold that applies, and where it comes "
        "from: `degraded_latency_ms`, else its team's default. null: neither is "
        "set, and no check is `degraded`. A team default at or above `timeout_s` "
        "× 1000 is shown, and no answer is ever slower than it without being a "
        "timeout."
    )

    severity = SeverityField(
        required=False,
        help_text="How much an incident of it matters: `info`, `warning` or "
        "`critical` (a new monitor's, unless sent). An incident keeps the one its "
        "monitor had when it opened. The organization's routes can send only the "
        "more severe to a destination.",
    )

    tags = serializers.SerializerMethodField(
        help_text="Its tags, by name, which alert routes can filter on. "
        "`PUT /t/<slug>/monitors/<id>/tags/<tag_id>/` puts one on it."
    )

    state = serializers.SerializerMethodField(help_text=STATE_HELP)
    stale = serializers.SerializerMethodField(help_text=STALE_HELP)
    routed = serializers.SerializerMethodField(help_text=ROUTED_HELP)

    # Model properties: the server's thresholds times interval_s, never written.
    time_to_detect_s = serializers.IntegerField(
        read_only=True,
        help_text=(
            "About the longest an outage, or a run of slow answers, goes "
            "unnoticed: an incident of either kind opens after "
            "`PULSE_FAIL_THRESHOLD` failed or slow checks in a row (3 unless the "
            "operator changed it), one every `interval_s`. An intermittent fault, "
            "about 3 failed checks in 10 over the last 30, takes longer."
        ),
    )
    time_to_resolve_s = serializers.IntegerField(
        read_only=True,
        help_text=(
            "About how long an incident of either kind stays open once the URL is "
            "back, or fast again: it resolves after `PULSE_OK_THRESHOLD` passing, "
            "or fast, checks in a row (2 unless the operator changed it), one "
            "every `interval_s`. One that opened on an intermittent fault, or soon "
            "after the previous one ended, takes more: its `recovery_passes`, up to "
            "10 unless the operator raised that number."
        ),
    )

    class Meta:
        model = Monitor
        fields = [
            "id",
            "name",
            "url",
            "team",
            "contact",
            "method",
            "expected_status",
            "degraded_latency_ms",
            "latency_threshold",
            "availability_target",
            "availability_target_from",
            "availability_target_in_force",
            "timeout_s",
            "interval_s",
            "time_to_detect_s",
            "time_to_resolve_s",
            "assertions",
            "severity",
            "tags",
            "is_public",
            "created_at",
            "last_checked_at",
            "next_check_at",
            "maintenance_until",
            "maintenance_started_at",
            "latest_check",
            "state",
            "stale",
            "routed",
        ]
        read_only_fields = [
            "id",
            "created_at",
            "last_checked_at",
            "next_check_at",
            "maintenance_started_at",
        ]
        # ModelSerializer adds a UniqueValidator to `name` (from the model's
        # UniqueConstraint): a SELECT before the INSERT that answers 400 and still
        # races. Uniqueness is left to the database instead; the service turns a
        # violation into 409. max_length is kept: DRF adds it separately.
        extra_kwargs: dict[str, dict[str, Any]] = {
            "name": {"validators": [], "help_text": "Unique in the organization."},
            # The rest: what the API's docs say of each field.
            "url": {
                "help_text": "http or https. Every member of the organization can "
                "read it: put no token or other secret in it. A user name or "
                "password before the host (`user:password@`) is refused. Its host "
                "must not be on a private or internal address. Redirects are not "
                "followed: a check sees the 3xx."
            },
            "timeout_s": {
                "help_text": "Seconds a check may take in all. Less than `interval_s`."
            },
            "degraded_latency_ms": {
                "help_text": "Its slow-response threshold: a correct answer slower "
                "than this many milliseconds is `degraded`, and a run of them opens "
                "a `latency` incident, alerted where its availability incidents "
                "are. Below `timeout_s` × 1000. null: its team's default, if any."
            },
            "interval_s": {"help_text": "Seconds between checks, up to a day."},
            "availability_target": {"help_text": AVAILABILITY_TARGET_HELP},
            "is_public": {
                "help_text": "Shown on the organization's public status page, with "
                "the incidents opened since it was last made public. Changing it, "
                "or `name` while it is true, needs the lead of the monitor's team, "
                "an admin or the owner."
            },
            "last_checked_at": {"help_text": "null before the first check."},
            "next_check_at": {"help_text": "When the next check is due."},
            "maintenance_until": {
                "help_text": "While in the future, checks run and are recorded as "
                "run during maintenance, which uptime leaves out, and no incident "
                "opens. An incident open since before the window still resolves "
                "when checks pass, and its checks still count in uptime. A time "
                "without an offset is UTC. null: no maintenance. A member of the "
                "monitor's team may set an end at most 24 hours after the window's "
                "start (`maintenance_started_at`), and shorten or end any window; "
                "its lead, an admin or the owner, further; nobody more than 92 days "
                "from now."
            },
            "maintenance_started_at": {
                "help_text": "When the current or the last window began: set by the "
                "change that opens one, kept by those that move its end. null: "
                "never in maintenance since it was recorded."
            },
        }

    @extend_schema_field(LatencyThresholdSerializer(allow_null=True))
    def get_latency_threshold(self, monitor: Monitor) -> dict[str, Any] | None:
        threshold = thresholds.degraded_latency(monitor)
        return None if threshold is None else LatencyThresholdSerializer(threshold).data

    @extend_schema_field(MonitorTagSerializer(many=True))
    def get_tags(self, monitor: Monitor) -> list[dict[str, Any]]:
        """One not loaded through services._monitors() was just created: it has none."""
        return getattr(monitor, "shown_tags", None) or []

    @extend_schema_field(serializers.ChoiceField(choices=State.choices))
    def get_state(self, monitor: Monitor) -> str:
        return str(self._status(monitor).state)

    @extend_schema_field(serializers.BooleanField())
    def get_stale(self, monitor: Monitor) -> bool:
        return self._status(monitor).stale

    def get_routed(self, monitor: Monitor) -> bool:
        """From the context, which the view reads for the whole page at once."""
        return monitor.pk not in self.context["unrouted"]

    def _status(self, monitor: Monitor) -> Status:
        """Every monitor of one answer judged on the same clock. One not loaded
        through services._monitors() was just created: no incident is open."""
        context = cast(dict[str, Any], self.context)
        now: datetime = context.setdefault("now", timezone.now())
        open_kinds: list[str] = getattr(monitor, "open_incident_kinds", None) or []
        return state_of(monitor, open_kinds, now)

    def validate_url(self, value: str) -> str:
        """Refuse a URL whose host is on an address checks may not call.

        A host that does not resolve, or not in time, is accepted: there is nothing
        to reach, and each check resolves it again before connecting.
        """
        actor: Actor = self.context["actor"]
        try:
            lookups.judge(
                value,
                allowed_private_hosts=frozenset(settings.PULSE_ALLOWED_PRIVATE_HOSTS),
                caller=f"member:{actor.membership_id}:key:{actor.key_id}",
            )
        except ssrf.BlockedAddress:
            raise serializers.ValidationError(
                "This host is on a private or internal address, which Pulse does not check."
            ) from None
        except httpx.InvalidURL:
            raise serializers.ValidationError("Enter a valid URL.") from None
        except OSError:
            pass
        return value

    def validate_maintenance_until(self, value: datetime | None) -> datetime | None:
        if value is not None and value <= timezone.now():
            raise serializers.ValidationError(
                "Must be in the future. Send null to end maintenance now."
            )
        if value is not None and value > timezone.now() + MAX_MAINTENANCE:
            raise serializers.ValidationError(
                f"Maintenance can end at most {MAX_MAINTENANCE.days} days from now."
            )
        return value

    def validate_assertions(self, value: object) -> dict[str, str] | None:
        """A JSONField accepts any JSON; we want a flat {key: expected string} object."""
        if value is None:
            return None
        if not isinstance(value, dict) or not value:
            raise serializers.ValidationError(
                'Must be a non-empty object: {"key": "expected value"}.'
            )
        if len(value) > MAX_ASSERTIONS:
            raise serializers.ValidationError(f"At most {MAX_ASSERTIONS} keys.")
        texts = [*value, *(v for v in value.values() if isinstance(v, str))]
        if any(UNSTORABLE.search(text) for text in texts):
            raise serializers.ValidationError(
                "A key or a value holds a character that cannot be stored."
            )
        for key, expected in value.items():
            if not isinstance(expected, str):
                raise serializers.ValidationError(
                    f'The expected value for "{key[:100]}" must be a string.'
                )
        # As answers write it: they have a limit too (docs/adr/0053, "Slow clients").
        if len(JSONRenderer().render(value)) > MAX_ASSERTIONS_BYTES:
            raise serializers.ValidationError(
                f"At most {MAX_ASSERTIONS_BYTES:,} bytes as JSON, all keys and values "
                "together."
            )
        return value


# POST /monitors/: a PATCH's fields and the team. Named Monitor, so that its request
# schema keeps its name, MonitorRequest.
@extend_schema_serializer(component_name="Monitor")
class MonitorCreateSerializer(MonitorSerializer):
    team_id = serializers.IntegerField(
        write_only=True,
        allow_null=True,
        help_text="The id of the team it belongs to, from `GET "
        "/t/<slug>/teams/`; null for the organization's own monitor, in no team. "
        "A PATCH that sends it changes nothing: `PUT "
        "/t/<slug>/monitors/<id>/team/` moves a monitor.",
    )
    contact_id = serializers.IntegerField(
        write_only=True,
        required=False,
        allow_null=True,
        help_text="The membership id of its contact, an active member; null for "
        "nobody. Without it, you are its contact (nobody, for a key). Anyone but "
        "yourself, or nobody, takes what setting the contact takes. A PATCH that "
        "sends it changes nothing: `PUT /t/<slug>/monitors/<id>/contact/` does.",
    )

    class Meta(MonitorSerializer.Meta):
        fields = [*MonitorSerializer.Meta.fields, "team_id", "contact_id"]


class MonitorContactSerializer(serializers.Serializer[Any]):
    """Who the contact becomes: by membership id, or by email."""

    contact_id = serializers.IntegerField(
        required=False,
        allow_null=True,
        help_text="An active member's id (`GET /t/<slug>/members/`); null for nobody.",
    )
    email = serializers.EmailField(
        required=False,
        max_length=254,
        help_text="An active member's email, in any case: what a lead knows of a "
        "colleague.",
    )

    def validate(self, attrs: dict[str, Any]) -> dict[str, Any]:
        sent = {"contact_id", "email"} & set(attrs)
        if len(sent) == 2:
            raise serializers.ValidationError("Send contact_id or email, not both.")
        if not sent:
            raise serializers.ValidationError("Send contact_id or email.")
        return attrs


class MonitorTeamSerializer(serializers.Serializer[Any]):
    """Where the monitor goes."""

    team_id = serializers.IntegerField(
        allow_null=True,
        help_text="The id of one of the organization's teams, from `GET "
        "/t/<slug>/teams/`; null for organization level, in no team.",
    )


# At most 19 digits: a bigint's, and int() refuses more than 4,300.
TEAM_FILTER = rf"^(?:[0-9]{{1,19}}|{NO_TEAM})$"
NOT_A_TEAM_FILTER = f"A team's id, or {NO_TEAM}."


class MonitorListQuerySerializer(serializers.Serializer[Any]):
    """Validates the query string of GET /monitors/, given as a plain dict."""

    team = serializers.RegexField(
        TEAM_FILTER,
        required=False,
        error_messages={"invalid": NOT_A_TEAM_FILTER, "blank": NOT_A_TEAM_FILTER},
    )
    # Not a BooleanField, which also takes 1, yes, on and the like.
    in_maintenance = serializers.ChoiceField(["true", "false"], required=False)
    contact = serializers.ChoiceField([NO_CONTACT], required=False)
    routed = serializers.ChoiceField(["true", "false"], required=False)

    def validate_team(self, value: str) -> int | str:
        return value if value == NO_TEAM else int(value)

    def validate_in_maintenance(self, value: str) -> bool:
        return value == "true"

    def validate_routed(self, value: str) -> bool:
        return value == "true"


CLOSED_REASON_HELP = (
    "How it ended, null while it is open: `recovered` (passing checks in a row) or "
    "`monitor_deleted` (the monitor was deleted while it was open: monitoring "
    "stopped, the outage did not end). Values may be added."
)
ENDED_HELP = "When it ended, whichever way (`closed_reason`); null while it is open."
# Written once, when the incident opens (docs/adr/0004).
EVIDENCE_HELP = {
    "pattern": "How it opened: `outage`, checks failing in a row; `repeat`, the same "
    "soon after the previous incident of this kind ended; `intermittent`, failures "
    "scattered among passes. null: opened by hand, or by a release that did not "
    "record it. Only an incident Pulse opens has one, and no route lists those yet. "
    "Values may be added.",
    "recovery_passes": "How many checks in a row must pass, or be fast for "
    "`latency`, to end it. Set when it opens and never changed. null: opened by a "
    "release that did not record it.",
    "first_failed_at": "When the first check counted to open it was made. null as "
    "`pattern`.",
    "error_type": "Why the check that opened it failed, as in the monitor's "
    "`latest_check`. null for `latency`, and as `pattern`.",
    "status_code": "The code that check got. null when no answer came, and as "
    "`pattern`.",
    "fail_threshold": "How many failed, or slow, checks it took to open it: in a "
    "row, or for `intermittent` among the latest. null as `pattern`.",
    "interval_s": "The monitor's `interval_s` when it opened. null as `pattern`.",
}


class IncidentSerializer(serializers.ModelSerializer[Incident]):
    """An incident: a time the monitor was down or slow, by `kind`."""

    closed_reason = serializers.ChoiceField(
        choices=Incident.ClosedReason.choices,
        source="ending",
        read_only=True,
        allow_null=True,
        help_text=CLOSED_REASON_HELP,
    )

    class Meta:
        model = Incident
        fields = [
            "id",
            "monitor",
            "kind",
            "opened_at",
            "resolved_at",
            "closed_reason",
            "cause",
            *EVIDENCE_HELP,
        ]
        read_only_fields = ["id", "monitor", "opened_at", "resolved_at", *EVIDENCE_HELP]
        # The "one open incident per kind" rule is enforced by the database, not by DRF.
        validators: list[Any] = []
        extra_kwargs = {
            "kind": {
                "help_text": "`availability`: failed checks; `latency`: correct "
                "answers slower than the monitor's threshold. Each kind opens and "
                "resolves on its own."
            },
            "cause": {
                "help_text": "Why, in a few words: written by Pulse for one it "
                "opened, given or empty for one opened by hand."
            },
            "resolved_at": {"help_text": ENDED_HELP},
            **{name: {"help_text": help} for name, help in EVIDENCE_HELP.items()},
        }


UPTIME_WINDOWS_DAYS = [7, 30, 90]


class UptimeQuerySerializer(serializers.Serializer[Any]):
    """Validates the query string of GET /monitors/<id>/uptime/."""

    days = serializers.ChoiceField(choices=UPTIME_WINDOWS_DAYS, default=7)


PER_DAY = "day"


class BreakdownQuerySerializer(UptimeQuerySerializer):
    """Validates the query string of GET /monitors/<id>/breakdown/."""

    per = serializers.ChoiceField(choices=[PER_DAY], required=False)


DAYS_OR_MONTH = "Give days or month, not both."


class ReliabilityQuerySerializer(serializers.Serializer[Any]):
    """Validates the query string of GET /reliability/, given as a plain dict. Which
    months may be asked for depends on the day: services.get_reliability() says."""

    days = serializers.ChoiceField(choices=RELIABILITY_DAYS, required=False)
    month = serializers.CharField(required=False, allow_blank=True)
    team = serializers.RegexField(
        TEAM_FILTER,
        required=False,
        error_messages={"invalid": NOT_A_TEAM_FILTER, "blank": NOT_A_TEAM_FILTER},
    )

    def validate_team(self, value: str) -> int | str:
        return value if value == NO_TEAM else int(value)

    def validate(self, attrs: dict[str, Any]) -> dict[str, Any]:
        if "days" in attrs and "month" in attrs:
            raise serializers.ValidationError({"month": [DAYS_OR_MONTH]})
        return attrs


# What the views answer as dicts, described for the OpenAPI schema. They shape
# nothing; tests/core/test_openapi.py compares them with real answers.


class MonitorOpenIncidentSerializer(serializers.Serializer[Any]):
    """An incident of the monitor still open."""

    id = serializers.IntegerField()
    kind = serializers.ChoiceField(choices=Incident.Kind.choices)
    cause = serializers.CharField(allow_blank=True)
    opened_at = serializers.DateTimeField()


# services.CheckNowResult.
class CheckResultSerializer(serializers.Serializer[Any]):
    """What one request to the monitor's URL found, not recorded, then the monitor
    as its scheduled checks left it."""

    outcome = serializers.ChoiceField(
        choices=CheckOutcome.choices, help_text=OUTCOME_HELP
    )
    ok = serializers.BooleanField(help_text=OK_HELP)
    status_code = serializers.IntegerField(
        allow_null=True,
        help_text="As it came, from 100 to 999; from 600 on, always `down`. null "
        "when no answer came.",
    )
    latency_ms = serializers.IntegerField()
    error_type = serializers.ChoiceField(
        choices=Check.ErrorType.choices,
        allow_null=True,
        help_text=(
            "Why it failed, null when it passed. `timeout`: no answer within "
            "`timeout_s`, or one that came after it; `wrong_status`: a code "
            "`expected_status` does not list, or one from 600 to 999; "
            "`assertion_failed`: a key "
            "of `assertions` missing or different; `blocked`: the host is on a "
            "private or internal address; `tls`: the TLS handshake failed or the "
            "certificate was refused (expired, self-signed, another name); "
            "`error`: anything else, such as a connection reset. Values may be "
            "added."
        ),
    )
    recorded = serializers.BooleanField(
        help_text="Always false: this result is only in this answer. It is not the "
        "monitor's `latest_check` and changes no figure, state, incident or alert."
    )
    state = serializers.ChoiceField(
        choices=State.choices,
        help_text="The monitor's state, from its scheduled checks and open "
        "incidents, never from this result.",
    )
    open_incidents = MonitorOpenIncidentSerializer(
        many=True,
        help_text="Oldest first, at most one of each kind. This result closes none: "
        "each ends once enough scheduled checks in a row pass (see "
        "`time_to_resolve_s` of the monitor).",
    )
    next_check_at = serializers.DateTimeField(
        help_text="When the next scheduled check is due."
    )


UPTIME_HELP = (
    "Of the time observed outside maintenance, the share up: each check counts for the "
    "time until the next one, at most its interval plus 10 seconds, as up unless it "
    "was `down`. Two decimals. null when no time was observed. Unobserved time is left "
    "out, not counted as up: see `coverage_percent`."
)
COVERAGE_HELP = (
    "Of the time the monitor was monitored, outside maintenance, the share a check "
    "stands for. Floored to two decimals: 100 only when it is all of it. null when "
    "there is no such time."
)
UNOBSERVED_HELP = (
    "Minutes monitored, outside maintenance, that no check stands for: neither up nor "
    "down. Rounded up to two decimals."
)
MAINTENANCE_HELP = (
    "Of the time the monitor was monitored, the share in maintenance, left out of "
    "`uptime_percent`. Two decimals. null when there is no such time."
)
CHECKS_DUE_HELP = (
    "The checks the monitor's interval asked for, whatever became of them; each past "
    "interval counts for the time it was set."
)
COMPLETION_HELP = (
    "Of `checks_due`, the share made, `invalid` ones included. Floored to two "
    "decimals, at most 100. null when none was due. Information only: `coverage_percent` "
    "says how much of the time was observed."
)


# services.get_uptime().
class UptimeSerializer(serializers.Serializer[Any]):
    """The monitor's time and checks over the last `days` days, from the top of the
    hour they begin in."""

    days = serializers.ChoiceField(choices=UPTIME_WINDOWS_DAYS)
    uptime_percent = serializers.FloatField(allow_null=True, help_text=UPTIME_HELP)
    maintenance_percent = serializers.FloatField(
        allow_null=True, help_text=MAINTENANCE_HELP
    )
    p95_latency_ms = serializers.IntegerField(
        allow_null=True,
        help_text="The nearest rank: the smallest latency that at least 95% of the "
        "checks did not exceed. Exact over 7 days, within 5% over 30 and 90. null "
        "when there was no check.",
    )
    checks = serializers.IntegerField(
        help_text="Every judged check, maintenance included; `invalid` ones are not."
    )
    coverage_percent = serializers.FloatField(allow_null=True, help_text=COVERAGE_HELP)
    unobserved_minutes = serializers.FloatField(help_text=UNOBSERVED_HELP)
    checks_due = serializers.IntegerField(help_text=CHECKS_DUE_HELP)
    completion_percent = serializers.FloatField(
        allow_null=True, help_text=COMPLETION_HELP
    )


# reliability.report().
RATIO_HELP = (
    "Of the observed time (outside maintenance), the share not `down`, from 0 to 1, "
    "never rounded. null with no observed time."
)
AVAILABILITY_TEXT_HELP = (
    "The ratio as a percent, floored to two decimals: `99.99+` above 99.99% and "
    "below 100%, `100.00` only when none of the observed time was `down`. null with no "
    "observed time."
)
SLOW_HELP = (
    "Of the observed time that was not `down`, the share `degraded`, floored to two "
    "decimals. null with none."
)
SHARE_MAINTENANCE_HELP = (
    "Of the time monitored, the share in maintenance, floored to two decimals. null "
    "with none."
)
SHARE_COVERED_HELP = (
    "Of the time monitored outside maintenance, the share a check stands for, floored "
    "to two decimals. null with none."
)
COVERAGE_REQUIRED_HELP = (
    "The coverage the period requires: PULSE_LOW_COVERAGE_PERCENT (90 by default) as it "
    "was when each day was stored, each day weighing its time monitored outside "
    "maintenance. A day not stored yet takes the setting of now. Floored to two "
    "decimals. null with no time to observe."
)
LOW_COVERAGE_HELP = (
    "Coverage, before rounding, is below what the period requires, or there was no "
    "time to observe: the availability rests on less than it should."
)


class IncidentKindFiguresSerializer(serializers.Serializer[Any]):
    """The incidents of one kind that overlap the period."""

    count = serializers.IntegerField(help_text="Those open at any time in the period.")
    open = serializers.IntegerField(help_text="Of those, the ones still open at `to`.")
    recovered = serializers.IntegerField(
        help_text="Those that ended in the period by passing checks."
    )
    closed_by_deletion = serializers.IntegerField(
        help_text="Those that ended in the period because the monitor was deleted."
    )
    total_seconds = serializers.IntegerField(
        help_text="Their time inside the period, in monitor-seconds."
    )
    longest_seconds = serializers.IntegerField(
        help_text="The longest one's time inside the period; 0 with none."
    )
    mean_seconds_to_resolve = serializers.IntegerField(
        allow_null=True,
        help_text="The mean whole length of those `recovered` in the period, "
        "opened before it or not. null with none.",
    )


class IncidentFiguresSerializer(serializers.Serializer[Any]):
    """Incidents by kind."""

    availability = IncidentKindFiguresSerializer()
    latency = IncidentKindFiguresSerializer()


PURGED_NAME_HELP = (
    "null for a monitor purged after its deletion: its figures and incidents are "
    "kept, its name is not."
)


class WorstMonitorSerializer(serializers.Serializer[Any]):
    """The monitor with the lowest availability, the lowest id first on a tie."""

    id = serializers.IntegerField()
    name = serializers.CharField(allow_null=True, help_text=PURGED_NAME_HELP)
    availability_ratio = serializers.FloatField(help_text=RATIO_HELP)
    availability_percent = serializers.CharField(help_text=AVAILABILITY_TEXT_HELP)


class ReliabilityTargetSerializer(serializers.Serializer[Any]):
    """A stretch of the period's days with one availability target, judged on those
    days alone (docs/adr/0065). Information, not a contractual SLA."""

    from_ = serializers.DateField(help_text="Its first UTC day in the period.")
    to = serializers.DateField(help_text="Its last UTC day in the period, included.")
    availability_target = serializers.DecimalField(
        max_digits=6, decimal_places=3, help_text="The target, in percent."
    )
    met = serializers.BooleanField(
        allow_null=True,
        help_text="Whether the exact availability ratio is at or above the target. "
        "null: no verdict, see `reason`.",
    )
    reason = serializers.ChoiceField(
        choices=[targets.INSUFFICIENT_COVERAGE, targets.ESTIMATED_TIME],
        allow_null=True,
        help_text="Why there is no verdict. `insufficient_coverage`: too little was "
        "observed (for a team: of one of its monitors, `low_coverage_monitors`), or "
        "nothing. `estimated_time`: some of the time was summed up by a release that "
        "did not record it, and is estimated. null when `met` is given.",
    )
    budget_used_percent = serializers.FloatField(
        allow_null=True,
        help_text="The share of observed time down, as a percent of the share the "
        "target allows (100 − target): above 100 when overspent. Rounded up to two "
        "decimals. null with no observed time.",
    )
    budget_percent_left = serializers.FloatField(
        allow_null=True,
        help_text="100 − `budget_used_percent`: negative when overspent. null with "
        "no observed time.",
    )
    availability_ratio = serializers.FloatField(
        allow_null=True, help_text="The exact ratio `met` judges."
    )
    availability_percent = serializers.CharField(
        allow_null=True, help_text=AVAILABILITY_TEXT_HELP
    )
    coverage_percent = serializers.FloatField(
        allow_null=True, help_text=SHARE_COVERED_HELP
    )
    coverage_required_percent = serializers.FloatField(
        allow_null=True, help_text=COVERAGE_REQUIRED_HELP
    )
    low_coverage = serializers.BooleanField(help_text=LOW_COVERAGE_HELP)

    def get_fields(self) -> Fields:
        fields = super().get_fields()
        return {"from": fields.pop("from_"), **fields}


class ReliabilityTeamTargetSerializer(ReliabilityTargetSerializer):
    """As a stretch, judged on the mean of its monitors' availability in it."""

    low_coverage_monitors = serializers.ListField(
        child=serializers.IntegerField(),
        help_text="Ids of the monitors observed less than their days required, one "
        f"with no result at all included: the first {LOW_NAMED} by id. The team has no "
        "verdict while there is one, whatever its own `low_coverage`. A monitor in "
        "maintenance all the time is not one.",
    )
    low_coverage_monitor_count = serializers.IntegerField(
        help_text="How many there are in all."
    )


class ReliabilityMonitorTargetSerializer(ReliabilityTargetSerializer):
    """As a stretch, with the budget in minutes of the time it was observed."""

    budget_minutes = serializers.FloatField(
        allow_null=True,
        help_text="The minutes the target allows down: (100 − target)% of the "
        "monitor's `observed_minutes`. Rounded down to two decimals. null with no "
        "observed time.",
    )
    down_minutes = serializers.FloatField(
        allow_null=True,
        help_text="The observed minutes that were down; not incident time. Rounded up "
        "to two decimals. null with no observed time.",
    )
    unobserved_minutes = serializers.FloatField(
        help_text=f"Outside the budget. {UNOBSERVED_HELP}"
    )


class ReliabilityAggregateSerializer(serializers.Serializer[Any]):
    """The organization's or a team's figures: availability and the slow share are
    means of their monitors'; maintenance and coverage are shares of all their
    monitors' time together; incidents are summed."""

    monitors = serializers.IntegerField(help_text="Monitors with time in the period.")
    availability_ratio = serializers.FloatField(
        allow_null=True,
        help_text="The mean of its monitors' ratios, those with observed time.",
    )
    availability_percent = serializers.CharField(
        allow_null=True, help_text=AVAILABILITY_TEXT_HELP
    )
    worst_monitor = WorstMonitorSerializer(allow_null=True)
    slow_percent = serializers.FloatField(
        allow_null=True, help_text="The mean of its monitors' slow shares."
    )
    maintenance_percent = serializers.FloatField(
        allow_null=True, help_text=SHARE_MAINTENANCE_HELP
    )
    coverage_percent = serializers.FloatField(
        allow_null=True, help_text=SHARE_COVERED_HELP
    )
    coverage_required_percent = serializers.FloatField(
        allow_null=True, help_text=COVERAGE_REQUIRED_HELP
    )
    low_coverage = serializers.BooleanField(help_text=LOW_COVERAGE_HELP)
    incidents = IncidentFiguresSerializer()


class ReliabilityTeamSerializer(ReliabilityAggregateSerializer):
    """A team's figures, from its monitors' time in it."""

    id = serializers.IntegerField()
    name = serializers.CharField(
        allow_null=True, help_text="null for a team deleted since."
    )
    targets = ReliabilityTeamTargetSerializer(
        many=True,
        help_text="One for each stretch of days with one target, oldest first, those "
        "of a team deleted since included. Days without a target are not listed.",
    )


class TopErrorSerializer(serializers.Serializer[Any]):
    error_type = serializers.CharField(help_text="A cause of `down` checks.")
    checks = serializers.IntegerField()


class ReliabilityMonitorSerializer(serializers.Serializer[Any]):
    """One monitor's figures over its time in the period (in the team asked for)."""

    id = serializers.IntegerField()
    name = serializers.CharField(allow_null=True, help_text=PURGED_NAME_HELP)
    team = serializers.IntegerField(
        allow_null=True,
        help_text="Its team at the end of its time in the period; null: in no team.",
    )
    deleted_at = serializers.DateTimeField(
        allow_null=True, help_text="null while it is not deleted; kept after a purge."
    )
    availability_ratio = serializers.FloatField(allow_null=True, help_text=RATIO_HELP)
    availability_percent = serializers.CharField(
        allow_null=True, help_text=AVAILABILITY_TEXT_HELP
    )
    judged_checks = serializers.IntegerField(
        help_text="Its checks with a result, outside maintenance."
    )
    down_checks = serializers.IntegerField()
    invalid_checks = serializers.IntegerField(
        help_text="Checks that gave no result to judge: their time is unobserved."
    )
    slow_percent = serializers.FloatField(allow_null=True, help_text=SLOW_HELP)
    maintenance_percent = serializers.FloatField(
        allow_null=True, help_text=SHARE_MAINTENANCE_HELP
    )
    coverage_percent = serializers.FloatField(
        allow_null=True, help_text=SHARE_COVERED_HELP
    )
    coverage_required_percent = serializers.FloatField(
        allow_null=True, help_text=COVERAGE_REQUIRED_HELP
    )
    low_coverage = serializers.BooleanField(help_text=LOW_COVERAGE_HELP)
    observed_minutes = serializers.FloatField(
        help_text="Minutes a check stands for, outside maintenance. Rounded down to two "
        "decimals."
    )
    down_minutes = serializers.FloatField(
        help_text="Of those, the ones down; not incident time. Rounded up to two "
        "decimals."
    )
    unobserved_minutes = serializers.FloatField(help_text=UNOBSERVED_HELP)
    checks = serializers.IntegerField(
        help_text="Every check with a result, maintenance included."
    )
    checks_due = serializers.IntegerField(help_text=CHECKS_DUE_HELP)
    completion_percent = serializers.FloatField(
        allow_null=True, help_text=COMPLETION_HELP
    )
    p95_latency_ms = serializers.IntegerField(
        allow_null=True,
        help_text="From latency buckets, within 5%. null with no check.",
    )
    top_errors = TopErrorSerializer(
        many=True, help_text="Its three most frequent causes, most first."
    )
    incidents = IncidentFiguresSerializer()
    targets = ReliabilityMonitorTargetSerializer(
        many=True,
        help_text="One for each stretch of days with one target of its own, never its "
        "team's, oldest first, those of a purged monitor included. Days without a "
        "target are not listed. With `team`, each is judged only on the monitor's days "
        "in that team, though `from` and `to` show the whole stretch: the verdict can "
        "differ from the one without `team`.",
    )


class ReliabilityPeriodSerializer(serializers.Serializer[Any]):
    from_ = serializers.DateTimeField(help_text="00:00 UTC of its first day.")
    to = serializers.DateTimeField(
        help_text="Now, for a period that includes today; else 00:00 UTC after it."
    )
    days = serializers.IntegerField(allow_null=True)
    month = serializers.CharField(allow_null=True)

    def get_fields(self) -> Fields:
        fields = super().get_fields()
        fields["from"] = fields.pop("from_")
        return fields


class ReliabilitySerializer(serializers.Serializer[Any]):
    """The reliability report."""

    period = ReliabilityPeriodSerializer()
    notes = serializers.ListField(
        child=serializers.CharField(),
        help_text="The rules the figures follow, then how many teams and monitors have "
        "low coverage, in sentences.",
    )
    organization = ReliabilityAggregateSerializer()
    monitors_without_team = serializers.IntegerField(
        help_text="Monitors in no team for some or all of the period."
    )


class ReliabilityTeamPageSerializer(serializers.Serializer[Any]):
    """A page of the report's teams."""

    count = serializers.IntegerField(help_text="How many there are in all.")
    next = serializers.URLField(allow_null=True)
    previous = serializers.URLField(allow_null=True)
    results = ReliabilityTeamSerializer(many=True)


class ReliabilityMonitorPageSerializer(serializers.Serializer[Any]):
    """A page of the report's monitors."""

    count = serializers.IntegerField(help_text="How many there are in all.")
    next = serializers.URLField(allow_null=True)
    previous = serializers.URLField(allow_null=True)
    results = ReliabilityMonitorSerializer(many=True)


# breakdown.read(). The keys of `outcomes`, `status_classes` and `errors` are fixed,
# so each is an object with one integer property per key, named in get_fields().
Fields = dict[str, serializers.Field[Any, Any, Any, Any]]


class OutcomeCountsSerializer(serializers.Serializer[Any]):
    """Checks per outcome. `up`, `degraded` and `down` add up to `checks`; `invalid`
    checks judged nothing and are counted here only. Values may be added."""

    def get_fields(self) -> Fields:
        return {outcome: serializers.IntegerField() for outcome in CheckOutcome.values}


class StatusClassCountsSerializer(serializers.Serializer[Any]):
    """Checks per status class, summed from the codes received: `1xx` is 100 to 199,
    and so on to `5xx`; `other` is 600 to 999, codes the standard does not define,
    always `down`. Every key is there, 0 included."""

    def get_fields(self) -> Fields:
        return {key: serializers.IntegerField() for key in breakdown.STATUS_CLASSES}


class ErrorCountsSerializer(serializers.Serializer[Any]):
    """Checks per cause of failure, by `error_type`. Every cause is there, 0
    included. Causes may be added."""

    def get_fields(self) -> Fields:
        return {cause: serializers.IntegerField() for cause in Check.ErrorType.values}


class StatusCodeCountSerializer(serializers.Serializer[Any]):
    """One status code received, whatever the outcome of its checks."""

    code = serializers.IntegerField(min_value=100, max_value=999)
    name = serializers.CharField(
        allow_null=True,
        help_text="Python's name for it (`http.HTTPStatus`), never the server's own "
        "text. null for a code Python does not name, such as 520 or 999.",
    )
    checks = serializers.IntegerField()


P95_PASSING_HELP = (
    "Of the correct answers only, `up` and `degraded`: how fast the service answers, "
    "without the timeouts. null when there was none."
)


class BreakdownLatencySerializer(serializers.Serializer[Any]):
    """The 95th percentile (nearest rank) of the latency, in ms: exact over 7 days,
    within 5% over 30 and 90, as uptime's."""

    all = serializers.IntegerField(
        allow_null=True, help_text="Of every check. null when there was none."
    )
    passing = serializers.IntegerField(allow_null=True, help_text=P95_PASSING_HELP)


class BreakdownDayLatencySerializer(serializers.Serializer[Any]):
    """The day's 95th percentile of the latency, in ms."""

    passing = serializers.IntegerField(allow_null=True, help_text=P95_PASSING_HELP)


class BreakdownDaySerializer(serializers.Serializer[Any]):
    """One UTC day of the window."""

    date = serializers.DateField()
    checks = serializers.IntegerField()
    outcomes = OutcomeCountsSerializer()
    status_classes = StatusClassCountsSerializer()
    p95_latency_ms = BreakdownDayLatencySerializer()
    coverage_percent = serializers.FloatField(
        allow_null=True, help_text=f"Of this day. {COVERAGE_HELP}"
    )
    unobserved_minutes = serializers.FloatField(
        help_text=f"Of this day. {UNOBSERVED_HELP}"
    )


class BreakdownSerializer(serializers.Serializer[Any]):
    """The monitor's checks over the last `days` days, broken down."""

    # Named in a dict: `from` is a Python keyword, `errors` a serializer's attribute.
    def get_fields(self) -> Fields:
        return {
            "days": serializers.ChoiceField(choices=UPTIME_WINDOWS_DAYS),
            "from": serializers.DateTimeField(
                help_text="Where the window starts: the top of the hour that was "
                "`days` days before `to`."
            ),
            "to": serializers.DateTimeField(help_text="When the answer was built."),
            "checks": serializers.IntegerField(
                help_text="Every judged check, maintenance included; `invalid` ones "
                "are not."
            ),
            "outcomes": OutcomeCountsSerializer(),
            "uptime_percent": serializers.FloatField(
                allow_null=True, help_text=UPTIME_HELP
            ),
            "maintenance_percent": serializers.FloatField(
                allow_null=True, help_text=MAINTENANCE_HELP
            ),
            "coverage_percent": serializers.FloatField(
                allow_null=True, help_text=COVERAGE_HELP
            ),
            "unobserved_minutes": serializers.FloatField(help_text=UNOBSERVED_HELP),
            "checks_due": serializers.IntegerField(help_text=CHECKS_DUE_HELP),
            "completion_percent": serializers.FloatField(
                allow_null=True, help_text=COMPLETION_HELP
            ),
            "slow_percent": serializers.FloatField(
                allow_null=True,
                help_text="Of the time up, the share `degraded`: slower than the "
                "monitor's threshold. Maintenance left out. Two decimals. null when no "
                "time was up; 0 also when no threshold is set.",
            ),
            "status_classes": StatusClassCountsSerializer(),
            "status_codes": StatusCodeCountSerializer(
                many=True, help_text="The codes received, by code: only those seen."
            ),
            "no_response": serializers.IntegerField(
                help_text="Checks that got no status code: no answer in time, DNS, "
                "refused, blocked, TLS or another error."
            ),
            "errors": ErrorCountsSerializer(),
            "p95_latency_ms": BreakdownLatencySerializer(),
            "per_day": BreakdownDaySerializer(
                many=True,
                allow_null=True,
                help_text="Every UTC day of the window, oldest first, days with no "
                "check included. null unless `per=day` is asked for.",
            ),
        }


class StatusIncidentSerializer(serializers.Serializer[Any]):
    """One of the monitor's latest incidents."""

    id = serializers.IntegerField()
    kind = serializers.ChoiceField(choices=Incident.Kind.choices)
    cause = serializers.CharField()
    opened_at = serializers.DateTimeField()
    resolved_at = serializers.DateTimeField(allow_null=True, help_text=ENDED_HELP)
    closed_reason = serializers.ChoiceField(
        choices=Incident.ClosedReason.choices,
        allow_null=True,
        help_text=CLOSED_REASON_HELP,
    )


class StatusMonitorSerializer(serializers.Serializer[Any]):
    """A public monitor, as the status page shows it."""

    id = serializers.IntegerField()
    name = serializers.CharField()
    state = serializers.ChoiceField(choices=State.choices, help_text=PUBLIC_STATE_HELP)
    stale = serializers.BooleanField(help_text=STALE_HELP)
    not_checked_since = serializers.DateTimeField(
        allow_null=True,
        help_text="When the last result was, while the monitor is `unknown` or "
        "`stale`; null otherwise, and when it was never checked.",
    )
    uptime_percent = serializers.FloatField(
        allow_null=True, help_text=f"Over `window_days`. {UPTIME_HELP}"
    )
    maintenance_percent = serializers.FloatField(
        allow_null=True, help_text=f"Over `window_days`. {MAINTENANCE_HELP}"
    )
    p95_latency_ms = serializers.IntegerField(allow_null=True)
    coverage_percent = serializers.FloatField(
        allow_null=True, help_text=f"Over `window_days`. {COVERAGE_HELP}"
    )
    unobserved_minutes = serializers.FloatField(
        help_text=f"Over `window_days`. {UNOBSERVED_HELP}"
    )
    incidents = StatusIncidentSerializer(
        many=True,
        help_text="The latest three opened since it was last made public, newest "
        "first. One opened before still sets `state` while it is open.",
    )


# status_page.build_status_page().
class StatusPageSerializer(serializers.Serializer[Any]):
    """The organization's public status page."""

    generated_at = serializers.DateTimeField()
    window_days = serializers.IntegerField()
    monitors = StatusMonitorSerializer(
        many=True, help_text="The organization's public monitors, by name."
    )


class DeletedMonitorSerializer(MonitorSerializer):
    """A deleted monitor that can still be restored."""

    next_check_at = serializers.SerializerMethodField(
        help_text="null: a deleted monitor is not checked."
    )
    routed = serializers.SerializerMethodField(
        help_text="false: a deleted monitor alerts nobody."
    )

    class Meta(MonitorSerializer.Meta):
        fields = [*MonitorSerializer.Meta.fields, "deleted_at", "purge_after"]
        read_only_fields = [
            *MonitorSerializer.Meta.read_only_fields,
            "deleted_at",
            "purge_after",
        ]
        extra_kwargs = {
            **MonitorSerializer.Meta.extra_kwargs,
            "deleted_at": {"help_text": "When it was deleted."},
            "purge_after": {
                "help_text": "Until when it can be restored: the deletion plus "
                "`PULSE_GRACE_DAYS` days, as they were then."
            },
        }

    @extend_schema_field(serializers.DateTimeField(allow_null=True))
    def get_next_check_at(self, monitor: Monitor) -> None:
        return None

    def get_routed(self, monitor: Monitor) -> bool:
        return False


# DRF's LimitOffsetPagination.
class MonitorPageSerializer(serializers.Serializer[Any]):
    """A page asked for with `limit` and `offset`."""

    count = serializers.IntegerField(help_text="How many there are in all.")
    next = serializers.URLField(allow_null=True)
    previous = serializers.URLField(allow_null=True)
    results = MonitorSerializer(many=True)


class DeletedMonitorPageSerializer(serializers.Serializer[Any]):
    """A page of deleted monitors, asked for with `limit` and `offset`."""

    count = serializers.IntegerField(help_text="How many there are in all.")
    next = serializers.URLField(allow_null=True)
    previous = serializers.URLField(allow_null=True)
    results = DeletedMonitorSerializer(many=True)


# core.pagination.AfterIdPagination.
class MonitorAfterPageSerializer(serializers.Serializer[Any]):
    """A page asked for with `after`."""

    next = serializers.URLField(
        allow_null=True, help_text="null on the last page. Follow it until then."
    )
    results = MonitorSerializer(many=True)


# --- a monitor's alerts (docs/adr/0063) ------------------------------------------------


class AlertDestinationSerializer(serializers.ModelSerializer[Destination]):
    """Which destination, never where it points: every member reads alerts."""

    layer = serializers.CharField(
        source="scope",
        read_only=True,
        help_text="`organization`: it receives the organization's alerts.",
    )

    class Meta:
        model = Destination
        fields = ["name", "layer"]
        read_only_fields: list[Any] = fields


class AlertDeliverySerializer(serializers.ModelSerializer[Delivery]):
    """What became of the alert at one destination. The owner and admins read the
    whole delivery at /t/<slug>/deliveries/<id>/."""

    destination = AlertDestinationSerializer(read_only=True)
    reason = serializers.CharField(
        read_only=True,
        help_text="Why it was not sent, a code; blank unless `failed`, `expired` or "
        "`skipped`. Values may be added.",
    )
    confirmed_by = serializers.SerializerMethodField(
        help_text="Who accepted it, once `sent`: `receiver` (the webhook or Slack) "
        "or `relay` (the mail relay; whether the mailbox got it is never known). "
        "null otherwise."
    )
    next_attempt_at = serializers.SerializerMethodField(
        help_text="While `pending`: when it is tried next. null otherwise."
    )
    last_error = serializers.SerializerMethodField(
        help_text="The last attempt's error as a code or a status: a mail refused "
        "for good gives its reply code only. The words, when there are any, are in "
        "the delivery log, for the owner and admins."
    )

    class Meta:
        model = Delivery
        fields = [
            "id",
            "destination",
            "status",
            "reason",
            "attempts",
            "last_status_code",
            "last_error",
            "sent_at",
            "confirmed_by",
            "next_attempt_at",
        ]
        read_only_fields: list[Any] = fields
        extra_kwargs = {
            "status": {
                "help_text": "`pending`, `sending`, `sent`, `failed`, `expired` (not "
                "sent in time) or `skipped` (cancelled)."
            },
        }

    def get_last_error(self, delivery: Delivery) -> str:
        # A relay's reply can name the mailbox (docs/adr/0063): its code only.
        if delivery.reason == Reason.EMAIL_REJECTED:
            return str(delivery.last_status_code)
        return delivery.last_error

    @extend_schema_field(
        serializers.ChoiceField(
            choices=[by.value for by in ConfirmedBy], allow_null=True
        )
    )
    def get_confirmed_by(self, delivery: Delivery) -> str | None:
        return delivery_log.confirmed_by(delivery)

    def get_next_attempt_at(self, delivery: Delivery) -> datetime | None:
        return delivery_log.next_attempt_at(delivery)


class AlertSerializer(serializers.ModelSerializer[Alert]):
    """One incident event, and what became of it at each destination."""

    incident_id = serializers.IntegerField(
        read_only=True, help_text="The incident it is an event of."
    )
    routed = serializers.SerializerMethodField(
        help_text="Whether a destination of the organization or of the monitor was "
        "told, a fallback one included; false when none was (not a failure); null for "
        "an alert from before deliveries, sent to the server's webhook."
    )
    routing_reason = serializers.CharField(
        read_only=True,
        allow_null=True,
        help_text="Why an opening was told to no destination but fallback ones, or to "
        "none: `no_matching_route`, `destination_not_usable` (routes matched, and each "
        "one's destination was switched off or deleted) or `no_own_route` (the monitor "
        "overrides the organization's routes and had no enabled one itself). null "
        "otherwise, for an ending and for an alert of an earlier release. As it was at "
        "the opening. Values may be added.",
    )
    fallback_used = serializers.SerializerMethodField(
        help_text="Whether a fallback destination was told, or is being: true when "
        "`fallback` is `pending`, `sent` or `not_sent`."
    )
    fallback = serializers.SerializerMethodField(
        help_text="What became of its fallback, as its deliveries are now. `pending`: "
        "one waits or is being sent. `sent`: a fallback destination accepted it. "
        "`not_sent`: all ended without, their deliveries say why. Or why nobody was "
        "told: `no_matching_route` (no fallback route matched, or none that did still "
        "stands), `destination_not_usable` or `too_old` (past the age limit of any "
        "delivery). null when nothing was decided: a destination got it, or may "
        "still, its incident ended first, or no route matched it. An ending has "
        "`pending`, `sent`, `not_sent` or null. Values may be added."
    )
    deliveries = serializers.SerializerMethodField(
        help_text="One per destination told, oldest first."
    )

    class Meta:
        model = Alert
        fields = [
            "id",
            "incident_id",
            "kind",
            "created_at",
            "routed",
            "routing_reason",
            "fallback_used",
            "fallback",
            "deliveries",
        ]
        read_only_fields: list[Any] = fields
        extra_kwargs = {
            "kind": {
                "help_text": "`opened`, `resolved`, or `closed` (its monitor was "
                "deleted while the incident was open)."
            },
        }

    def get_routed(self, alert: Alert) -> bool | None:
        if alert.notification is None:
            return None
        return any(
            delivery.destination.scope != Scope.PERSONAL
            for delivery in alert.notification.deliveries.all()
        )

    def get_fallback_used(self, alert: Alert) -> bool:
        return self.get_fallback(alert) in tuple(fallback.CameTo)

    def get_fallback(self, alert: Alert) -> str | None:
        if alert.notification is None:
            return None
        return fallback.came_to(alert.notification)

    @extend_schema_field(AlertDeliverySerializer(many=True))
    def get_deliveries(self, alert: Alert) -> list[dict[str, Any]]:
        if alert.notification is None:
            return []
        return cast(
            list[dict[str, Any]],
            AlertDeliverySerializer(
                alert.notification.deliveries.all(), many=True
            ).data,
        )


# core.pagination.BeforeIdPagination.
class AlertPageSerializer(serializers.Serializer[Any]):
    next = serializers.URLField(
        allow_null=True, help_text="null on the last page. Follow it until then."
    )
    results = AlertSerializer(many=True)
