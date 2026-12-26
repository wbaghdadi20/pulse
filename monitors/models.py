from datetime import UTC, datetime
from decimal import Decimal

from django.conf import settings
from django.contrib.postgres.constraints import ExclusionConstraint
from django.contrib.postgres.fields import (
    ArrayField,
    BigIntegerRangeField,
    DateTimeRangeField,
    RangeOperators,
)
from django.core.validators import MaxValueValidator, MinValueValidator
from django.db import models
from django.db.models import F, Func, Manager, Q, Value
from django.db.models.lookups import Exact
from django.utils import timezone

from core.db import ClockTimestamp

from .incidents import Pattern
from .validators import validate_http_url

MAX_TIMEOUT_S = 30
MAX_INTERVAL_S = 86_400  # a day
HOUR_MS = 3_600_000
DAY_MS = 24 * HOUR_MS
# A slow-response threshold is below the longest timeout: a slower answer is a timeout.
MAX_DEGRADED_LATENCY_MS = MAX_TIMEOUT_S * 1000 - 1
# A target of 100 would leave no error budget (docs/adr/0060).
MIN_AVAILABILITY_TARGET = Decimal("90")
MAX_AVAILABILITY_TARGET = Decimal("99.999")
# The foreign key of Monitor.team, by the name Django gave it. A new organization's
# schema keeps it: the clone adds foreign keys under the template's names.
TEAM_FOREIGN_KEY = "monitors_team_id_ae0fe8c0_fk_teams_id"
# The same, of AlertRoute: what a race with a deletion violates.
ROUTE_DESTINATION_FOREIGN_KEY = (
    "alert_routes_destination_id_16eb552c_fk_destinations_id"
)
ROUTE_MONITOR_FOREIGN_KEY = "alert_routes_monitor_id_7151a43d_fk_monitors_id"
ROUTE_TEAM_FOREIGN_KEY = "alert_routes_team_id_1c0c3a33_fk_teams_id"
ROUTE_TAG_FOREIGN_KEY = "route_tags_tag_id_52a84442_fk_tags_id"
TAG_NAME_MAX_LENGTH = 50
EXPECTABLE_CODES = range(200, 600)
MAX_EXPECTED_CODES = 20
# The next check of a deleted monitor: never due, so no release claims it, the
# previous one included (docs/adr/0048).
NEVER_DUE = datetime(9999, 12, 31, tzinfo=UTC)


class StatusClass(models.TextChoices):
    """No 1xx: a final answer is never informational (RFC 9110, section 15)."""

    SUCCESS = "2xx"
    REDIRECTION = "3xx"
    CLIENT_ERROR = "4xx"
    SERVER_ERROR = "5xx"


def any_2xx() -> list[str]:
    return [StatusClass.SUCCESS.value]


class Severity(models.IntegerChoices):
    """How much an incident of a monitor matters. Stored as a number, so that a route
    can ask for "at least"; shown by its label."""

    INFO = 10, "info"
    WARNING = 20, "warning"
    CRITICAL = 30, "critical"


class NotRouted(models.TextChoices):
    """Why an opening is told to no primary destination: one of the organization's or the
    monitor's, by a route that is not a fallback (docs/adr/0070)."""

    NO_MATCHING_ROUTE = "no_matching_route"
    # A route matches; its destination is switched off, deleted or purged.
    DESTINATION_NOT_USABLE = "destination_not_usable"
    # The monitor overrides the organization's routes and has no enabled one itself.
    NO_OWN_ROUTE = "no_own_route"


class AlertMode(models.TextChoices):
    """Whether the organization's routes apply beside the monitor's own (docs/adr/0070)."""

    ADDITIVE = "additive"
    OVERRIDE = "override"


def _one_dimension(field: str) -> Q:
    """`contained_by` ignores dimensions and `len` counts the first one only: without
    this, a writer that skips the API could store {{200, 201}}, which judge() and the
    API cannot read."""
    ndims = Func(F(field), function="array_ndims", output_field=models.IntegerField())
    return Q(Exact(ndims, 1))


class LiveMonitors(models.Manager["Monitor"]):
    def get_queryset(self) -> models.QuerySet[Monitor]:
        return super().get_queryset().filter(deleted_at__isnull=True)


