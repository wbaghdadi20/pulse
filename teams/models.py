"""Teams inside an organization, in its schema like its monitors (docs/adr/0026)."""

from django.core.validators import MaxValueValidator, MinValueValidator
from django.db import models
from django.db.models import Q
from django.db.models.functions import Lower

from core.db import ClockTimestamp
from monitors.models import (
    MAX_AVAILABILITY_TARGET,
    MAX_DEGRADED_LATENCY_MS,
    MIN_AVAILABILITY_TARGET,
)

NAME_MAX_LENGTH = 100


class TeamRole(models.TextChoices):
    LEAD = "lead"
    MEMBER = "member"


class Team(models.Model):
    name = models.CharField(max_length=NAME_MAX_LENGTH)
    # The slow-response threshold of its monitors that set none. null: none.
    degraded_latency_ms = models.PositiveIntegerField(
        null=True,
        blank=True,
        validators=[MinValueValidator(1), MaxValueValidator(MAX_DEGRADED_LATENCY_MS)],
    )
    # A percent the reliability report judges its mean availability by. null: none.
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
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = "teams"
        constraints = [
            # On an expression, so a unique index: a clone keeps its name, where it
            # renames plain UNIQUE constraints (orgs/template.py).
            models.UniqueConstraint(Lower("name"), name="uq_team_name"),
            # Whitespace as Postgres's \s sees it, where btrim() takes spaces only.
            models.CheckConstraint(
                condition=~Q(name="") & ~Q(name__regex=r"^\s|\s$"),
                name="ck_team_name_trimmed",
            ),
            models.CheckConstraint(
                condition=Q(degraded_latency_ms__isnull=True)
                | Q(degraded_latency_ms__range=(1, MAX_DEGRADED_LATENCY_MS)),
                name="ck_team_degraded_latency_range",
            ),
            models.CheckConstraint(
                condition=Q(availability_target__isnull=True)
                | Q(
                    availability_target__range=(
                        MIN_AVAILABILITY_TARGET,
                        MAX_AVAILABILITY_TARGET,
                    )
                ),
                name="ck_team_availability_target_range",
            ),
        ]

    def __str__(self) -> str:
        return self.name


class TeamTargetVersion(models.Model):
    """A team's availability target from the UTC day `effective_from` on, as
    MonitorTargetVersion keeps a monitor's (docs/adr/0065)."""

    # No foreign key: a version outlives its team's deletion.
    team_id = models.BigIntegerField()
    effective_from = models.DateField()
    availability_target = models.DecimalField(max_digits=6, decimal_places=3, null=True)
    set_at = models.DateTimeField(db_default=ClockTimestamp())

    class Meta:
        db_table = "team_target_versions"
        constraints = [
            models.UniqueConstraint(
                fields=["team_id", "effective_from"], name="uq_team_target_version"
            ),
            models.CheckConstraint(
                condition=Q(availability_target__isnull=True)
                | Q(
                    availability_target__range=(
                        MIN_AVAILABILITY_TARGET,
                        MAX_AVAILABILITY_TARGET,
                    )
                ),
                name="ck_team_target_version_range",
            ),
        ]

    def __str__(self) -> str:
        return (
            f"{self.team_id} at {self.availability_target} from {self.effective_from}"
        )


class TeamMember(models.Model):
    # No single-column index: uq_team_member below starts with team_id.
    team = models.ForeignKey(
        Team, on_delete=models.DB_CASCADE, related_name="members", db_index=False
    )
    # A public.memberships id. No database constraint across schemas: the services
    # that store one check it (docs/adr/0026).
    membership = models.ForeignKey(
        "orgs.Membership",
        on_delete=models.DO_NOTHING,
        db_constraint=False,
        db_index=False,
        related_name="team_memberships",
    )
    role = models.CharField(max_length=16, choices=TeamRole.choices)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = "team_members"
        constraints = [
            models.UniqueConstraint(
                fields=["team", "membership"], name="uq_team_member"
            ),
            models.CheckConstraint(
                condition=Q(role__in=TeamRole.values), name="ck_team_member_role"
            ),
        ]
        indexes = [
            models.Index(fields=["membership"], name="team_members_membership_idx"),
        ]

    def __str__(self) -> str:
        return f"{self.membership_id} in {self.team_id} as {self.role}"
