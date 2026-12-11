"""Outgoing mail through the one SMTP relay the operator configures (docs/adr/0045)."""

import unicodedata
from email.utils import parseaddr

from django.core.exceptions import ValidationError
from django.core.validators import validate_email

# Control characters and the Unicode line and paragraph separators: any of them in a
# header could start a new one.
LINE_BREAKING = frozenset({"Cc", "Zl", "Zp"})


def breaks_lines(value: str) -> bool:
    return any(unicodedata.category(c) in LINE_BREAKING for c in value)


def sender_address(value: str) -> str | None:
    """The address in a sender (`Name <alerts@example.com>` or `alerts@example.com`),
    or None when the value is not exactly one valid address."""
    if breaks_lines(value):
        return None
    _, address = parseaddr(value, strict=True)
    try:
        validate_email(address)
    except ValidationError:
        return None
    return address