class Monitor(models.Model):
    class Method(models.TextChoices):
        GET = "GET"
        HEAD = "HEAD"

    # No team: the organization's own monitor.
    team = models.ForeignKey(
        "teams.Team",
        null=True,
        blank=True,
        on_delete=models.PROTECT,
        related_name="monitors",
        db_index=False,
    )
    # The person to ask about it: a public.memberships id, or nobody. No database
    # constraint across schemas: orgs.members.require_active_member stands in for
    # one (docs/adr/0026).
    contact = models.ForeignKey(
        "orgs.Membership",
        null=True,
        blank=True,
        on_delete=models.DO_NOTHING,
        db_constraint=False,
        related_name="monitors",
    )
    name = models.CharField(max_length=100)
    url = models.CharField(max_length=2048, validators=[validate_http_url])
    # Shown on the public status page. Off unless someone turns it on.
    is_public = models.BooleanField(default=False)
    # When it was last made public, null while private: the page lists only the
    # incidents opened since, so none opened while it was private (docs/adr/0035).
    public_since = models.DateTimeField(null=True, blank=True)
    method = models.CharField(max_length=4, choices=Method.choices, default=Method.GET)
    expected_status_classes = ArrayField(
        models.CharField(max_length=3, choices=StatusClass.choices),
        default=any_2xx,
        db_default=any_2xx(),
    )
    expected_status_codes = ArrayField(
        models.SmallIntegerField(), default=list, db_default=[]
    )
    timeout_s = models.PositiveSmallIntegerField(
        validators=[MinValueValidator(1), MaxValueValidator(MAX_TIMEOUT_S)]
    )
    interval_s = models.PositiveIntegerField(
        validators=[MinValueValidator(10), MaxValueValidator(MAX_INTERVAL_S)]
    )
    # A correct answer slower than this is degraded. null: the team's default.
    degraded_latency_ms = models.PositiveIntegerField(
        null=True,
        blank=True,
        validators=[MinValueValidator(1), MaxValueValidator(MAX_DEGRADED_LATENCY_MS)],
    )
    # A percent the reliability report judges it by. null: none; never its team's.
    availability_target = models.DecimalField(
        max_digits=6,
        decimal_places=3,
        null=True,
        blank=True,
        validators=[
            MinValueValidator(MIN_AVAILABILITY_TARGET),
            MaxValueValidator(MAX_AVAILABILITY_TARGET),
        ],
    )
    severity = models.SmallIntegerField(
        choices=Severity.choices, db_default=Severity.CRITICAL
    )
    alert_mode = models.CharField(
        max_length=16, choices=AlertMode.choices, db_default=AlertMode.ADDITIVE
    )
    # Optional: {"<json key>": "<expected value>", ...}. When set, the check asks for
    # JSON, ignores the status code and judges the body by these keys only, so a
    # deep health check can be "up" while components we don't care about fail.
    assertions = models.JSONField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    last_checked_at = models.DateTimeField(null=True, blank=True)
    # The scheduler's cursor: due when this has passed. Moved one interval ahead
    # when the monitor is claimed, not when its check finishes.
    next_check_at = models.DateTimeField(default=timezone.now, db_index=True)
    # While set and in the future: checks run and are saved, marked as run during
    # maintenance, and no incident opens (a planned deploy is not an outage).
    maintenance_until = models.DateTimeField(null=True, blank=True)
    # When the current window, or the last one, began: set by the write that opens
    # it, kept by those that move its end.
    maintenance_started_at = models.DateTimeField(null=True, blank=True)
    deleted_at = models.DateTimeField(null=True, blank=True)
    purge_after = models.DateTimeField(null=True, blank=True)
    restored_at = models.DateTimeField(null=True, blank=True)

    # The first manager is the default one, and the reverse managers (team.monitors)
    # leave deleted monitors out too. Not the base manager: an incident still
    # reaches its deleted monitor (docs/adr/0048).
    objects = LiveMonitors()
    all_objects: Manager[Monitor] = Manager()

    class Meta:
        db_table = "monitors"
        constraints = [
            # Named, so the service can tell this violation apart from others.
            # Unique in the schema, so in the organization, whatever its team;
            # among live monitors only: a deleted one's name is free.
            models.UniqueConstraint(
                fields=["name"],
                condition=Q(deleted_at__isnull=True),
                name="uq_monitor_name",
            ),
            models.CheckConstraint(
                condition=Q(deleted_at__isnull=True, purge_after__isnull=True)
                | Q(deleted_at__isnull=False, purge_after__isnull=False),
                name="ck_monitor_deleted",
            ),
            # Here and not in the serializer: of two PATCHes at once, each can send
            # one field.
            models.CheckConstraint(
                condition=Q(timeout_s__lt=F("interval_s")),
                name="ck_monitor_timeout_below_interval",
            ),
            # Also a validator; here too for writers that skip the serializer, and
            # as proof that no stored row is above it (docs/adr/0003).
            models.CheckConstraint(
                condition=Q(interval_s__lte=MAX_INTERVAL_S),
                name="ck_monitor_interval_at_most_day",
            ),
            # Slower than timeout_s is a timeout, so a threshold at or above it
            # could never be crossed. Here and not in the serializer, as
            # ck_monitor_timeout_below_interval: two PATCHes may each send one.
            models.CheckConstraint(
                condition=Q(degraded_latency_ms__isnull=True)
                | Q(
                    degraded_latency_ms__gte=1,
                    degraded_latency_ms__lt=F("timeout_s") * 1000,
                ),
                name="ck_monitor_degraded_below_timeout",
            ),
            # Also the serializer's rules, for writers that skip it (docs/adr/0003).
            models.CheckConstraint(
                condition=Q(expected_status_classes__contained_by=StatusClass.values)
                & _one_dimension("expected_status_classes"),
                name="ck_monitor_status_classes_valid",
            ),
            # Contained in the list of every allowed code: Django has no lookup for
            # "every element between".
            models.CheckConstraint(
                condition=Q(expected_status_codes__contained_by=list(EXPECTABLE_CODES))
                & Q(expected_status_codes__len__lte=MAX_EXPECTED_CODES)
                & _one_dimension("expected_status_codes"),
                name="ck_monitor_status_codes_valid",
            ),
            models.CheckConstraint(
                condition=Q(expected_status_classes__len__gt=0)
                | Q(expected_status_codes__len__gt=0),
                name="ck_monitor_expects_a_status",
            ),
            models.CheckConstraint(
                condition=Q(availability_target__isnull=True)
                | Q(
                    availability_target__range=(
                        MIN_AVAILABILITY_TARGET,
                        MAX_AVAILABILITY_TARGET,
                    )
                ),
                name="ck_monitor_availability_target_range",
            ),
            # A writer that skips the services cannot make a public monitor whose
            # page lists no incident, or a private one with a date.
            models.CheckConstraint(
                condition=Q(is_public=True, public_since__isnull=False)
                | Q(is_public=False, public_since__isnull=True),
                name="ck_monitor_public_since",
            ),
            models.CheckConstraint(
                condition=Q(severity__in=Severity.values), name="ck_monitor_severity"
            ),
            models.CheckConstraint(
                condition=Q(alert_mode__in=AlertMode.values),
                name="ck_monitor_alert_mode",
            ),
        ]
        indexes = [
            # Postgres indexes nulls too: ?team=none uses it.
            models.Index(fields=["team"], name="monitors_team_id_idx"),
        ]

    def __str__(self) -> str:
        return self.name

    @property
    def time_to_detect_s(self) -> int:
        """Failed checks in a row that open an incident, as seconds of this monitor."""
        return int(settings.PULSE_FAIL_THRESHOLD) * self.interval_s

    @property
    def time_to_resolve_s(self) -> int:
        """Passing checks in a row that resolve it, as seconds of this monitor."""
        return int(settings.PULSE_OK_THRESHOLD) * self.interval_s

    def in_maintenance(self, now: datetime | None = None) -> bool:
        if self.maintenance_until is None:
            return False
        return self.maintenance_until > (now or timezone.now())


