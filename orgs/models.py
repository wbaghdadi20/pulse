"""Organizations are the tenants: each row names a Postgres schema. These tables are
shared, in public: the request needs them before it can enter a schema."""

import uuid
from collections.abc import Iterable
from datetime import datetime
from typing import Any, TypeAlias

from django.core.serializers.json import DjangoJSONEncoder
from django.db import models
from django.db.models.functions import Cast, Coalesce, Concat, Lower, Now
from django.db.models.lookups import Exact
from django_tenants.models import TenantMixin

from accounts.models import User
from core.db import ClockTimestamp, JsonbTypeof, NullableFixedCharField

from .errors import PublicIdChanged, SlugChanged
from .schemas import PREFIX
from .slugs import MAX_LENGTH, validate_slug
from .tenancy import PUBLIC_SCHEMA

NAME_MAX_LENGTH = 100
DELETED_BY_FOREIGN_KEY = "fk_organization_deleted_by"
# A field deferred when the row was read: a released slug is a known None.
UNKNOWN = object()


class OrganizationQuerySet(models.QuerySet["Organization"]):
    def any_state(self) -> OrganizationQuerySet:
        """Every organization, whatever its state: all rows but the public tenant's."""
        return self.exclude(schema_name=PUBLIC_SCHEMA)

    def active(self) -> OrganizationQuerySet:
        """The organizations that can be served: not deleted."""
        return self.any_state().filter(deleted_at__isnull=True)

    def restorable(self) -> OrganizationQuerySet:
        """Deleted, and their grace period not over on the database's clock when the
        statement runs."""
        return self.any_state().filter(
            deleted_at__isnull=False, purge_after__gt=ClockTimestamp()
        )


class DeleteReason(models.TextChoices):
    DELETED = "deleted"
    LAST_MEMBER_LEFT = "last_member_left"


