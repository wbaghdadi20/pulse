"""Work after a commit that raises is logged, not raised (orgs.tenancy.on_commit), so a
test would pass while it fails. This fixture fails such a test at teardown, unless the
test is marked `after_commit_may_fail`. A module of its own: tests/test_after_commit_guard.py
loads it in a pytest run without Django."""

import logging
from collections.abc import Iterator

import pytest

MARKER = "after_commit_may_fail"


class _Failures(logging.Handler):
    def __init__(self) -> None:
        super().__init__(logging.ERROR)
        self.lines: list[str] = []

    def emit(self, record: logging.LogRecord) -> None:
        message = record.getMessage()
        if message.startswith("after_commit_failed"):
            self.lines.append(message)


@pytest.fixture(autouse=True)
def after_commit_guard(request: pytest.FixtureRequest) -> Iterator[None]:
    failures = _Failures()
    logger = logging.getLogger("orgs.tenancy")
    logger.addHandler(failures)
    try:
        yield
    finally:
        logger.removeHandler(failures)
    if failures.lines and request.node.get_closest_marker(MARKER) is None:
        pytest.fail(
            "work after a commit failed: "
            + "; ".join(failures.lines)
            + f" (a test that means it is marked {MARKER})",
            pytrace=False,
        )