class CheckOutcome(models.TextChoices):
    UP = "up"
    DEGRADED = "degraded"  # answered as expected, slower than its threshold
    DOWN = "down"
    # Judged nothing: the connection failed while Pulse's own path to that network
    # failed too (docs/adr/0057). Left out of incidents, uptime and coverage.
    INVALID = "invalid"


class Check(models.Model):
    class ErrorType(models.TextChoices):
        TIMEOUT = "timeout"
        CONNECTION_REFUSED = "connection_refused"
        DNS = "dns"
        WRONG_STATUS = "wrong_status"
        ASSERTION_FAILED = "assertion_failed"  # a JSON key missing or wrong
        BLOCKED = "blocked"  # the host resolved to an address checks may not call
        TLS = "tls"  # the handshake or the certificate failed
        ERROR = "error"

    # No single-column index: the (monitor, checked_at) index below starts with
    # monitor_id, so it already covers lookups by monitor alone.
    monitor = models.ForeignKey(
        Monitor, on_delete=models.CASCADE, related_name="checks", db_index=False
    )
    checked_at = models.DateTimeField(default=timezone.now)
    outcome = models.CharField(max_length=16, choices=CheckOutcome.choices)
    status_code = models.PositiveSmallIntegerField(null=True, blank=True)
    latency_ms = models.PositiveIntegerField()
    # NULL means "no error"; the API returns null, matching the D2 response.
    error_type = models.CharField(  # noqa: DJ001
        max_length=32, choices=ErrorType.choices, null=True, blank=True
    )
    # Left out of uptime. Not set during an outage that began before the window.
    during_maintenance = models.BooleanField(default=False, db_default=False)

    class Meta:
        db_table = "checks"
        constraints = [
            models.CheckConstraint(
                condition=Q(outcome__in=CheckOutcome.values), name="ck_check_outcome"
            ),
            # What h11, under httpx, lets through: any other status line is refused.
            models.CheckConstraint(
                condition=Q(status_code__isnull=True)
                | Q(status_code__gte=100, status_code__lte=999),
                name="ck_check_status_code",
            ),
        ]
        indexes = [
            # Matches the uptime query: WHERE monitor_id = ? AND checked_at > ?
            # monitor_id first (equality), checked_at second (range). The columns the
            # query aggregates ride along, so Postgres answers it from the index
            # without visiting the table.
            models.Index(
                fields=["monitor", "checked_at"],
                include=["outcome", "latency_ms", "during_maintenance"],
                name="checks_monitor_checked_outcome",
            ),
        ]

    def __str__(self) -> str:
        return f"{self.monitor_id} @ {self.checked_at:%Y-%m-%d %H:%M:%S} {self.outcome}"


