from enum import StrEnum

from core.errors import (
    ConflictError,
    ForbiddenError,
    InvalidInputError,
    NotFoundError,
    UnavailableError,
)


class SlugTaken(ConflictError):
    def __init__(self, slug: str) -> None:
        super().__init__(f'The slug "{slug}" is taken.')
        self.slug = slug


class InvalidSlug(InvalidInputError):
    def __init__(self, problem: str) -> None:
        super().__init__(problem, field="slug")


class SlugChanged(Exception):
    """Renaming an organization is not built yet (docs/adr/0033)."""


class PublicIdChanged(Exception):
    pass


class SchemaNameTaken(Exception):
    """The schema name of a new organization's id is taken: the id sequence moved
    back, or a stray schema. Not the slug's fault, so a 500, never a 409."""


class RoleNotAllowed(ForbiddenError):
    """The caller's roles, in the organization and in the team acted on, do not
    allow the action (orgs/policy.py). Its code tells it apart from reauth_required:
    confirming the password would not help."""

    def __init__(self) -> None:
        super().__init__("Your role does not allow this.", "role_not_allowed")


class MfaEnrollmentRequired(ForbiddenError):
    """An owner or admin with no second factor: their role allows the action, but
    they change nothing until they set one up (docs/adr/0056-mfa.md)."""

    def __init__(self) -> None:
        super().__init__(
            "Set up a second factor first: POST /me/mfa.", "mfa_enrollment_required"
        )


class MfaRequired(ForbiddenError):
    """An owner or admin whose session has not proven their second factor."""

    def __init__(self) -> None:
        super().__init__("Confirm with a code: POST /reauth.", "mfa_required")


class NotAnActiveMember(InvalidInputError):
    """Tenant rows point at memberships with no foreign key across schemas, so this
    check is what keeps a dangling or foreign membership out (docs/adr/0026)."""

    def __init__(self, membership_id: int, field: str = "contact_id") -> None:
        super().__init__(
            f"Membership {membership_id} is not an active member of this organization.",
            field=field,
        )
        self.membership_id = membership_id


class NoActiveMemberWithEmail(InvalidInputError):
    """The same answer for an email with no account, one of another organization,
    and one whose membership here has ended."""

    def __init__(self) -> None:
        super().__init__(
            "No active member of this organization has this email.", field="email"
        )


class OrganizationsBusy(UnavailableError):
    """A signup waited too long for a lock: for its turn to clone (organizations are
    created one at a time), or on another signup with the same email. Also an
    operator's command on organizations: a lock wait too long, or a drop while
    migrate_all migrates the organization."""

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


class PreflightFailed(Exception):
    def __init__(self, organization: str) -> None:
        super().__init__(f"The preflight could not read {organization}.")
        self.organization = organization


class NoSuchOrganization(Exception):
    """A task's message names a schema that is no organization's: forged, or left
    from one that is gone. The task runs nowhere."""


class InvalidInvite(InvalidInputError):
    """Unknown, used, revoked or expired, or for another email: one answer, so a
    token says nothing about why it does not work."""

    def __init__(self, field: str) -> None:
        super().__init__("This invite is not valid.", field=field)


class AlreadyAMember(ConflictError):
    def __init__(self) -> None:
        super().__init__("Already an active member of this organization.")


class InviteNotFound(NotFoundError):
    """Unknown, of another organization, or no longer pending."""

    def __init__(self, pk: int) -> None:
        super().__init__(f"Invite {pk} not found.")
        self.pk = pk


class MemberNotFound(NotFoundError):
    """No active member of this organization has this membership id."""

    def __init__(self, pk: int) -> None:
        super().__init__(f"Member {pk} not found.")
        self.pk = pk


class RemoveOneself(InvalidInputError):
    def __init__(self) -> None:
        super().__init__(
            "Leave with POST /t/<slug>/leave.",
            field="non_field_errors",
        )


class OwnerMustTransfer(ConflictError):
    """The owner does not leave the others without one (docs/adr/0035)."""

    def __init__(self) -> None:
        super().__init__("Transfer ownership first.")


class OwnerRoleFixed(InvalidInputError):
    def __init__(self) -> None:
        super().__init__(
            "Only a transfer of ownership makes or unmakes an owner.", field="role"
        )


class NotTransferable(InvalidInputError):
    """The same answer for a member, the caller, an admin whose account is gone, and
    a membership of another organization or of nobody."""

    def __init__(self) -> None:
        super().__init__(
            "Ownership goes only to another active admin of this organization.",
            field="membership_id",
        )


class KeyNotAllowed(ForbiddenError):
    """An API key asked for what no key does, whatever its role: people, keys, or an
    action that needs a recent password (orgs/policy.py KEY_NEVER)."""

    def __init__(self) -> None:
        super().__init__("An API key cannot do this.", "key_not_allowed")


class UnknownOrganization(NotFoundError):
    """No organization, in any state, has this slug: for the operator's commands."""

    def __init__(self, slug: str) -> None:
        super().__init__(f"No organization {slug}.")
        self.slug = slug


class OrganizationGone(NotFoundError):
    """Deleted, or past restoring: answered as an unknown slug is, byte for byte
    (core.views.not_found)."""

    def __init__(self) -> None:
        super().__init__("Not found.")


class RestoreRefusal(StrEnum):
    """Why an operator's restore changed nothing, as the operator log keeps it."""

    UNKNOWN = "unknown"
    NOT_DELETED = "not_deleted"
    PURGED = "purged"
    OTHER_DELETION = "other_deletion"
    GRACE_OVER = "grace_over"
    SCHEMA_MISSING = "schema_missing"
    NO_OWNER = "no_owner"
    BUSY = "busy"
    FAILED = "failed"


class RestoreRefused(ConflictError):
    """An operator's restore of an organization that cannot be restored, or not by
    this command any more (docs/adr/0061)."""

    def __init__(self, outcome: RestoreRefusal, message: str) -> None:
        super().__init__(message)
        self.outcome = outcome


class OrganizationClaimed(ConflictError):
    """The organization has, or had, a member or a used invite: it is its owner's
    now, and the operator's commands for an unclaimed one refuse it."""


class OwnerInvitePending(ConflictError):
    def __init__(self, slug: str) -> None:
        super().__init__(
            f"{slug} already has a pending owner invitation: resend it instead."
        )
        self.slug = slug


class NoOwnerInvite(ConflictError):
    """No owner invitation was ever made for it: an organization made before the
    operator's commands, such as the test database's."""

    def __init__(self, slug: str) -> None:
        super().__init__(f"{slug} has no owner invitation to resend.")
        self.slug = slug


class InvitesNotMailed(ConflictError):
    def __init__(self) -> None:
        super().__init__(
            "Pulse sends no mail: revoke this invite and make a new one to hand over "
            "its token."
        )
