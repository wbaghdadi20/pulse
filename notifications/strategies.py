"""What each type of destination accepts, keeps sealed, shows and sends: one strategy
per type, so the services and the delivery machine never ask which type they hold.
Why strategies, and what is shown: docs/adr/0046; what each sends and which answers
are final: docs/adr/0054."""

import json
import math
import re
import socket
import uuid
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from email.utils import parseaddr, parsedate_to_datetime
from enum import StrEnum
from typing import Protocol

import httpx
from django.conf import settings
from django.core.exceptions import ValidationError
from django.core.validators import validate_email

from core import lookups, mail, outbound, ssrf
from core.errors import InvalidInputError
from core.models import MailKind
from core.shown_urls import shown_url
from orgs.models import Organization

from . import secrets
from .messages import Message
from .models import AttemptOutcome, Destination, Reason
from .signing import signed_headers

MAX_URL_LENGTH = 2048
MAX_ADDRESS_LENGTH = 254
INVALID_URL = "Enter a valid URL."
INVALID_ADDRESS = "Enter a valid email address."


# Of the webhook's body: a change that breaks a receiver takes the next number.
BODY_VERSION = 1
# The webhook answers that retrying cannot change; every other one is retried.
WEBHOOK_REFUSALS = frozenset({400, 405, 410, 413, 415, 422})
# Slack's, for a webhook removed, revoked, archived or sent a bad payload.
SLACK_REFUSALS = frozenset({400, 403, 404, 410})
# Slack names its refusal in a short body, read up to this many bytes.
SLACK_WORD = re.compile(r"[a-z_]{1,64}")
SLACK_WORD_BYTES = 64


class SendError(StrEnum):
    """The codes a sender records as an attempt's `error`. What else it records there
    is the receiver's: a status, Slack's word, a relay's reply."""

    NAME_NOT_RESOLVED = "name_not_resolved"
    TIMEOUT = "timeout"
    CONNECTION_REFUSED = "connection_refused"
    CONNECTION_ERROR = "connection_error"
    BLOCKED_ADDRESS = "blocked_address"
    RELAY_UNAVAILABLE = "relay_unavailable"
    RELAY_REFUSED = "relay_refused"
    UNREADABLE_REPLY = "unreadable_reply"
    RECIPIENT_REFUSED = "recipient_refused"
    RECIPIENT_UNANSWERED = "recipient_unanswered"
    RATE_LIMITED = "rate_limited"
    MAIL_OFF = "mail_off"
    CANNOT_DECRYPT = "cannot_decrypt"
    SEND_FAILED = "send_failed"


# The failures no organization can produce, which /ready/pipeline counts (docs/adr/0058):
# no answer from the network (webhook, Slack), and the operator's relay down or refusing
# before it has the recipient.
NOT_REACHED = (
    SendError.NAME_NOT_RESOLVED,
    SendError.TIMEOUT,
    SendError.CONNECTION_REFUSED,
    SendError.CONNECTION_ERROR,
)
RELAY_DOWN = (
    SendError.RELAY_UNAVAILABLE,
    SendError.UNREADABLE_REPLY,
    SendError.RELAY_REFUSED,
)


class ConfirmedBy(StrEnum):
    """Who said yes to a sent attempt: the receiver itself, or only a mail relay that
    took the message on (a mailbox's own answer is never known)."""

    RECEIVER = "receiver"
    RELAY = "relay"


@dataclass(frozen=True)
class DeliveryRef:
    """What a strategy knows of the attempt it makes and of its delivery."""

    delivery_id: uuid.UUID  # `webhook-id`, a mail's Message-ID
    event_id: uuid.UUID
    event: str  # the notification's kind
    occurred_at: datetime
    attempt: int  # its number, from 1
    now: datetime  # the attempt's time, on the database's clock
    # The delivery of the same ordering key to this destination that came first.
    thread_of: uuid.UUID | None
    # Whose it is: mail is counted against its limits.
    organization: Organization