class CheckHour(models.Model):
    """One monitor's checks of one clock hour, summed up by the roll-up job. Uptime
    over more days than raw checks are kept for is read from these."""

    # No single-column index: uq_check_hour_monitor_hour below starts with monitor_id.
    monitor = models.ForeignKey(
        Monitor, on_delete=models.CASCADE, related_name="check_hours", db_index=False
    )
    hour = models.DateTimeField()  # the start of the hour, UTC
    checks = models.PositiveIntegerField()
    failures = models.PositiveIntegerField()  # down
    degraded = models.PositiveIntegerField(default=0, db_default=0)
    # Run during maintenance; the down and the degraded ones among them.
    maintenance_checks = models.PositiveIntegerField(default=0, db_default=0)
    maintenance_failures = models.PositiveIntegerField(default=0, db_default=0)
    maintenance_degraded = models.PositiveIntegerField(default=0, db_default=0)
    # {"<bucket>": <how many checks>}: the hour's latencies, counted in the buckets
    # of monitors/latency.py. Not the hour's p95: that could not be combined with
    # another hour's, and counts can.
    latency_buckets = models.JSONField()
    # The same, of the up and degraded checks only.
    passing_latency_buckets = models.JSONField(default=dict, db_default={})
    # {"<status code>": <how many checks>}, whatever their outcome.
    status_counts = models.JSONField(default=dict, db_default={})
    # {"<error_type>": <how many checks>}
    error_counts = models.JSONField(default=dict, db_default={})
    # Invalid checks: in none of the columns above, which count judged checks only.
    invalid_checks = models.PositiveIntegerField(default=0, db_default=0)
    # The parts of the hour its checks stand for, in milliseconds (docs/adr/0065): a
    # check stands for time in the hours after it too, whose rows can have checks = 0.
    # All four null: summed up by v0.2.0, neither measured nor estimated yet.
    judged_ms = models.IntegerField(null=True)
    down_ms = models.IntegerField(null=True)  # among judged_ms
    degraded_ms = models.IntegerField(null=True)  # among judged_ms
    maintenance_ms = models.IntegerField(null=True)
    # Shared out by the counts, not measured: no verdict may rest on it.
    time_estimated = models.BooleanField(default=False, db_default=False)

    class Meta:
        db_table = "check_hours"
        constraints = [
            # Rolling the same hour up twice replaces the row instead of adding one.
            models.UniqueConstraint(
                fields=["monitor", "hour"], name="uq_check_hour_monitor_hour"
            ),
            models.CheckConstraint(
                condition=Q(
                    judged_ms__isnull=True,
                    down_ms__isnull=True,
                    degraded_ms__isnull=True,
                    maintenance_ms__isnull=True,
                )
                | Q(
                    judged_ms__isnull=False,
                    down_ms__isnull=False,
                    degraded_ms__isnull=False,
                    maintenance_ms__isnull=False,
                    down_ms__gte=0,
                    degraded_ms__gte=0,
                    maintenance_ms__gte=0,
                    judged_ms__gte=F("down_ms") + F("degraded_ms"),
                    judged_ms__lte=HOUR_MS - F("maintenance_ms"),
                ),
                name="ck_check_hour_time",
            ),
        ]
        indexes = [
            # "How far has the roll-up got" is the newest hour of any monitor.
            models.Index(fields=["hour"], name="check_hours_hour_idx"),
            # Those v0.2.0 summed up, until they are estimated: every read asks for one.
            models.Index(
                fields=["hour"],
                condition=Q(judged_ms__isnull=True),
                name="ix_check_hour_waiting",
            ),
        ]

    def __str__(self) -> str:
        return f"{self.monitor_id} @ {self.hour:%Y-%m-%d %H}h: {self.checks} checks"


