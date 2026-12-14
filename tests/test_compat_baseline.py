"""The compat job's baseline: the last release this commit must stay compatible
with, and whether its version allows a breaking API change (.github/compat_baseline.py)."""

import runpy
from typing import Any

import pytest

from tests.test_project_files import ROOT

SCRIPT = runpy.run_path(str(ROOT / ".github" / "compat_baseline.py"))
SCHEMA = "openapi: 3.0.3\ninfo:\n  title: Pulse API\n  version: {}\npaths: {{}}\n"


def baseline(*tags: str, withdrawn: tuple[str, ...] = ()) -> Any:
    return SCRIPT["baseline"](list(tags), set(withdrawn))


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


def test_a_withdrawn_release_is_skipped_for_the_one_that_runs():
    """v0.3.0 was rolled back: production runs v0.2.0, which v0.4.0 must work with."""
    assert baseline("v0.2.0", "v0.3.0", withdrawn=("v0.3.0",)) == "v0.2.0"


def test_the_withdrawn_list_reads_one_tag_per_line(tmp_path):
    listed = tmp_path / "withdrawn_releases.txt"
    listed.write_text("# comment\n\nv0.3.0  # its migrations broke acme's checks\n")

    assert SCRIPT["withdrawn"](listed) == {"v0.3.0"}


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

    assert capsys.readouterr().out == "tag=\nbuild=false\nbreaking_allowed=false\n"
    assert step_summary.read_text() == (
        "No release since v0.2.0 to stay compatible with: nothing to compare.\n"
    )


def test_a_baseline_commit_given_is_built_from_source(monkeypatch, capsys):
    """The baseline at this commit's own version: no break allowed."""
    shown = (ROOT / "docs" / "openapi.yaml").read_text()
    monkeypatch.setenv("COMPAT_BASELINE", "0123abcd")
    monkeypatch.delenv("GITHUB_STEP_SUMMARY", raising=False)
    monkeypatch.setitem(SCRIPT["main"].__globals__, "_git", lambda *args: shown)

    assert SCRIPT["main"]() == 0

    assert capsys.readouterr().out == (
        "tag=0123abcd\nbuild=true\nbreaking_allowed=false\n"
    )


@pytest.mark.parametrize(
    "given", ["-o/tmp/x", "v0.2.0\nbuild=true", "main~1", "a b", "$(id)"]
)
def test_a_baseline_given_that_is_not_a_tag_or_commit_is_refused(
    given, monkeypatch, capsys
):
    monkeypatch.setenv("COMPAT_BASELINE", given)
    monkeypatch.setitem(SCRIPT["main"].__globals__, "_git", pytest.fail)

    assert SCRIPT["main"]() == 1

    captured = capsys.readouterr()
    assert captured.out == ""
    assert "is not a tag or a commit" in captured.err


@pytest.mark.parametrize("given", ["v0.2.0", "0123abcd", "feat/a.b_c-d"])
def test_a_tag_commit_or_branch_given_is_accepted(given):
    assert SCRIPT["GIVEN"].fullmatch(given)


def problem(tag: str | None, head: str, previous: str) -> Any:
    return SCRIPT["previous_release_problem"](tag, SCHEMA.format(head), previous)


def test_a_version_bump_must_name_the_baseline_as_the_release_before_it():
    assert problem("v0.3.0", "0.4.0", "0.2.0") == (
        "orgs/releases.py says PREVIOUS_RELEASE = '0.2.0', but this version is"
        " proven against v0.3.0: set it to '0.3.0'."
    )
    assert problem("v0.3.0", "0.4.0", "0.3.0") == ""


def test_between_releases_or_without_one_nothing_is_asked():
    assert problem("v0.3.0", "0.3.0", "0.2.0") == ""
    assert problem(None, "0.2.0", "0.1.0") == ""


def test_main_fails_a_bump_that_names_another_release(monkeypatch, capsys, tmp_path):
    releases = tmp_path / "releases.py"
    releases.write_text('PREVIOUS_RELEASE = "0.1.0"\n')
    monkeypatch.delenv("COMPAT_BASELINE", raising=False)
    monkeypatch.setitem(SCRIPT["main"].__globals__, "RELEASES", releases)
    shown = {("tag",): "v0.2.0\n"}
    monkeypatch.setitem(
        SCRIPT["main"].__globals__,
        "_git",
        lambda *args: shown.get(args[:1], SCHEMA.format("0.2.0")),
    )
    monkeypatch.setitem(SCRIPT["main"].__globals__, "SCHEMA", tmp_path / "openapi.yaml")
    (tmp_path / "openapi.yaml").write_text(SCHEMA.format("0.3.0"))

    assert SCRIPT["main"]() == 1

    assert "set it to '0.2.0'" in capsys.readouterr().err


def test_the_release_module_states_its_previous_release():
    found = SCRIPT["PREVIOUS"].search((ROOT / "orgs" / "releases.py").read_text())
    assert found is not None
