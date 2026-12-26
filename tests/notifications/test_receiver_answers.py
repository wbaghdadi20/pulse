"""What a delivery reads of its receiver's answer, against a real socket on loopback
(tests/loopback.py): a receiver sends a large body as fast as loopback goes, and the
attempt holds no more than a few bytes of it."""

import pytest

from core import outbound
from notifications.models import AttemptOutcome, Reason
from notifications.strategies import Outcome, post, slack_answer, webhook_answer
from tests import loopback

SENT = 64 * 1024 * 1024
BODIES = pytest.mark.parametrize(
    "body, headers",
    [
        (lambda: loopback.zeros(SENT), {}),
        (lambda: loopback.gzipped_zeros(SENT), {"Content-Encoding": "gzip"}),
    ],
    ids=["plain", "gzip"],
)
# Far below the limit a check reads up to: a delivery reads a few bytes at most.
MEMORY_BOUND = outbound.BODY_LIMIT


@pytest.fixture(autouse=True)
def loopback_receivers(settings, loopback_can_be_allowed) -> None:
    settings.PULSE_ALLOWED_PRIVATE_DESTINATION_HOSTS = ["127.0.0.1"]
    outbound.client()  # built before memory is measured: its TLS context is large


def posted(status, body, headers, answer) -> tuple[Outcome, int]:
    with loopback.streaming_server(status, body, headers) as url:
        with loopback.memory_peak() as peak:
            outcome = post(url, {}, b"{}", 5, answer)
    return outcome, peak[0]


@BODIES
@pytest.mark.parametrize("status", [200, 500])
def test_a_webhook_receivers_body_is_never_read(body, headers, status):
    outcome, peak = posted(status, body, headers, webhook_answer)

    assert peak < MEMORY_BOUND
    assert (outcome.status_code, outcome.error) == (
        status,
        "" if status == 200 else "500",
    )


@BODIES
def test_a_slack_refusal_is_read_for_a_word_and_no_further(body, headers):
    outcome, peak = posted(404, body, headers, slack_answer)

    assert peak < MEMORY_BOUND
    assert (outcome.result, outcome.reason, outcome.error) == (
        AttemptOutcome.REJECTED,
        Reason.SLACK_REJECTED,
        "404",
    )
