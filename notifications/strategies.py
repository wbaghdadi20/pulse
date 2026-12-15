"""What each type of destination accepts, keeps sealed, shows and sends: one strategy
per type, so the services and the delivery machine never ask which type they hold.
Why strategies, and what is shown: docs/adr/0046; what each sends and which answers
are final: docs/adr/0054."""

import hashlib
import hmac
import json
import re
import socket
import uuid
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from email.utils import parseaddr, parsedate_to_datetime
from typing import Protocol

import httpx
from django.conf import settings
from django.core.exceptions import ValidationError
from django.core.validators import validate_email

from core import mail, outbound, ssrf
from core.errors import InvalidInputError

from . import secrets
from .messages import Message
from .models import AttemptOutcome, Destination, Reason

MAX_URL_LENGTH = 2048
MAX_ADDRESS_LENGTH = 254
INVALID_URL = "Enter a valid URL."
INVALID_ADDRESS = "Enter a valid email address."


SIGNATURE_HEADER = "X-Pulse-Signature"
# The webhook answers that retrying cannot change; every other one is retried.
WEBHOOK_REFUSALS = frozenset({400, 405, 410, 413, 415, 422})


@dataclass(frozen=True)
class DeliveryRef:
    """What a strategy knows of the delivery it sends."""

    public_id: uuid.UUID  # the delivery_id: `webhook-id`, a mail's Message-ID
    # The delivery of the same ordering key to this destination that came first.
    thread_of: uuid.UUID | None


@dataclass(frozen=True)
class Outcome:
    """One attempt's result. `error` is a code or a status, never a receiver's
    words, a URL, an address or a secret."""

    result: AttemptOutcome  # sent, rejected, error or blocked
    final: bool = False
    reason: Reason | None = None  # set when final
    status_code: int | None = None
    error: str = ""
    retry_after: timedelta | None = None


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

    def send(
        self,
        destination: Destination,
        credentials: Mapping[str, str] | None,
        message: Message,
        delivery: DeliveryRef,
        *,
        timeout: float,
    ) -> Outcome:
        """One attempt, every network step bounded by `timeout`. Raises only for a
        bug: every answer and every failure to get one is an Outcome."""
        ...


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

    def send(
        self,
        destination: Destination,
        credentials: Mapping[str, str] | None,
        message: Message,
        delivery: DeliveryRef,
        *,
        timeout: float,
    ) -> Outcome:
        assert credentials is not None
        body = json.dumps(message.body, sort_keys=True, separators=(",", ":")).encode()
        signature = hmac.new(credentials["secret"].encode(), body, "sha256").hexdigest()
        headers = {
            "Content-Type": "application/json",
            "webhook-id": str(delivery.public_id),
            SIGNATURE_HEADER: signature,
        }
        return post(credentials["url"], headers, body, timeout, webhook_answer)


def webhook_answer(response: httpx.Response) -> Outcome:
    """Only the status and Retry-After are read; the body never is."""
    code = response.status_code
    if 200 <= code < 300:
        return Outcome(AttemptOutcome.SENT, status_code=code)
    if 300 <= code < 400:
        return refused(code, Reason.REDIRECT_REFUSED)
    if code in WEBHOOK_REFUSALS:
        return refused(code, Reason.RECEIVER_REFUSED)
    return Outcome(
        AttemptOutcome.REJECTED,
        status_code=code,
        error=str(code),
        retry_after=retry_after(response.headers.get("Retry-After")),
    )


def refused(code: int, reason: Reason, error: str = "") -> Outcome:
    return Outcome(
        AttemptOutcome.REJECTED,
        final=True,
        reason=reason,
        status_code=code,
        error=error or str(code),
    )


def post(
    url: str,
    headers: Mapping[str, str],
    body: bytes,
    timeout: float,
    answer: Callable[[httpx.Response], Outcome],
) -> Outcome:
    """POST through the outbound client to the address judged now, the name looked up
    again on every attempt (DNS rebinding, docs/adr/0015)."""
    try:
        with outbound.judged_request(
            outbound.client(),
            "POST",
            url,
            allowed_private_hosts=frozenset(
                settings.PULSE_ALLOWED_PRIVATE_DESTINATION_HOSTS
            ),
            timeout=timeout,
            headers=headers,
            content=body,
        ) as response:
            return answer(response)
    except ssrf.BlockedAddress:
        return Outcome(
            AttemptOutcome.BLOCKED,
            final=True,
            reason=Reason.BLOCKED_ADDRESS,
            error="blocked_address",
        )
    except socket.gaierror:
        return unanswered("name_not_resolved")
    except httpx.TimeoutException:
        return unanswered("timeout")
    except httpx.ConnectError:
        return unanswered("connection_refused")
    except httpx.HTTPError, OSError:
        return unanswered("connection_error")


def unanswered(error: str) -> Outcome:
    return Outcome(AttemptOutcome.ERROR, error=error)


# A Retry-After in seconds is read up to this many digits (31,000 years); a longer
# one is ignored, before int() reads it. The machine waits an hour at most anyway.
RETRY_AFTER_DIGITS = 12


def retry_after(value: str | None, now: datetime | None = None) -> timedelta | None:
    """A Retry-After in seconds or as an HTTP date; None for anything else, zero, or
    a time already past."""
    if not value:
        return None
    value = value.strip()
    if value.isascii() and value.isdigit():
        if len(value) > RETRY_AFTER_DIGITS:
            return None
        wait = timedelta(seconds=int(value))
    else:
        try:
            when = parsedate_to_datetime(value)
        except TypeError, ValueError, IndexError, OverflowError:
            return None
        if when.tzinfo is None:
            return None
        wait = when - (now or datetime.now(UTC))
    return wait if wait > timedelta(0) else None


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

    def send(
        self,
        destination: Destination,
        credentials: Mapping[str, str] | None,
        message: Message,
        delivery: DeliveryRef,
        *,
        timeout: float,
    ) -> Outcome:
        raise NotImplementedError("Slack deliveries come with their own change")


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

    def send(
        self,
        destination: Destination,
        credentials: Mapping[str, str] | None,
        message: Message,
        delivery: DeliveryRef,
        *,
        timeout: float,
    ) -> Outcome:
        raise NotImplementedError("email deliveries come with their own change")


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
