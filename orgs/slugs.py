"""Organization slugs: an organization's name in its URLs (/t/<slug>/), checked before
it is looked up. It names nothing in the database (docs/adr/0033)."""

import re

from django.core.exceptions import ValidationError

MIN_LENGTH = 3
MAX_LENGTH = 40
PATTERN = re.compile(r"[a-z][a-z0-9]*(?:-[a-z0-9]+)*")
# The public tenant's row has this slug. The rest would pass for Pulse.
RESERVED = frozenset({"public", "admin", "api", "pulse", "status", "www"})


def problem(slug: str) -> str | None:
    """What is wrong with this slug, or None if it can be used."""
    if not MIN_LENGTH <= len(slug) <= MAX_LENGTH:
        return f"Between {MIN_LENGTH} and {MAX_LENGTH} characters."
    if not PATTERN.fullmatch(slug):
        return "Lowercase letters, digits and single hyphens, starting with a letter."
    if slug in RESERVED:
        return "This slug is reserved."
    return None


def validate_slug(value: str) -> None:
    """The same rules as a Django validator, for the model field and the serializer."""
    message = problem(value)
    if message is not None:
        raise ValidationError(message, code="invalid_slug")