class Organization(TenantMixin):  # type: ignore[misc]
    # TenantMixin's field, its unique constraint named here instead (ADR 0003).
    schema_name = models.CharField(max_length=63)
    name = models.CharField(max_length=NAME_MAX_LENGTH)
    slug = models.CharField(  # noqa: DJ001
        max_length=MAX_LENGTH, validators=[validate_slug], null=True
    )
    public_id = models.UUIDField(default=uuid.uuid4, editable=False)
    created_at = models.DateTimeField(auto_now_add=True, null=True)
    deleted_at = models.DateTimeField(null=True, blank=True)
    purge_after = models.DateTimeField(null=True, blank=True)
    # ON DELETE SET NULL is the database's (DELETED_BY_FOREIGN_KEY, in orgs 0013):
    # Django refuses either kind here, as memberships reference this model with
    # Python's CASCADE and invites with the database's (check fields.E323).
    deleted_by = models.ForeignKey(
        User,
        null=True,
        blank=True,
        on_delete=models.DO_NOTHING,
        db_constraint=False,
        related_name="+",
        db_index=False,
    )
    delete_reason = models.CharField(  # noqa: DJ001
        max_length=16, null=True, blank=True, choices=DeleteReason.choices
    )
    purged_at = models.DateTimeField(null=True, blank=True)
    # Until when the slug stays on the row after a purge; HELD_FOR_EVER for an
    # operator's hold.
    slug_held_until = models.DateTimeField(null=True, blank=True)
    slug_released_at = models.DateTimeField(null=True, blank=True)

    # orgs.template.clone_into creates the schema, so that its error is the one
    # raised, not the library's cleanup failing after it.
    auto_create_schema = False
    # The template holds no rows worth copying; NODATA makes sure none are.
    clone_mode = "NODATA"

    objects = OrganizationQuerySet.as_manager()

    class Meta:
        db_table = "organizations"
        constraints = [
            models.UniqueConstraint(fields=["slug"], name="uq_organization_slug"),
            models.UniqueConstraint(
                fields=["schema_name"], name="uq_organization_schema_name"
            ),
            models.UniqueConstraint(
                fields=["public_id"], name="uq_organization_public_id"
            ),
            models.CheckConstraint(
                condition=models.Q(schema_name="public")
                | models.Q(
                    schema_name=Concat(
                        models.Value(PREFIX), Cast("id", models.TextField())
                    )
                ),
                name="ck_organization_schema_name_is_id",
            ),
            models.CheckConstraint(
                condition=models.Q(deleted_at__isnull=True, purge_after__isnull=True)
                | models.Q(deleted_at__isnull=False, purge_after__isnull=False),
                name="ck_organization_deleted",
            ),
            models.CheckConstraint(
                condition=models.Q(delete_reason__isnull=True)
                | models.Q(
                    delete_reason__in=DeleteReason.values, deleted_at__isnull=False
                ),
                name="ck_organization_delete_reason",
            ),
            models.CheckConstraint(
                condition=models.Q(purged_at__isnull=True)
                | models.Q(
                    deleted_at__isnull=False,
                    purge_after__lte=models.F("purged_at"),
                    slug_held_until__isnull=False,
                    name="",
                    created_at__isnull=True,
                    deleted_by__isnull=True,
                    delete_reason__isnull=True,
                ),
                name="ck_organization_purged",
            ),
            models.CheckConstraint(
                condition=models.Q(created_at__isnull=False)
                | models.Q(purged_at__isnull=False),
                name="ck_organization_created_at",
            ),
            models.CheckConstraint(
                condition=models.Q(slug__isnull=False, slug_released_at__isnull=True)
                | models.Q(
                    slug__isnull=True,
                    slug_released_at__isnull=False,
                    purged_at__isnull=False,
                ),
                name="ck_organization_slug_released",
            ),
        ]

    def __str__(self) -> str:
        if self.slug is None:
            return f"{self.public_id} (slug released)"
        return f"{self.slug} ({self.public_id})"

    @classmethod
    def from_db(cls, *args: Any, **kwargs: Any) -> Organization:
        org: Organization = super().from_db(*args, **kwargs)
        org._remember_saved()
        return org

    def refresh_from_db(
        self,
        using: str | None = None,
        fields: Iterable[str] | None = None,
        from_queryset: models.QuerySet[Organization] | None = None,
    ) -> None:
        reloaded = None if fields is None else set(fields)
        super().refresh_from_db(using, reloaded, from_queryset)
        self._remember_saved(reloaded)

    def save(self, *args: Any, **kwargs: Any) -> None:
        saved_slug = getattr(self, "_saved_slug", UNKNOWN)
        if saved_slug is not UNKNOWN and saved_slug != self.slug:
            raise SlugChanged(f"{saved_slug} cannot become {self.slug}")
        saved_public_id = getattr(self, "_saved_public_id", None)
        if saved_public_id is not None and saved_public_id != self.public_id:
            raise PublicIdChanged(f"{saved_public_id} cannot become {self.public_id}")
        super().save(*args, **kwargs)
        self._remember_saved()

    def _remember_saved(self, reloaded: set[str] | None = None) -> None:
        # A field the refresh left alone may hold an unsaved change. Deferred fields stay
        # unknown: reading them here would cost a query.
        loaded = self.__dict__
        if reloaded is None or "slug" in reloaded:
            self._saved_slug = loaded.get("slug", UNKNOWN)
        if reloaded is None or "public_id" in reloaded:
            self._saved_public_id = loaded.get("public_id")


class MembershipQuerySet(models.QuerySet["Membership"]):
    def active(self) -> MembershipQuerySet:
        """Memberships that give access: not ended, of an account that exists and is
        not deactivated."""
        return self.filter(removed_at__isnull=True, user__is_active=True)

    def person(self, pk: int) -> tuple[int | None, str | None]:
        """The id and email of the account whose membership this is, or was before it
        ended; None once the account is purged."""
        found: tuple[int | None, str | None] = (
            self.filter(pk=pk)
            .values_list(
                Coalesce("user_id", "former_user_id"),
                Coalesce("user__email", "former_user__email"),
            )
            .get()
        )
        return found


class MembershipRole(models.TextChoices):
    """What each may do is orgs/policy.py's."""

    OWNER = "owner"
    ADMIN = "admin"
    MEMBER = "member"


