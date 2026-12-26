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

from .models import Notification

# An attempt this long after the event says how late it is.
LATE_AFTER = timedelta(minutes=2)


@dataclass(frozen=True)
class Message:
    body: dict[str, Any]  # what the producer adds to a webhook's JSON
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
    note = f"Sent {int(late.total_seconds() // 60)} minutes after the event."
    return replace(
        message,
        line=f"{message.line} {note}" if message.line else note,
        text=f"{note}\n\n{message.text}" if message.text else note,
    )
