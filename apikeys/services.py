"""API keys: making, listing and revoking them, and the key a request is made with.
No HTTP in here."""

from dataclasses import dataclass
from datetime import timedelta
from typing import TYPE_CHECKING, Any, TypedDict, cast

from django.conf import settings
from django.db import IntegrityError, transaction
from django.db.models import BooleanField, ExpressionWrapper, Q, QuerySet
from django.db.models.functions import Now

from audit import recording as audit
from audit.actions import Action as Audited
from audit.recording import Target
from core import ratelimit
from core.db import (
    check_at_each_statement,
    database_clock,
    delete_at_once,
    violated_constraint,
)
from core.errors import TooManyAttemptsError
from core.throttling import RateLimitThrottle
from orgs import lookup, members, policy
from orgs.errors import OrganizationGone
from orgs.limits import LimitName, Limits, limits_of, require_below
from orgs.models import Membership, Organization
from orgs.policy import KEY_RULES, Action, Actor, SecondFactor
from orgs.tenancy import current_schema
from teams.errors import UnknownTeam
from teams.models import Team

from . import keys
from .errors import ApiKeyNotFound, InvalidKey
from .models import API_KEY_TEAM_FOREIGN_KEY, ApiKey

if TYPE_CHECKING:
    from django_stubs_ext import WithAnnotations

LAST_USED_EVERY = timedelta(seconds=60)
ENDED_KEY_KEPT = timedelta(days=90)
# A new key that collides with a stored prefix or hash is made again, this many
# times in all: past that the generator is broken, and the error says so.
ATTEMPTS = 3
_UNIQUE = {"uq_api_key_prefix", "uq_api_key_hash"}
# What an audit entry keeps of a key (docs/adr/0044): never its hash.
AUDITED_FIELDS = ("name", "prefix", "team_id", "role", "expires_at")


class _UseIsDue(TypedDict):
    use_is_due: bool


@dataclass(frozen=True)
class Created:
    key: ApiKey
    # The key itself: in this answer only, never stored.
    secret: str


def create_key(
    caller: Membership, data: dict[str, Any], *, factor: SecondFactor
) -> Created:
    """A key of the organization (`team_id` None) or of one team, with `role`, `name`
    and `expires_in_days` (None: never). The caller's right is checked again under
    the organization's lock, which also makes the count of keys hold."""
    with transaction.atomic():
        check_at_each_statement(API_KEY_TEAM_FOREIGN_KEY)
        org = members.lock_organization(caller.organization_id)
        fresh = members.require_again(caller, Action.MANAGE_API_KEYS, factor)
        team = _locked_team(data["team_id"])
        not_revoked = ApiKey.objects.filter(revoked_at__isnull=True).count()
        require_below(org, "max_api_keys", not_revoked)
        created_at = database_clock()
        days = data["expires_in_days"]
        expires_at = None if days is None else created_at + timedelta(days=days)
        key, secret = _insert(
            ApiKey(
                name=data["name"],
                team=team,
                role=data["role"],
                created_by=fresh,
                created_at=created_at,
                expires_at=expires_at,
            )
        )
        audit.record(
            Actor.of(fresh, factor),
            Audited.API_KEY_CREATED,
            Target.api_key(key),
            after={field: getattr(key, field) for field in AUDITED_FIELDS},
        )
    _log("api_key_created", fresh, key, org)
    return Created(key, secret)


def _locked_team(team_id: int | None) -> Team | None:
    if team_id is None:
        return None
    team = Team.objects.select_for_update(no_key=True).filter(pk=team_id).first()
    if team is None:
        raise UnknownTeam("team_id")
    return team


def _insert(key: ApiKey) -> tuple[ApiKey, str]:
    for attempt in range(1, ATTEMPTS + 1):
        secret = keys.generate()
        key.prefix, key.key_hash = keys.prefix_of(secret), keys.hash_of(secret)
        try:
            with transaction.atomic():
                key.save(force_insert=True)
        except IntegrityError as exc:
            constraint = violated_constraint(exc)
            if constraint == API_KEY_TEAM_FOREIGN_KEY:
                raise UnknownTeam("team_id") from exc
            if constraint not in _UNIQUE or attempt == ATTEMPTS:
                raise
            key.pk = None
            continue
        return key, secret
    raise AssertionError("unreachable")