class Membership(models.Model):
    Role: TypeAlias = MembershipRole  # noqa: UP040

    # Nullable, SET_NULL: the membership, and what tenant rows say about it, outlive
    # a purged account. Null once it ended too, for a release that does not know
    # removed_at: `former_user` keeps whose it was (docs/adr/0014).
    user = models.ForeignKey(
        User,
        null=True,
        on_delete=models.SET_NULL,
        related_name="memberships",
        db_index=False,
    )
    organization = models.ForeignKey(
        Organization, on_delete=models.CASCADE, related_name="memberships"
    )
    role = models.CharField(max_length=20, choices=Role.choices)
    created_at = models.DateTimeField(auto_now_add=True)
    # Whose invite it joined by; null for the owner who signed up, or once that
    # account is gone. Python's SET_NULL, as `user`: Django refuses a model whose
    # references mix Python's and the database's kinds (check models.E050).
    invited_by = models.ForeignKey(
        User, null=True, blank=True, on_delete=models.SET_NULL, related_name="+"
    )
    # An ended membership is kept: who was here, until when. Joining again makes a
    # new one. removed_by is the person themselves when they left, and null when an
    # operator's deactivation ended it.
    removed_at = models.DateTimeField(null=True, blank=True)
    former_user = models.ForeignKey(
        User,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="+",
        db_index=False,
    )
    removed_by = models.ForeignKey(
        User,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="+",
        db_index=False,
    )

    objects = MembershipQuerySet.as_manager()

    class Meta:
        db_table = "memberships"
        constraints = [
            # One per person per organization, beside the ended ones, which have no
            # user. No index of its own on user: this one starts with user_id.
            models.UniqueConstraint(
                fields=["user", "organization"],
                name="uq_membership_user_organization",
            ),
            models.CheckConstraint(
                condition=models.Q(removed_at__isnull=True, former_user__isnull=True)
                | models.Q(removed_at__isnull=False, user__isnull=True),
                name="ck_membership_former_user",
            ),
            models.CheckConstraint(
                condition=models.Q(removed_by__isnull=True)
                | models.Q(removed_at__isnull=False),
                name="ck_membership_removed_by",
            ),
            models.CheckConstraint(
                condition=models.Q(role__in=MembershipRole.values),
                name="ck_membership_role",
            ),
            # At most one; the services keep at least one (docs/adr/0035).
            models.UniqueConstraint(
                fields=["organization"],
                condition=models.Q(role=MembershipRole.OWNER),
                name="uq_membership_one_owner",
            ),
        ]

    def __str__(self) -> str:
        return f"{self.user_id} in {self.organization_id} as {self.role}"


# The roles a member's invite can give. Never owner: ownership moves by a transfer,
# or comes with the operator's invitation of a new organization's first owner.
INVITE_ROLES = [MembershipRole.ADMIN, MembershipRole.MEMBER]


class InviteQuerySet(models.QuerySet["Invite"]):
    def pending(self, now: datetime) -> InviteQuerySet:
        """Neither used nor revoked, and not expired at `now`: the ones that work."""
        return self.filter(
            used_at__isnull=True, revoked_at__isnull=True, expires_at__gt=now
        )


class InviteMailStatus(models.TextChoices):
    """Where an invite's newest mail is: waiting or being retried, accepted by the
    relay, refused for good, or never going (mail off, or the retries ran out)."""

    QUEUED = "queued"
    SENT = "sent"
    REFUSED = "refused"
    NOT_SENT = "not_sent"