@dataclass(frozen=True)
class Outcome:
    """One attempt's result. `error` is a code or a status, never a URL, an address
    or a secret; a receiver's words only for `email_rejected`: the relay's reply,
    every address in it replaced (core.mail.shown)."""

    result: AttemptOutcome  # sent, rejected, error or blocked
    final: bool = False
    reason: Reason | None = None  # set when final
    status_code: int | None = None
    error: str = ""
    retry_after: timedelta | None = None
    # Pulse's own mail limits stopped it before the relay: how long until it may go.
    held_back: timedelta | None = None
    # Retried in every case: never the delivery's last try.
    never_last: bool = False


@dataclass(frozen=True)
class Checked:
    config: dict[str, str]  # what may be shown
    credentials: dict[str, str] | None  # sealed; None for a type without any
    secret: str | None  # shown once, in the answer that made it


class Strategy(Protocol):
    fields: frozenset[str]
    confirmed_by: ConfirmedBy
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


class Webhook:
    fields = frozenset({"url"})
    confirmed_by = ConfirmedBy.RECEIVER
    keeps_previous = True

    def validate(
        self, data: Mapping[str, str], previous: Mapping[str, str] | None
    ) -> Checked:
        url = data["url"]
        _judged(url)
        secret = secrets.generate() if previous is None else previous["secret"]
        made = secret if previous is None else None
        return Checked(
            config={"url": shown_url(url)},
            credentials={"url": url, "secret": secret},
            secret=made,
        )

    def shown(self, config: Mapping[str, str]) -> dict[str, str]:
        return {"url": config["url"]}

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
        body = webhook_body(message, delivery)
        headers = {
            "Content-Type": "application/json",
            **signed_headers(
                secrets.signing_secrets(destination, credentials, delivery.now),
                str(delivery.delivery_id),
                body,
                delivery.now,
            ),
        }
        return post(credentials["url"], headers, body, timeout, webhook_answer)


def webhook_body(message: Message, delivery: DeliveryRef) -> bytes:
    """The producer's fields under Pulse's own, which win on a name both have."""
    own = {
        "version": BODY_VERSION,
        "event_id": str(delivery.event_id),
        "event": delivery.event,
        "organization_id": str(delivery.organization.public_id),
        "organization": delivery.organization.slug,
        "occurred_at": delivery.occurred_at.isoformat(),
        "delivery_id": str(delivery.delivery_id),
        "attempt": delivery.attempt,
    }
    return json.dumps(
        message.body | own, sort_keys=True, separators=(",", ":")
    ).encode()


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
            user_agent=outbound.UserAgent.WEBHOOK,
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
            error=SendError.BLOCKED_ADDRESS,
        )
    except socket.gaierror, httpx.InvalidURL:
        return unanswered(SendError.NAME_NOT_RESOLVED)
    except httpx.TimeoutException:
        return unanswered(SendError.TIMEOUT)
    except httpx.ConnectError:
        return unanswered(SendError.CONNECTION_REFUSED)
    except httpx.HTTPError, OSError:
        return unanswered(SendError.CONNECTION_ERROR)


def unanswered(error: SendError) -> Outcome:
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
    confirmed_by = ConfirmedBy.RECEIVER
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
            config={"url": f"{base}{team}/{channel}/…"},
            credentials={"url": url},
            secret=None,
        )

    def shown(self, config: Mapping[str, str]) -> dict[str, str]:
        return {"url": config["url"]}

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
        body = json.dumps({"text": slack_escaped(message.line)}).encode()
        headers = {"Content-Type": "application/json"}
        return post(credentials["url"], headers, body, timeout, slack_answer)


# Slack makes a link of a bare URL or domain by itself, and reads the full-width and
# ideographic full stops as dots. Look-alikes no link has: a one-dot leader for each
# of them inside a word, a ratio sign for the colon of `://`.
INNER_DOT = re.compile(r"(?<=\S)[.\uff0e\u3002\uff61](?=\S)")


def slack_escaped(line: str) -> str:
    """Slack's three control characters, so no text mentions anyone or hides a link;
    and no URL or domain Slack would link."""
    line = line.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
    return INNER_DOT.sub("\u2024", line.replace("://", "\u2236//"))


def slack_answer(response: httpx.Response) -> Outcome:
    code = response.status_code
    if 200 <= code < 300:
        return Outcome(AttemptOutcome.SENT, status_code=code)
    if 300 <= code < 400:
        return refused(code, Reason.REDIRECT_REFUSED)
    if code in SLACK_REFUSALS:
        return refused(code, Reason.SLACK_REJECTED, slack_word(response))
    return Outcome(
        AttemptOutcome.REJECTED,
        status_code=code,
        error=str(code),
        retry_after=retry_after(response.headers.get("Retry-After")),
    )


