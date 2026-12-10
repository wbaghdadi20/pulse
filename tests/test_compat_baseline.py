"""The compat job's baseline: the last release this commit must stay compatible
with, and whether its version allows a breaking API change (.github/compat_baseline.py)."""

import runpy
from typing import Any

import pytest

from tests.test_project_files import ROOT

SCRIPT = runpy.run_path(str(ROOT / ".github" / "compat_baseline.py"))
SCHEMA = "openapi: 3.0.3\ninfo:\n  title: Pulse API\n  version: {}\npaths: {{}}\n"


def baseline(*tags: str) -> Any:
    return SCRIPT["baseline"](list(tags))


def breaking_allowed(base: str, head: str) -> Any:
    return SCRIPT["breaking_allowed"](SCHEMA.format(base), SCHEMA.format(head))


def test_the_floor_leaves_v0_1_0_out():
    assert baseline("v0.1.0") is None
    assert baseline("v0.1.0", "v0.2.0") == "v0.2.0"


def test_a_pre_release_is_never_a_baseline():
    assert baseline("v0.2.0", "v0.3.0-rc.1") == "v0.2.0"


def test_versions_are_ordered_as_numbers():
    assert baseline("v0.9.0", "v0.10.0", "v0.2.5") == "v0.10.0"


def test_other_tags_are_ignored():
    assert baseline("latest", "release-1", "v1.0") is None


@pytest.mark.parametrize(
    ("base", "head", "allowed"),
    [
        ("0.2.0", "0.2.1", False),
        ("0.2.0", "0.3.0", True),
        ("0.2.3", "1.0.0", True),
        ("1.0.0", "1.1.0", False),
        ("1.4.0", "2.0.0", True),
        ("1.4.0", "2.0.0-rc.1", True),
    ],
)
def test_a_break_needs_a_new_minor_below_1_0_and_a_new_major_after(base, head, allowed):
    assert breaking_allowed(base, head) is allowed


def test_no_baseline_says_so():
    assert SCRIPT["summary"](None, False, SCHEMA.format("0.2.0")) == (
        "No release since v0.2.0 to stay compatible with: nothing to compare."
    )


def test_main_writes_the_outputs_and_the_step_summary(tmp_path, monkeypatch, capsys):
    step_summary = tmp_path / "summary.md"
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(step_summary))
    monkeypatch.setitem(SCRIPT["main"].__globals__, "_git", lambda *args: "v0.1.0\n")

    assert SCRIPT["main"]() == 0

    assert capsys.readouterr().out == "tag=\nbreaking_allowed=false\n"
    assert step_summary.read_text() == (
        "No release since v0.2.0 to stay compatible with: nothing to compare.\n"
    )
