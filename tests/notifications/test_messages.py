"""What a notification says (notifications/messages.py): a producer's renderer, or
its payload, marked when it is sent late."""

from datetime import UTC, datetime, timedelta

import pytest

from notifications import messages
from notifications.messages import Message
from notifications.models import Notification

AT = datetime(2026, 12, 14, 10, 0, tzinfo=UTC)


def note(kind: str = "report.ready") -> Notification:
    return Notification(
        kind=kind,
        payload={"body": {"r": 1}, "line": "Ready.", "subject": "S", "text": "T"},
        occurred_at=AT,
    )


@pytest.fixture
def renderers(monkeypatch):
    monkeypatch.setattr(messages, "RENDERERS", {})


def test_a_kind_without_a_renderer_says_its_payload(renderers):
    assert messages.render(note(), AT) == Message(
        body={"r": 1}, line="Ready.", subject="S", text="T"
    )


def test_a_registered_renderer_reads_the_notification_and_the_time(renderers):
    seen = []

    def render(notification, now):
        seen.append((notification.kind, now))
        return Message(body={}, line="own", subject="", text="")

    messages.register("incident.opened", render)

    assert messages.render(note("incident.opened"), AT).line == "own"
    assert seen == [("incident.opened", AT)]


def test_a_kind_is_registered_once(renderers):
    messages.register("incident.opened", messages.from_payload)

    with pytest.raises(ValueError, match="incident.opened"):
        messages.register("incident.opened", messages.from_payload)


@pytest.mark.parametrize("late", [timedelta(0), timedelta(minutes=2)])
def test_within_two_minutes_nothing_is_added(renderers, late):
    assert messages.render(note(), AT + late).line == "Ready."


def test_later_the_line_and_the_text_say_how_late_and_the_body_does_not(renderers):
    message = messages.render(note(), AT + timedelta(minutes=7, seconds=30))

    assert message.line == "Ready. Sent 7 minutes after the event."
    assert message.text == "Sent 7 minutes after the event.\n\nT"
    assert message.body == {"r": 1}
