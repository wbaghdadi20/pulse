from core.errors import (
    ConflictError,
    ForbiddenError,
    InvalidInputError,
    UnavailableError,
)


class SlugTaken(ConflictError):
    def __init__(self, slug: str) -> None:
        super().__init__(f'The slug "{slug}" is taken.')
        self.slug = slug


class InvalidSlug(InvalidInputError):
    def __init__(self, problem: str) -> None:
        super().__init__(problem, field="slug")


class InvalidStatusOrigins(InvalidInputError):
    def __init__(self, problem: str) -> None:
        super().__init__(problem, field="status_origins")


class SlugChanged(Exception):
    """URLs and the schema's name are built from the slug, so it never changes."""


class RoleNotAllowed(ForbiddenError):
    """The caller's role in this organization does not allow the action
    (orgs/policy.py). Its code tells it apart from reauth_required: confirming the
    password would not help."""

    def __init__(self) -> None:
        super().__init__(
            "Your role in this organization does not allow this.", "role_not_allowed"
        )


class NotAnActiveMember(InvalidInputError):
    """Tenant rows point at memberships with no foreign key across schemas, so this
    check is what keeps a dangling or foreign membership out (docs/adr/0026)."""

    def __init__(self, membership_id: int) -> None:
        super().__init__(
            f"Membership {membership_id} is not an active member of this organization.",
            field="assignee",
        )
        self.membership_id = membership_id


class OrganizationsBusy(UnavailableError):
    """A signup waited too long for a lock: for its turn to clone (organizations are
    created one at a time), or on another signup with the same email."""

    def __init__(self) -> None:
        super().__init__(
            "Organizations cannot be created right now. Try again shortly."
        )


class TemplateNotReady(UnavailableError):
    """The template schema is missing, behind or ahead of the code: a deploy in
    progress, or `make migrate` not run. `detail` says which, for the log only."""

    def __init__(self, detail: str) -> None:
        super().__init__("Signup is unavailable for a moment. Try again shortly.", 30)
        self.detail = detail


class NoSuchOrganization(Exception):
    """A task's message names a schema that is no organization's: forged, or left
    from one that is gone. The task runs nowhere."""
