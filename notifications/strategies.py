"""What each type of destination accepts, keeps sealed and shows: one strategy per
type, so the services never ask which type they hold. Sending is added by the
delivery that uses them. Why strategies, and what is shown: docs/adr/0046."""

import hashlib
import re
from collections.abc import Mapping
from dataclasses import dataclass
from email.utils import parseaddr
from typing import Protocol

import httpx
from django.conf import settings
from django.core.exceptions import ValidationError
from django.core.validators import validate_email

from core import mail, ssrf
from core.errors import InvalidInputError

from . import secrets

MAX_URL_LENGTH = 2048
MAX_ADDRESS_LENGTH = 254
INVALID_URL = "Enter a valid URL."
INVALID_ADDRESS = "Enter a valid email address."


@dataclass(frozen=True)
class Checked:
    config: dict[str, str]  # what may be shown
    credentials: dict[str, str] | None  # sealed; None for a type without any
    secret: str | None  # shown once, in the answer that made it


class Strategy(Protocol):
    fields: frozenset[str]
    # Whether a change keeps part of the old credentials (a webhook's secret), so
    # they must be opened first.
    keeps_previous: bool

    def validate(
        self, data: Mapping[str, str], previous: Mapping[str, str] | None
    ) -> Checked:
        """`previous` is the destination's credentials, opened, on a change; None on
        create. Raises InvalidInputError naming the field."""
        ...

    def shown(self, config: Mapping[str, str]) -> dict[str, str]: ...


def fingerprint(url: str) -> str:
    """Tells two URLs apart without showing either."""
    return hashlib.sha256(url.encode()).hexdigest()[:8]


class Webhook:
    fields = frozenset({"url"})
    keeps_previous = True

    def validate(
        self, data: Mapping[str, str], previous: Mapping[str, str] | None
    ) -> Checked:
        url = data["url"]
        parsed = _judged(url)
        secret = secrets.generate() if previous is None else previous["secret"]
        made = secret if previous is None else None
        return Checked(
            config={"url": f"{_origin(parsed)}/…", "url_fingerprint": fingerprint(url)},
            credentials={"url": url, "secret": secret},
            secret=made,
        )

    def shown(self, config: Mapping[str, str]) -> dict[str, str]:
        return {"url": config["url"], "url_fingerprint": config["url_fingerprint"]}


class Slack:
    fields = frozenset({"url"})
    keeps_previous = False

    def validate(
        self, data: Mapping[str, str], previous: Mapping[str, str] | None
    ) -> Checked:
        url = data["url"]
        base = settings.PULSE_SLACK_WEBHOOK_BASE
        found = re.fullmatch(
            rf"{re.escape(base)}([A-Za-z0-9]+)/([A-Za-z0-9]+)/[A-Za-z0-9]+", url
        )
        if found is None:
            raise InvalidInputError("This is not a Slack incoming webhook URL.", "url")
        _judged(url)
        team, channel = found.groups()
        return Checked(
            config={
                "url": f"{base}{team}/{channel}/…",
                "url_fingerprint": fingerprint(url),
            },
            credentials={"url": url},
            secret=None,
        )

    def shown(self, config: Mapping[str, str]) -> dict[str, str]:
        return {"url": config["url"], "url_fingerprint": config["url_fingerprint"]}


class Email:
    fields = frozenset({"to"})
    keeps_previous = False

    def validate(
        self, data: Mapping[str, str], previous: Mapping[str, str] | None
    ) -> Checked:
        try:
            mail.require_mail_on()
        except mail.MailOff:
            raise InvalidInputError(
                "Email is not set up on this Pulse.", "type"
            ) from None
        to = data["to"]
        if (
            len(to) > MAX_ADDRESS_LENGTH
            or mail.breaks_lines(to)
            or parseaddr(to) != ("", to)
        ):
            raise InvalidInputError(INVALID_ADDRESS, "to")
        try:
            validate_email(to)
        except ValidationError:
            raise InvalidInputError(INVALID_ADDRESS, "to") from None
        local, _, domain = to.rpartition("@")
        return Checked(
            config={"to": f"{local}@{domain.lower()}"}, credentials=None, secret=None
        )

    def shown(self, config: Mapping[str, str]) -> dict[str, str]:
        return {"to": config["to"]}


STRATEGIES: dict[str, Strategy] = {
    "webhook": Webhook(),
    "slack": Slack(),
    "email": Email(),
}


def _judged(url: str) -> httpx.URL:
    """The URL rules webhooks and Slack share, in an order where no message repeats
    the URL, ending with the address guard checks use (core/ssrf.py)."""
    if len(url) > MAX_URL_LENGTH:
        raise InvalidInputError(
            f"Ensure this field has no more than {MAX_URL_LENGTH} characters.", "url"
        )
    try:
        parsed = httpx.URL(url)
    except httpx.InvalidURL:
        raise InvalidInputError(INVALID_URL, "url") from None
    if parsed.scheme not in ("http", "https") or not parsed.host or parsed.userinfo:
        raise InvalidInputError(INVALID_URL, "url")
    try:
        ssrf.safe_address(
            url,
            allowed_private_hosts=frozenset(
                settings.PULSE_ALLOWED_PRIVATE_DESTINATION_HOSTS
            ),
        )
    except ssrf.BlockedAddress:
        raise InvalidInputError("This address cannot receive alerts.", "url") from None
    except httpx.InvalidURL:
        raise InvalidInputError(INVALID_URL, "url") from None
    except OSError:
        raise InvalidInputError("This host does not resolve.", "url") from None
    return parsed


def _origin(url: httpx.URL) -> str:
    host = url.raw_host.decode("ascii")
    if ":" in host:
        host = f"[{host}]"
    port = "" if url.port is None else f":{url.port}"
    return f"{url.scheme}://{host}{port}"
