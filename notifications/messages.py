"""What a notification says, built again before each attempt.

The app that produces a kind of notification registers a renderer for it at start,
so the wording can read the current state of what it announces (an incident that
has ended since) while notifications imports nothing of that app. A kind without a
renderer says what its payload holds. Why: docs/adr/0054.
"""

from collections.abc import Callable
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from typing import Any

from core.mail import one_line

from .models import WAITING, Delivery, DeliveryStatus, Notification, Scope

# An attempt this long after the event says how late it is.
LATE_AFTER = timedelta(minutes=2)


@dataclass(frozen=True)
class Message:
    body: dict[str, Any]  # a webhook's JSON
    line: str  # Slack's message, and a mail's first line
    subject: str
    text: str  # a mail's body


Renderer = Callable[[Notification, datetime], Message]
RENDERERS: dict[str, Renderer] = {}


def register(kind: str, renderer: Renderer) -> None:
    if kind in RENDERERS:
        raise ValueError(f"a renderer for {kind!r} is registered already")
    RENDERERS[kind] = renderer


def render(notification: Notification, now: datetime) -> Message:
    """`now` is the attempt's time on the database clock."""
    renderer = RENDERERS.get(notification.kind, from_payload)
    return marked_late(renderer(notification, now), notification.occurred_at, now)


def from_payload(notification: Notification, now: datetime) -> Message:
    payload = notification.payload
    return Message(
        body=payload.get("body", {}),
        line=payload.get("line", ""),
        subject=payload.get("subject", ""),
        text=payload.get("text", ""),
    )


def marked_late(message: Message, occurred_at: datetime, now: datetime) -> Message:
    """The line and the text say how late they are; a webhook's body is left as it
    is (its receiver reads the event's own times)."""
    late = now - occurred_at
    if late <= LATE_AFTER:
        return message
    return _noted(
        message, f"Sent {int(late.total_seconds() // 60)} minutes after the event."
    )


def for_delivery(message: Message, delivery: Delivery) -> Message:
    """A webhook's body says whether it is told as a fallback. The words of an opening
    say so too, with who failed; those of an ending do not repeat it."""
    message = replace(message, body=message.body | {"fallback": delivery.fallback})
    if not delivery.fallback or delivery.notification.closes:
        return message
    return _noted(message, _who_failed(delivery))


def _who_failed(fallback: Delivery) -> str:
    """The first of the others that were tried, or ended untried, and are not told
    yet, by its name, with a code; and how many more. Never where it points, and
    nothing of somebody's own destination."""
    failed = list(
        Delivery.objects.filter(notification=fallback.notification_id, fallback=False)
        .exclude(destination__scope=Scope.PERSONAL)
        .exclude(status=DeliveryStatus.SENT)
        .exclude(status__in=WAITING, attempts=0)
        .order_by("pk")
        .values_list("destination__name", "reason", "last_error")
    )
    if not failed:
        return "Sent to a fallback destination."
    # While it is still tried it has no reason; its last error is then a code.
    name, reason, last_error = failed[0]
    code = reason or last_error or "no_answer_yet"
    more = f", and {len(failed) - 1} more" if len(failed) > 1 else ""
    return f"Fallback: {one_line(name)} failed ({code}){more}."


def _noted(message: Message, note: str) -> Message:
    return replace(
        message,
        line=f"{message.line} {note}" if message.line else note,
        text=f"{note}\n\n{message.text}" if message.text else note,
    )