class CheckDay(models.Model):
    """One monitor's UTC day in one team, summed up from its hours by the daily
    roll-up (monitors/daily.py) and never changed after: the reliability report
    reads periods older than the hourly rows from these (docs/adr/0055).

    The counts are those of CheckHour. The times are uptime.Time's, in milliseconds,
    with the checks due: a stored day depends on nothing read later. `time_estimated`:
    some of its hours have an estimated time (CheckHour). `coverage_line`: the percent
    of its eligible time PULSE_LOW_COVERAGE_PERCENT required when it was stored."""

    # No foreign keys: the purge (docs/adr/0048) keeps a monitor's days, and a
    # deleted team's history still counts in the organization's figures.
    monitor_id = models.BigIntegerField()
    team_id = models.BigIntegerField(null=True)  # null: the organization's own
    day = models.DateField()
    checks = models.PositiveIntegerField()
    failures = models.PositiveIntegerField()
    degraded = models.PositiveIntegerField()
    maintenance_checks = models.PositiveIntegerField()
    maintenance_failures = models.PositiveIntegerField()
    maintenance_degraded = models.PositiveIntegerField()
    # Checks with no outcome to judge: counted apart, and they cover no hour.
    invalid_checks = models.PositiveIntegerField(default=0, db_default=0)
    eligible_ms = models.IntegerField()
    maintenance_ms = models.IntegerField()
    judged_ms = models.IntegerField()
    degraded_ms = models.IntegerField()
    down_ms = models.IntegerField()
    checks_due = models.IntegerField()
    time_estimated = models.BooleanField(default=False, db_default=False)
    coverage_line = models.PositiveSmallIntegerField(default=90, db_default=90)
    latency_buckets = models.JSONField(default=dict, db_default={})
    passing_latency_buckets = models.JSONField(default=dict, db_default={})
    status_counts = models.JSONField(default=dict, db_default={})
    error_counts = models.JSONField(default=dict, db_default={})

    class Meta:
        db_table = "check_days"
        constraints = [
            # Rolling a day up twice adds nothing: the roll-up's ON CONFLICT names it.
            models.UniqueConstraint(
                fields=["monitor_id", "day", "team_id"],
                nulls_distinct=False,
                name="uq_check_day",
            ),
            models.CheckConstraint(
                condition=Q(
                    maintenance_ms__gte=0,
                    degraded_ms__gte=0,
                    down_ms__gte=0,
                    checks_due__gte=0,
                    judged_ms__gte=F("down_ms") + F("degraded_ms"),
                    eligible_ms__gte=F("judged_ms"),
                    eligible_ms__lte=DAY_MS - F("maintenance_ms"),
                ),
                name="ck_check_day_time",
            ),
            models.CheckConstraint(
                condition=Q(coverage_line__gte=50, coverage_line__lte=100),
                name="ck_check_day_coverage_line",
            ),
        ]
        indexes = [
            # The report's period, and how far the daily roll-up has got.
            models.Index(fields=["day"], name="check_days_day_idx"),
        ]

    def __str__(self) -> str:
        return (
            f"{self.monitor_id} on {self.day} in {self.team_id}: {self.checks} checks"
        )


class MonitorTeamPeriod(models.Model):
    """Which team a monitor was in, from `since` until `until` (open while it still
    is). Written only by the trigger of migration 0030, on every write of
    monitors.team_id, whatever the code that writes it (docs/adr/0055)."""

    # No foreign keys: a period outlives its monitor's purge and its team's deletion.
    monitor_id = models.BigIntegerField()
    team_id = models.BigIntegerField(null=True)  # null: the organization's own
    since = models.DateTimeField()
    until = models.DateTimeField(null=True)

    class Meta:
        db_table = "monitor_team_periods"
        constraints = [
            models.UniqueConstraint(
                fields=["monitor_id"],
                condition=Q(until__isnull=True),
                name="uq_monitor_team_open",
            ),
            models.CheckConstraint(
                condition=Q(until__isnull=True) | Q(until__gte=F("since")),
                name="ck_monitor_team_period",
            ),
        ]
        indexes = [
            models.Index(
                fields=["monitor_id", "since"], name="team_periods_monitor_since_idx"
            ),
        ]

    def __str__(self) -> str:
        return f"{self.monitor_id} in {self.team_id} from {self.since:%Y-%m-%d %H:%M}"


class MonitorIntervalPeriod(models.Model):
    """When a monitor was monitored, and at which interval, from `since` until
    `until` (open while it still is). Time in no period was not monitored, or is in
    FoldedHour. Written by the trigger of migrations 0037 and 0043, on every write of
    monitors.interval_s and deleted_at, and by intervals.resume (docs/adr/0065)."""

    # No foreign key: a period outlives its monitor's purge.
    monitor_id = models.BigIntegerField()
    interval_s = models.PositiveIntegerField()
    since = models.DateTimeField()
    until = models.DateTimeField(null=True)
    # One grace after monitoring last began, at a creation or a restore: the same on
    # every period since.
    counts_from = models.DateTimeField()

    class Meta:
        db_table = "monitor_interval_periods"
        constraints = [
            # A monitor's periods never overlap, so at most one is open. The id is a
            # range of one: GiST compares plain integers only with btree_gist.
            ExclusionConstraint(
                expressions=[
                    (
                        Func(
                            F("monitor_id"),
                            F("monitor_id"),
                            Value("[]"),
                            function="int8range",
                            output_field=BigIntegerRangeField(),
                        ),
                        RangeOperators.OVERLAPS,
                    ),
                    (
                        Func(
                            F("since"),
                            F("until"),
                            function="tstzrange",
                            output_field=DateTimeRangeField(),
                        ),
                        RangeOperators.OVERLAPS,
                    ),
                ],
                name="ex_monitor_interval_overlap",
            ),
            models.CheckConstraint(
                condition=Q(until__isnull=True) | Q(until__gte=F("since")),
                name="ck_monitor_interval_period",
            ),
        ]
        indexes = [
            models.Index(
                fields=["monitor_id", "since"], name="interval_periods_since_idx"
            ),
        ]

    def __str__(self) -> str:
        return (
            f"{self.monitor_id} every {self.interval_s} s"
            f" from {self.since:%Y-%m-%d %H:%M}"
        )


