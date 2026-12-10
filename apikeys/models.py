"""API keys, in the organization's schema like its teams (docs/adr/0039). Only the
key's sha256 is kept, with the 8 characters lists and logs show."""

from django.db import models
from django.db.models import Q
from django.db.models.functions import Now

from core.db import FixedCharField

# The foreign key of ApiKey.team, by the name Django gave it. A new organization's
# schema keeps it: the clone adds foreign keys under the template's names.
API_KEY_TEAM_FOREIGN_KEY = "api_keys_team_id_29e42555_fk_teams_id"
NAME_MAX_LENGTH = 100


class KeyRole(models.TextChoices):
    ADMIN = "admin"
    LEAD = "lead"
    MEMBER = "member"


ORGANIZATION_KEY_ROLES = [KeyRole.ADMIN, KeyRole.MEMBER]
TEAM_KEY_ROLES = [KeyRole.LEAD, KeyRole.MEMBER]


class ApiKeyQuerySet(models.QuerySet["ApiKey"]):
    def usable(self) -> ApiKeyQuerySet:
        """Neither revoked nor expired, on the database's clock."""
        return self.filter(revoked_at__isnull=True).filter(
            Q(expires_at__isnull=True) | Q(expires_at__gt=Now())
        )


class ApiKey(models.Model):
    name = models.CharField(max_length=NAME_MAX_LENGTH)
    prefix = FixedCharField(max_length=8)
    key_hash = FixedCharField(max_length=64)
    # No team: the organization's key.
    team = models.ForeignKey(
        "teams.Team",
        null=True,
        blank=True,
        on_delete=models.PROTECT,
        related_name="api_keys",
    )
    role = models.CharField(max_length=16, choices=KeyRole.choices)
    # A public.memberships id: who created it. No database constraint across schemas
    # (docs/adr/0026). The key outlives its creator's membership, so the list joins
    # it with a LEFT JOIN: null is allowed, and only create_key writes it.
    created_by = models.ForeignKey(
        "orgs.Membership",
        null=True,
        blank=True,
        on_delete=models.DO_NOTHING,
        db_constraint=False,
        related_name="+",
    )
    created_at = models.DateTimeField()
    expires_at = models.DateTimeField(null=True, blank=True)
    last_used_at = models.DateTimeField(null=True, blank=True)
    revoked_at = models.DateTimeField(null=True, blank=True)

    objects = ApiKeyQuerySet.as_manager()

    class Meta:
        db_table = "api_keys"
        constraints = [
            models.UniqueConstraint(fields=["prefix"], name="uq_api_key_prefix"),
            models.UniqueConstraint(fields=["key_hash"], name="uq_api_key_hash"),
            # Whitespace as Postgres's \s sees it, as ck_team_name_trimmed.
            models.CheckConstraint(
                condition=~Q(name="") & ~Q(name__regex=r"^\s|\s$"),
                name="ck_api_key_name_trimmed",
            ),
            models.CheckConstraint(
                condition=Q(prefix__regex=r"^[0-9A-Za-z]{8}$"),
                name="ck_api_key_prefix_format",
            ),
            models.CheckConstraint(
                condition=Q(key_hash__regex=r"^[0-9a-f]{64}$"),
                name="ck_api_key_hash_format",
            ),
            models.CheckConstraint(
                condition=Q(team__isnull=True, role__in=ORGANIZATION_KEY_ROLES)
                | Q(team__isnull=False, role__in=TEAM_KEY_ROLES),
                name="ck_api_key_role",
            ),
            models.CheckConstraint(
                condition=Q(expires_at__isnull=True)
                | Q(expires_at__gt=models.F("created_at")),
                name="ck_api_key_expiry_after_creation",
            ),
        ]

    def __str__(self) -> str:
        return f"key {self.pk} ({self.prefix})"