def slack_word(response: httpx.Response) -> str:
    """Slack's word for a refusal (`no_service`), or "" for any other body."""
    body = outbound.read_within(response, math.inf, limit=SLACK_WORD_BYTES)
    if body.cut:
        return ""
    word = body.content.decode("ascii", errors="replace").strip()
    return word if SLACK_WORD.fullmatch(word) else ""


class Email:
    fields = frozenset({"to"})
    confirmed_by = ConfirmedBy.RELAY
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
        headers = {"Auto-Submitted": "auto-generated"}
        if delivery.thread_of is not None:
            first = mail.message_id_of(delivery.thread_of)
            headers |= {"In-Reply-To": first, "References": first}
        try:
            sent = mail.send(
                destination.config["to"],
                message.subject,
                message.text,
                kind=MailKind.ALERT,
                organization=delivery.organization,
                headers=headers,
                message_id=delivery.delivery_id,
                timeout=email_read_timeout_s(timeout),
            )
        except mail.MailRefused as exc:
            if not 200 <= exc.code <= 599:  # smtplib's -1: a reply with no code
                return unanswered(
                    SendError.RECIPIENT_UNANSWERED
                    if exc.at_recipient
                    else SendError.UNREADABLE_REPLY
                )
            if exc.permanent:
                return refused(
                    exc.code, Reason.EMAIL_REJECTED, f"{exc.code} {exc.text}"[:255]
                )
            return Outcome(
                AttemptOutcome.REJECTED,
                status_code=exc.code,
                error=SendError.RECIPIENT_REFUSED
                if exc.at_recipient
                else SendError.RELAY_REFUSED,
            )
        except mail.MailRateLimited as exc:
            return Outcome(
                AttemptOutcome.ERROR,
                error=SendError.RATE_LIMITED,
                held_back=exc.retry_after,
            )
        except mail.MailLimitsBusy:
            return Outcome(
                AttemptOutcome.ERROR, error=SendError.RELAY_UNAVAILABLE, never_last=True
            )
        except mail.MailUnavailable as exc:
            return unanswered(
                SendError.RECIPIENT_UNANSWERED
                if exc.at_recipient
                else SendError.RELAY_UNAVAILABLE
            )
        except mail.MailOff:
            return unanswered(SendError.MAIL_OFF)
        return Outcome(AttemptOutcome.SENT, status_code=sent.reply_code)


def email_read_timeout_s(timeout: float) -> float:
    """Each SMTP read waits up to the delivery timeout, and never longer than any
    other mail's (core.mail.MAIL_TIMEOUT_S)."""
    return min(timeout, mail.MAIL_TIMEOUT_S)


STRATEGIES: dict[str, Strategy] = {
    "webhook": Webhook(),
    "slack": Slack(),
    "email": Email(),
}


def _judged(url: str) -> None:
    """The URL rules webhooks and Slack share, in an order where no message repeats
    the URL, ending with the address guard checks use (core/ssrf.py)."""
    if len(url) > MAX_URL_LENGTH:
        raise InvalidInputError(
            f"Ensure this field has no more than {MAX_URL_LENGTH} characters.", "url"
        )
    try:
        parsed = ssrf.parsed(url)
    except httpx.InvalidURL:
        raise InvalidInputError(INVALID_URL, "url") from None
    if parsed.scheme not in ("http", "https") or not parsed.host or parsed.userinfo:
        raise InvalidInputError(INVALID_URL, "url")
    try:
        lookups.judge(
            url,
            allowed_private_hosts=frozenset(
                settings.PULSE_ALLOWED_PRIVATE_DESTINATION_HOSTS
            ),
            caller="owners-and-admins",
        )
    except ssrf.BlockedAddress:
        raise InvalidInputError("This address cannot receive alerts.", "url") from None
    except httpx.InvalidURL:
        raise InvalidInputError(INVALID_URL, "url") from None
    except TimeoutError:
        raise InvalidInputError(lookups.NO_ANSWER, "url") from None
    except OSError:
        raise InvalidInputError("This host does not resolve.", "url") from None