class FoldedHour(models.Model):
    """The interval periods that began and ended inside one finished hour, added up
    (monitors/folding.py)."""

    # No foreign key, as MonitorIntervalPeriod.
    monitor_id = models.BigIntegerField()
    hour = models.DateTimeField()  # the start of the hour, UTC
    monitored_ms = models.PositiveIntegerField()
    checks_due = models.PositiveIntegerField()
    shortest_interval_s = models.PositiveIntegerField()

    class Meta:
        db_table = "folded_hours"
        constraints = [
            models.UniqueConstraint(
                fields=["monitor_id", "hour"], name="uq_folded_hour"
            ),
            models.CheckConstraint(
                condition=Q(monitored_ms__lte=HOUR_MS), name="ck_folded_hour_time"
            ),
        ]

    def __str__(self) -> str:
        return f"{self.monitor_id} in {self.hour:%Y-%m-%d %H:%M}"


class MonitorTargetVersion(models.Model):
    """A monitor's availability target from the UTC day `effective_from` until the day
    of its next version; null: none from that day. A monitor without a version never
    had one. Written by monitors/target_history.py with every change of
    monitors.availability_target (docs/adr/0065)."""

    # No foreign key: a version outlives its monitor's purge.
    monitor_id = models.BigIntegerField()
    effective_from = models.DateField()
    availability_target = models.DecimalField(max_digits=6, decimal_places=3, null=True)
    set_at = models.DateTimeField(db_default=ClockTimestamp())

    class Meta:
        db_table = "monitor_target_versions"
        constraints = [
            models.UniqueConstraint(
                fields=["monitor_id", "effective_from"],
                name="uq_monitor_target_version",
            ),
            models.CheckConstraint(
                condition=Q(availability_target__isnull=True)
                | Q(
                    availability_target__range=(
                        MIN_AVAILABILITY_TARGET,
                        MAX_AVAILABILITY_TARGET,
                    )
                ),
                name="ck_monitor_target_version_range",
            ),
        ]

    def __str__(self) -> str:
        return (
            f"{self.monitor_id} at {self.availability_target} from"
            f" {self.effective_from}"
        )


class IncidentKind(models.TextChoices):
    AVAILABILITY = "availability"  # down checks in a row
    LATENCY = "latency"  # degraded checks in a row


class IncidentClosedReason(models.TextChoices):
    RECOVERED = "recovered"  # passing checks in a row
    MONITOR_DELETED = "monitor_deleted"  # monitoring stopped, the outage did not end


class Incident(models.Model):
    # At module level too: ck_incident_kind, in Meta, cannot see a nested class.
    Kind = IncidentKind
    ClosedReason = IncidentClosedReason

    monitor = models.ForeignKey(
        Monitor, on_delete=models.CASCADE, related_name="incidents"
    )
    kind = models.CharField(
        max_length=32, choices=Kind.choices, default=Kind.AVAILABILITY
    )
    opened_at = models.DateTimeField(default=timezone.now)
    resolved_at = models.DateTimeField(null=True, blank=True)  # NULL while open
    # How it ended. Read through `ending`: the previous release ends incidents
    # without one (docs/adr/0048).
    closed_reason = models.CharField(  # noqa: DJ001
        max_length=16, choices=ClosedReason.choices, null=True, blank=True
    )
    cause = models.CharField(max_length=255, blank=True)
    # The monitor's when it opened, whatever the monitor's becomes (docs/adr/0070).
    severity = models.SmallIntegerField(
        choices=Severity.choices, db_default=Severity.CRITICAL
    )
    # Written once, when it opens, and never changed (docs/adr/0004): what it opened on
    # and what will end it. Null: not known (opened by hand, or by the previous release).
    pattern = models.CharField(  # noqa: DJ001
        max_length=16,
        choices=[(pattern.value, pattern.value.capitalize()) for pattern in Pattern],
        null=True,
        blank=True,
    )
    recovery_passes = models.PositiveSmallIntegerField(null=True, blank=True)
    first_failed_at = models.DateTimeField(null=True, blank=True)
    error_type = models.CharField(  # noqa: DJ001
        max_length=32, choices=Check.ErrorType.choices, null=True, blank=True
    )
    status_code = models.PositiveSmallIntegerField(null=True, blank=True)
    fail_threshold = models.PositiveSmallIntegerField(null=True, blank=True)
    interval_s = models.PositiveIntegerField(null=True, blank=True)

    class Meta:
        db_table = "incidents"
        constraints = [
            # At most one open incident per (monitor, kind), enforced by Postgres:
            # a partial unique index over rows where resolved_at IS NULL. Two kinds
            # can be open on the same monitor at once; same kinds cannot.
            models.UniqueConstraint(
                fields=["monitor", "kind"],
                condition=Q(resolved_at__isnull=True),
                name="uq_one_open_incident_per_kind",
            ),
            models.CheckConstraint(
                condition=Q(kind__in=IncidentKind.values), name="ck_incident_kind"
            ),
            models.CheckConstraint(
                condition=Q(closed_reason__isnull=True)
                | Q(
                    resolved_at__isnull=False,
                    closed_reason__in=IncidentClosedReason.values,
                ),
                name="ck_incident_closed_reason",
            ),
            models.CheckConstraint(
                condition=Q(pattern__isnull=True)
                | Q(pattern__in=[pattern.value for pattern in Pattern]),
                name="ck_incident_pattern",
            ),
            models.CheckConstraint(
                condition=Q(recovery_passes__isnull=True) | Q(recovery_passes__gte=1),
                name="ck_incident_recovery_passes",
            ),
            models.CheckConstraint(
                condition=Q(severity__in=Severity.values), name="ck_incident_severity"
            ),
        ]

    def __str__(self) -> str:
        if self.ending is None:
            state = "open"
        elif self.ending == IncidentClosedReason.RECOVERED:
            state = "resolved"
        else:
            state = "closed"
        return f"Incident {self.pk} on {self.monitor_id} ({self.kind}, {state})"

    @property
    def ending(self) -> str | None:
        """How it ended, None while open."""
        if self.resolved_at is None:
            return None
        return self.closed_reason or IncidentClosedReason.RECOVERED


