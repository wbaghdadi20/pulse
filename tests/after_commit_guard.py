"""Work after a commit that raises is logged, not raised (orgs.tenancy.on_commit), so a
test would pass while it fails. This fixture fails such a test at teardown, unless the
test is marked `after_commit_may_fail`. A module of its own: tests/test_after_commit_guard.py
loads it in a pytest run without Django."""

import logging
from collections.abc import Iterator
from contextlib import contextmanager

import pytest

MARKER = "after_commit_may_fail"
# orgs.tenancy's logger and AFTER_COMMIT_FAILED, which this module cannot import
# without Django; tests/orgs/test_after_commit.py holds them equal.
LOGGER = "orgs.tenancy"
PREFIX = "after_commit_failed"


class _Failures(logging.Handler):
    def __init__(self) -> None:
        super().__init__(logging.ERROR)
        self.lines: list[str] = []

    def emit(self, record: logging.LogRecord) -> None:
        message = record.getMessage()
        if message.startswith(PREFIX):
            self.lines.append(message)


@contextmanager
def failures_logged() -> Iterator[list[str]]:
    """The failure lines logged in the block, as the guard sees them."""
    failures = _Failures()
    logger = logging.getLogger(LOGGER)
    logger.addHandler(failures)
    try:
        yield failures.lines
    finally:
        logger.removeHandler(failures)


@pytest.fixture(autouse=True)
def after_commit_guard(request: pytest.FixtureRequest) -> Iterator[None]:
    with failures_logged() as lines:
        yield
    if lines and request.node.get_closest_marker(MARKER) is None:
        pytest.fail(
            "work after a commit failed: "
            + "; ".join(lines)
            + f" (a test that means it is marked {MARKER})",
            pytrace=False,
        )
