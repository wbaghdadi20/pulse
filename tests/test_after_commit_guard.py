"""The guard of tests/after_commit_guard.py, in a pytest run of its own."""

import os
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent

pytest_plugins = ["pytester"]

TESTS = """
import logging

import pytest

log = logging.getLogger("orgs.tenancy")


def test_unmarked():
    log.error("after_commit_failed: work Boom")


@pytest.mark.after_commit_may_fail
def test_marked():
    log.error("after_commit_failed: work Boom")


def test_another_error_line():
    log.error("something else")
"""


def test_a_test_whose_work_after_a_commit_failed_fails_unless_marked(
    pytester, monkeypatch
):
    monkeypatch.setenv(
        "PYTHONPATH", f"{ROOT}{os.pathsep}{os.environ.get('PYTHONPATH', '')}"
    )
    pytester.makeconftest(
        "from tests.after_commit_guard import after_commit_guard  # noqa: F401\n"
    )
    pytester.makepyfile(test_guarded=TESTS)

    result = pytester.runpytest_subprocess(
        "-p", "no:django", "-p", "no:xdist", "-p", "no:cacheprovider", "-W", "ignore"
    )

    result.assert_outcomes(passed=3, errors=1)
    result.stdout.fnmatch_lines(
        ["*ERROR at teardown of test_unmarked*", "*after_commit_failed: work Boom*"]
    )