class PurgedMonitor(models.Model):
    """A monitor the purge removed, by its ids and times only: the reliability
    report still counts its days and incidents. Forgotten when its deletion falls
    before the daily figures' horizon (docs/adr/0059)."""

    id = models.BigIntegerField(primary_key=True)  # the monitor's
    team_id = models.BigIntegerField(null=True)  # its team at the purge
    deleted_at = models.DateTimeField()
    purge_after = models.DateTimeField()
    purged_at = models.DateTimeField()

    class Meta:
        db_table = "purged_monitors"

    def __str__(self) -> str:
        return f"Purged monitor {self.pk}"


class IncidentSummary(models.Model):
    """An incident of a purged monitor, without its cause: what the reliability
    report counts. Forgotten when it ended before the daily figures' horizon
    (docs/adr/0059)."""

    id = models.BigIntegerField(primary_key=True)  # the incident's
    monitor_id = models.BigIntegerField()
    kind = models.CharField(max_length=32, choices=IncidentKind.choices)
    opened_at = models.DateTimeField()
    resolved_at = models.DateTimeField()
    closed_reason = models.CharField(
        max_length=16, choices=IncidentClosedReason.choices
    )

    class Meta:
        db_table = "incident_summaries"
        constraints = [
            models.CheckConstraint(
                condition=Q(kind__in=IncidentKind.values),
                name="ck_incident_summary_kind",
            ),
            models.CheckConstraint(
                condition=Q(closed_reason__in=IncidentClosedReason.values),
                name="ck_incident_summary_ending",
            ),
        ]
        indexes = [
            models.Index(fields=["resolved_at"], name="summaries_resolved_at_idx"),
            models.Index(fields=["monitor_id"], name="summaries_monitor_id_idx"),
        ]

    def __str__(self) -> str:
        return f"Incident {self.pk} of purged monitor {self.monitor_id}"


class Alert(models.Model):
    """One incident event. The unique constraint makes "alert that it opened"
    idempotent at the database: a second attempt to create it is a no-op. Its
    notification delivers it to each destination (docs/adr/0054)."""

    class Kind(models.TextChoices):
        OPENED = "opened"
        RESOLVED = "resolved"
        CLOSED = "closed"  # its monitor was deleted while it was open

    incident = models.ForeignKey(
        Incident, on_delete=models.CASCADE, related_name="alerts"
    )
    kind = models.CharField(max_length=16, choices=Kind.choices)
    created_at = models.DateTimeField(default=timezone.now)
    # Null for an alert of an earlier release, until send_alert hands it over.
    notification = models.ForeignKey(
        "notifications.Notification",
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="alerts",
    )
    # What an opening decided, written once with its notification: routes, teams and
    # tags change, and it cannot be worked out again. Null: a primary was told, or it is
    # an ending or an earlier release's.
    routing_reason = models.CharField(  # noqa: DJ001
        max_length=32, choices=NotRouted.choices, null=True, blank=True
    )
    # Whom a failure of the primaries may tell: [{"route": id, "destination": id}],
    # each used only while its route still stands. Null for an ending or an earlier
    # release's, which tells nobody.
    backups = models.JSONField(null=True, blank=True)

    class Meta:
        db_table = "alerts"
        constraints = [
            models.UniqueConstraint(
                fields=["incident", "kind"], name="uq_alert_incident_kind"
            ),
            models.CheckConstraint(
                condition=Q(routing_reason__isnull=True)
                | Q(routing_reason__in=NotRouted.values),
                name="ck_alert_routing_reason",
            ),
        ]

    def __str__(self) -> str:
        return f"Alert {self.pk}: incident {self.incident_id} {self.kind}"


# --- who hears of an incident (docs/adr/0070) ----------------------------------------


