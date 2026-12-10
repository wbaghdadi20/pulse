"""API keys: making, listing and revoking them, and the key a request is made with.
No HTTP in here."""

from datetime import timedelta

from django.conf import settings
from django.db.models import Q
from django.db.models.functions import Now

from core import ratelimit
from core.errors import TooManyAttemptsError
from orgs import lookup
from orgs.models import Organization
from orgs.tenancy import current_schema

from . import keys
from .errors import InvalidKey
from .models import ApiKey

# last_used_at is written at most this often, so a busy key costs one write a minute.
LAST_USED_EVERY = timedelta(seconds=60)


def usable_key(value: str, address: str) -> tuple[ApiKey, Organization]:
    """The usable key of this organization `value` is, and the organization, read
    now. A well-formed value that is none counts as a failure of `address`; past
    the limit, the address gets 429 before any lookup."""
    failures = f"badkey:{address}"
    limit = settings.PULSE_WRONG_KEY_LIMIT_PER_MINUTE
    decision = ratelimit.peek(failures, limit)
    if not decision.allowed:
        raise TooManyAttemptsError(decision.retry_after)
    key = ApiKey.objects.usable().filter(key_hash=keys.hash_of(value)).first()
    if key is None:
        ratelimit.fixed_window(failures, limit)
        raise InvalidKey
    organization = lookup.serving(current_schema())
    if organization is None:
        raise InvalidKey
    ApiKey.objects.filter(pk=key.pk).filter(
        Q(last_used_at__isnull=True) | Q(last_used_at__lt=Now() - LAST_USED_EVERY)
    ).update(last_used_at=Now())
    return key, organization
