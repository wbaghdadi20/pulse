"""Organizations are the tenants: each row names a Postgres schema. These tables are
shared, in public: the request needs them before it can enter a schema."""

import uuid
from typing import Any, TypeAlias

from django.db import models
from django.db.models.functions import Cast, Concat
from django_tenants.models import TenantMixin

from accounts.models import User

from .errors import PublicIdChanged, SlugChanged
from .schemas import PREFIX
from .slugs import MAX_LENGTH, validate_slug
from .tenancy import PUBLIC_SCHEMA

NAME_MAX_LENGTH = 100


class OrganizationQuerySet(models.QuerySet["Organization"]):
    def any_state(self) -> "OrganizationQuerySet":
        """Every organization, whatever its state: all rows but the public tenant's."""
        return self.exclude(schema_name=PUBLIC_SCHEMA)

    def active(self) -> "OrganizationQuerySet":
        """The organizations that can be served: all of them until organizations can
        be deleted."""
        return self.any_state()


class Organization(TenantMixin):  # type: ignore[misc]
    # TenantMixin's field, its unique constraint named here instead (ADR 0003).
    schema_name = models.CharField(max_length=63)
    name = models.CharField(max_length=NAME_MAX_LENGTH)
    slug = models.CharField(max_length=MAX_LENGTH, validators=[validate_slug])
    public_id = models.UUIDField(default=uuid.uuid4, editable=False)
    created_at = models.DateTimeField(auto_now_add=True)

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
        ]

    def __str__(self) -> str:
        return f"{self.slug} ({self.public_id})"

    @classmethod
    def from_db(cls, *args: Any, **kwargs: Any) -> "Organization":
        org: Organization = super().from_db(*args, **kwargs)
        org._remember_saved()
        return org

    def save(self, *args: Any, **kwargs: Any) -> None:
        saved_slug = getattr(self, "_saved_slug", None)
        if saved_slug is not None and saved_slug != self.slug:
            raise SlugChanged(f"{saved_slug} cannot become {self.slug}")
        saved_public_id = getattr(self, "_saved_public_id", None)
        if saved_public_id is not None and saved_public_id != self.public_id:
            raise PublicIdChanged(f"{saved_public_id} cannot become {self.public_id}")
        super().save(*args, **kwargs)
        self._remember_saved()

    def _remember_saved(self) -> None:
        # Deferred fields stay unknown: reading them here would cost a query.
        loaded = self.__dict__
        self._saved_slug = loaded.get("slug")
        self._saved_public_id = loaded.get("public_id")


class MembershipQuerySet(models.QuerySet["Membership"]):
    def active(self) -> "MembershipQuerySet":
        """Memberships that still give access: their account exists."""
        return self.filter(user__isnull=False)


class MembershipRole(models.TextChoices):
    """What each may do is orgs/policy.py's."""

    OWNER = "owner"
    ADMIN = "admin"
    MEMBER = "member"


class Membership(models.Model):
    Role: TypeAlias = MembershipRole

    # Nullable, SET_NULL: the membership, and what tenant rows say about it, outlive
    # a purged account.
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

    objects = MembershipQuerySet.as_manager()

    class Meta:
        db_table = "memberships"
        constraints = [
            # One role per person per organization. No index of its own on user:
            # this one starts with user_id.
            models.UniqueConstraint(
                fields=["user", "organization"], name="uq_membership_user_organization"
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