class Tag(models.Model):
    name = models.CharField(max_length=TAG_NAME_MAX_LENGTH)
    created_at = models.DateTimeField(db_default=ClockTimestamp())

    class Meta:
        db_table = "tags"
        constraints = [
            models.UniqueConstraint(fields=["name"], name="uq_tag_name"),
            models.CheckConstraint(
                condition=Q(name__regex=r"^[a-z0-9][a-z0-9_-]*$"), name="ck_tag_name"
            ),
        ]

    def __str__(self) -> str:
        return self.name


class MonitorTag(models.Model):
    monitor = models.ForeignKey(
        Monitor, on_delete=models.CASCADE, related_name="tag_links", db_index=False
    )
    tag = models.ForeignKey(Tag, on_delete=models.CASCADE, related_name="monitor_links")

    class Meta:
        db_table = "monitor_tags"
        constraints = [
            models.UniqueConstraint(fields=["monitor", "tag"], name="uq_monitor_tag"),
        ]

    def __str__(self) -> str:
        return f"tag {self.tag_id} on {self.monitor_id}"


class RouteLayer(models.TextChoices):
    ORGANIZATION = "organization"
    PERSONAL = "personal"
    MONITOR = "monitor"


class RouteDisabled(models.TextChoices):
    """Why Pulse itself switched a route off."""

    TARGET_PURGED = "target_purged"
    CONTACT_REMOVED = "contact_removed"


class AlertRoute(models.Model):
    """Sends the openings of the incidents that match every one of its filters to one
    destination, of its own layer. Whose a personal route is: its destination's
    `membership_id`. A deletion never widens one: it is disabled or goes too."""

    layer = models.CharField(max_length=16, choices=RouteLayer.choices)
    destination = models.ForeignKey(
        "notifications.Destination", on_delete=models.PROTECT, related_name="+"
    )
    is_fallback = models.BooleanField(db_default=False)
    # The filters; a null or empty one matches anything. Of the monitor layer,
    # `monitor` is the one it belongs to.
    monitor = models.ForeignKey(
        Monitor, null=True, blank=True, on_delete=models.PROTECT, related_name="+"
    )
    team = models.ForeignKey(
        "teams.Team", null=True, blank=True, on_delete=models.PROTECT, related_name="+"
    )
    # A public.memberships id. No constraint across schemas (docs/adr/0026).
    contact_id = models.BigIntegerField(null=True, blank=True)
    incident_kind = models.CharField(
        max_length=32, choices=IncidentKind.choices, blank=True, db_default=""
    )
    min_severity = models.SmallIntegerField(
        choices=Severity.choices, db_default=Severity.INFO
    )
    enabled = models.BooleanField(db_default=True)
    disabled_reason = models.CharField(
        max_length=32, choices=RouteDisabled.choices, blank=True, db_default=""
    )
    created_at = models.DateTimeField(db_default=ClockTimestamp())

    class Meta:
        db_table = "alert_routes"
        constraints = [
            models.CheckConstraint(
                condition=Q(layer__in=RouteLayer.values), name="ck_route_layer"
            ),
            models.CheckConstraint(
                condition=Q(layer=RouteLayer.ORGANIZATION)
                | (
                    Q(team__isnull=True, contact_id__isnull=True, is_fallback=False)
                    & (
                        Q(layer=RouteLayer.PERSONAL)
                        | Q(layer=RouteLayer.MONITOR, monitor__isnull=False)
                    )
                ),
                name="ck_route_filters",
            ),
            models.CheckConstraint(
                condition=Q(incident_kind="")
                | Q(incident_kind__in=IncidentKind.values),
                name="ck_route_incident_kind",
            ),
            models.CheckConstraint(
                condition=Q(min_severity__in=Severity.values), name="ck_route_severity"
            ),
            models.CheckConstraint(
                condition=Q(disabled_reason="")
                | Q(enabled=False, disabled_reason__in=RouteDisabled.values),
                name="ck_route_disabled",
            ),
        ]
        indexes = [
            models.Index(
                fields=["contact_id"],
                condition=Q(contact_id__isnull=False),
                name="ix_route_contact",
            ),
        ]

    def __str__(self) -> str:
        return f"route {self.pk} ({self.layer}) to {self.destination_id}"


class RouteTag(models.Model):
    """A route with tags matches a monitor that has any of them."""

    route = models.ForeignKey(
        AlertRoute, on_delete=models.CASCADE, related_name="tag_links", db_index=False
    )
    tag = models.ForeignKey(Tag, on_delete=models.PROTECT, related_name="+")

    class Meta:
        db_table = "route_tags"
        constraints = [
            models.UniqueConstraint(fields=["route", "tag"], name="uq_route_tag"),
        ]

    def __str__(self) -> str:
        return f"tag {self.tag_id} on route {self.route_id}"


class MonitorDestination(models.Model):
    """The monitor a destination of scope `resource` belongs to."""

    destination = models.OneToOneField(
        "notifications.Destination", on_delete=models.CASCADE, related_name="+"
    )
    monitor = models.ForeignKey(
        Monitor, on_delete=models.CASCADE, related_name="destination_links"
    )

    class Meta:
        db_table = "monitor_destinations"

    def __str__(self) -> str:
        return f"destination {self.destination_id} of {self.monitor_id}"