class Invite(models.Model):
    """A one-time invitation into an organization, for one email and a role. Only the
    token's sha256 is kept (docs/adr/0040); none while its mail waits to be sent
    (docs/adr/0050)."""

    organization = models.ForeignKey(
        Organization, on_delete=models.DB_CASCADE, related_name="invites"
    )
    email = models.EmailField()
    role = models.CharField(max_length=20, choices=MembershipRole.choices)
    token_hash = NullableFixedCharField(max_length=64, null=True, blank=True)
    created_by = models.ForeignKey(
        User, null=True, blank=True, on_delete=models.DB_SET_NULL, related_name="+"
    )
    mail_status = models.CharField(
        max_length=8,
        choices=InviteMailStatus.choices,
        db_default=InviteMailStatus.NOT_SENT,
    )
    # Each mail of the invite has the next round; a task for an older one does nothing.
    mail_round = models.SmallIntegerField(db_default=0)
    created_at = models.DateTimeField()
    expires_at = models.DateTimeField()
    used_at = models.DateTimeField(null=True, blank=True)
    revoked_at = models.DateTimeField(null=True, blank=True)

    objects = InviteQuerySet.as_manager()

    class Meta:
        db_table = "invites"
        constraints = [
            models.UniqueConstraint(fields=["token_hash"], name="uq_invite_token_hash"),
            models.CheckConstraint(
                condition=models.Q(email=Lower("email")),
                name="ck_invite_email_lowercase",
            ),
            models.CheckConstraint(
                condition=models.Q(role__in=MembershipRole.values),
                name="ck_invite_role",
            ),
            models.UniqueConstraint(
                fields=["organization"],
                condition=models.Q(
                    role=MembershipRole.OWNER,
                    used_at__isnull=True,
                    revoked_at__isnull=True,
                ),
                name="uq_invite_one_pending_owner",
            ),
            models.CheckConstraint(
                condition=models.Q(mail_status__in=InviteMailStatus.values),
                name="ck_invite_mail_status",
            ),
            models.CheckConstraint(
                condition=models.Q(mail_round__gte=0), name="ck_invite_mail_round"
            ),
        ]

    def __str__(self) -> str:
        return f"invite {self.pk} to {self.organization_id} as {self.role}"


class SchemaRelease(models.Model):
    """Which release last migrated a schema, the newest that ever did, and whether
    the last run finished (docs/adr/0041). django_migrations stays each schema's
    record of what is applied; this is the window a clone checks: a template whose
    newest migrations this code was proven to run on, never one half migrated."""

    class State(models.TextChoices):
        MIGRATING = "migrating"
        READY = "ready"

    schema_name = models.CharField(max_length=63, primary_key=True)
    release = models.CharField(max_length=32, db_default="")
    newest_release = models.CharField(max_length=32, db_default="")
    base_release = models.CharField(max_length=32, db_default="")
    state = models.CharField(max_length=9, choices=State)
    updated_at = models.DateTimeField(db_default=Now())

    class Meta:
        db_table = "schema_releases"
        constraints = [
            models.CheckConstraint(
                condition=models.Q(state__in=["migrating", "ready"]),
                name="ck_schema_release_state",
            ),
        ]

    def __str__(self) -> str:
        return f"{self.schema_name}: {self.release or 'unknown'} ({self.state})"


class OperatorEvent(models.Model):
    """What an operator, or a path that creates an organization, did (docs/adr/0044).
    In public, so it outlives the organization: its id and slug are copied, without a
    foreign key. Never a proof, a hash or an email."""

    id = models.BigAutoField(primary_key=True)
    at = models.DateTimeField(db_default=ClockTimestamp())
    # The name the operator gave, or the path that acted (signup).
    actor = models.CharField(max_length=100)
    # The login that ran the command; empty for a request.
    ran_by = models.CharField(max_length=100, db_default="")
    action = models.CharField(max_length=64)
    organization_id = models.BigIntegerField(null=True, blank=True)
    organization_slug = models.CharField(max_length=63, db_default="")
    changes = models.JSONField(encoder=DjangoJSONEncoder)
    request_id = models.CharField(max_length=64, db_default="")

    class Meta:
        db_table = "operator_events"
        constraints = [
            models.CheckConstraint(
                condition=Exact(
                    JsonbTypeof(models.F("changes")), models.Value("object")
                ),
                name="ck_operator_event_changes_object",
            ),
        ]
        indexes = [
            models.Index(
                fields=["organization_id", "at"], name="operator_events_org_at_idx"
            ),
        ]

    def __str__(self) -> str:
        return f"{self.action} by {self.actor} at {self.at}"