def list_keys(include_revoked: bool) -> QuerySet[ApiKey]:
    """Newest first, with their team and creator. Lazy: the paginator counts and
    slices first."""
    found = ApiKey.objects.select_related(
        "team",
        "created_by__user",
        "created_by__former_user",
        "created_by__organization",
    ).order_by("-created_at", "-id")
    return found if include_revoked else found.filter(revoked_at__isnull=True)


def revoke_key(caller: Membership, pk: int, *, factor: SecondFactor) -> None:
    """The key stops working at its next request. A key revoked already stays as it
    was; an id that is no key of this organization is a 404."""
    actor = Actor.of(caller, factor)
    policy.require(actor, Action.MANAGE_API_KEYS)
    with transaction.atomic():
        changed = ApiKey.objects.filter(pk=pk, revoked_at__isnull=True).update(
            revoked_at=Now()
        )
        key = ApiKey.objects.filter(pk=pk).first()
        if key is None:
            raise ApiKeyNotFound(pk)
        if changed:
            audit.record(
                actor,
                Audited.API_KEY_REVOKED,
                Target.api_key(key),
                {"revoked_at": None},
                {"revoked_at": key.revoked_at},
            )
    if changed:
        _log("api_key_revoked", caller, key, caller.organization)


def delete_ended_keys() -> int:
    """The keys of the organization the connection is in that were revoked or
    expired more than ENDED_KEY_KEPT ago, on the database's clock."""
    cutoff = Now() - ENDED_KEY_KEPT
    return delete_at_once(
        ApiKey.objects.filter(Q(revoked_at__lt=cutoff) | Q(expires_at__lt=cutoff))
    )


def _log(action: str, caller: Membership, key: ApiKey, org: Organization) -> None:
    scope = "the organization" if key.team_id is None else f"team {key.team_id}"
    ids = {"api_key_id": key.pk}
    if key.team_id is not None:
        ids["team_id"] = key.team_id
    members.log_change(
        action,
        caller.user_id,
        f"key {key.pk} ({key.prefix}) for {scope} as {key.role}",
        org,
        **ids,
    )


def usable_key(value: str, address: str) -> tuple[ApiKey, Organization]:
    """The usable key of this organization `value` is, and the organization, read
    now: a deleted one is not found, whatever the key. A well-formed value that is
    none counts as a failure of `address`; past the limit, the address gets 429
    before any lookup."""
    failures = f"badkey:{address}"
    limit = settings.PULSE_WRONG_KEY_LIMIT_PER_MINUTE
    decision = ratelimit.peek_or_in_process(failures, limit)
    if not decision.allowed:
        raise TooManyAttemptsError(decision.retry_after)
    # Before the key's row: no table of a deleted organization is read for a
    # request (docs/adr/0061).
    organization = lookup.serving(current_schema())
    if organization is None:
        raise OrganizationGone
    use_is_due = Q(last_used_at__isnull=True) | Q(
        last_used_at__lt=Now() - LAST_USED_EVERY
    )
    key = cast(
        "WithAnnotations[ApiKey, _UseIsDue] | None",
        ApiKey.objects.usable()
        .filter(key_hash=keys.hash_of(value))
        .annotate(use_is_due=ExpressionWrapper(use_is_due, BooleanField()))
        .first(),
    )
    if key is None:
        ratelimit.or_in_process(failures, limit)
        raise InvalidKey
    if key.use_is_due:
        ApiKey.objects.filter(pk=key.pk).filter(use_is_due).update(last_used_at=Now())
    return key, organization


def count_request(key: ApiKey, organization: Organization) -> None:
    """One request of `key`, whatever its answer: per key, then for its
    organization. A key over its own limit costs its organization nothing. Ids
    repeat across organizations, so the key's counter carries its organization's."""
    kind = Actor.of_key(key).key_kind
    assert kind is not None
    limits = limits_of(organization)
    _count(f"apikey:{organization.pk}:{key.pk}", KEY_RULES[kind].rate_limit, limits)
    _count(f"org:{organization.pk}", "organization_requests_per_minute", limits)


def _count(counter: str, name: LimitName, limits: Limits) -> None:
    decision = RateLimitThrottle.limiter(counter, getattr(limits, name))
    if not decision.allowed:
        raise TooManyAttemptsError(decision.retry_after, limit=name)
