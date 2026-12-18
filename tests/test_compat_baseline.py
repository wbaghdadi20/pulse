"""The compat job's baseline: the last release this commit must stay compatible
with, and whether its version allows a breaking API change (.github/compat_baseline.py)."""

import runpy
import subprocess
from pathlib import Path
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
    assert SCRIPT["summary"](None, "") == (
        "No release since v0.2.0 to stay compatible with: nothing to compare."
    )


@pytest.mark.parametrize(
    "message",
    [
        "feat!: the invite answer no longer says who is a member",
        "fix(api)!: a monitor's interval is in seconds",
        "feat: one answer for every invite\n\nBREAKING CHANGE: clients read `status`.",
        "refactor: tokens\n\nWhy.\n\nBREAKING-CHANGE: set PULSE_SECRETS_KEY first.\n",
    ],
)
def test_a_commit_is_marked_breaking_by_its_bang_or_its_footer(message):
    assert SCRIPT["marked_breaking"](message) is True


@pytest.mark.parametrize(
    "message",
    [
        "feat: breaking the invite answer into two",
        "fix: what BREAKING CHANGE: meant in the notes",
        "docs: x\n\nThis is no BREAKING CHANGE: it only reads.",
        "feat: x\n\nbreaking change: lower case is not the footer",
        # Conventional Commits needs ": " after the mark and a non-empty scope.
        "feat!:no space",
        "feat()!: an empty scope",
        "fixup! feat!: x",
        'Revert "feat!: drop `role`"\n\nThis reverts commit abc1234.',
    ],
)
def test_the_word_without_the_mark_is_not_a_mark(message):
    assert SCRIPT["marked_breaking"](message) is False


def test_the_first_marked_commit_is_named_by_its_sha_and_subject():
    log = (
        "1111111 docs: notes\n\x00\n"
        "2222222 feat(api)!: drop `role`\n\nBody.\n\x00\n"
        "3333333 fix!: another\n\x00\n"
    )

    assert SCRIPT["first_marked"](log) == "2222222 feat(api)!: drop `role`"
    assert SCRIPT["first_marked"]("1111111 docs: notes\n\x00\n") is None
    assert SCRIPT["first_marked"]("") is None


def fake_git(monkeypatch, base: str, log: str) -> None:
    """`git show <tag>:docs/openapi.yaml` gives a schema at `base`; `git log`, `log`."""
    answers = {"show": SCHEMA.format(base), "log": log}
    monkeypatch.setitem(
        SCRIPT["main"].__globals__, "_git", lambda *args: answers[args[0]]
    )


@pytest.fixture
def head(tmp_path, monkeypatch):
    """This commit's schema, written per test, compared with v0.3.0."""
    monkeypatch.setenv("COMPAT_BASELINE", "v0.3.0")
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(tmp_path / "summary.md"))
    schema = tmp_path / "openapi.yaml"
    monkeypatch.setitem(SCRIPT["main"].__globals__, "SCHEMA", schema)
    return schema


def test_main_allows_a_break_marked_since_the_baseline(
    head, tmp_path, monkeypatch, capsys
):
    head.write_text(SCHEMA.format("0.3.0"))
    fake_git(monkeypatch, "0.3.0", "abc1234 feat!: drop `role`\n\x00\n")

    assert SCRIPT["main"]() == 0

    captured = capsys.readouterr()
    assert captured.out == "tag=v0.3.0\nbuild=false\nbreaking_allowed=true\n"
    sentence = (
        "Compared with v0.3.0. Breaking changes allowed: abc1234 feat!: drop `role`"
        " is marked breaking.\n"
    )
    assert captured.err == sentence
    assert (tmp_path / "summary.md").read_text() == sentence


def test_main_fails_a_break_neither_marked_nor_on_a_new_line(head, monkeypatch, capsys):
    head.write_text(SCHEMA.format("0.3.0"))
    fake_git(monkeypatch, "0.3.0", "abc1234 feat: breaking `role`\n\x00\n")

    assert SCRIPT["main"]() == 0

    captured = capsys.readouterr()
    assert captured.out == "tag=v0.3.0\nbuild=false\nbreaking_allowed=false\n"
    assert captured.err == "Compared with v0.3.0: a breaking API change fails.\n"


def test_main_names_the_new_line_before_any_mark(head, monkeypatch, capsys):
    head.write_text(SCHEMA.format("0.4.0"))
    fake_git(monkeypatch, "0.3.0", "abc1234 feat!: drop `role`\n\x00\n")

    assert SCRIPT["main"]() == 0

    assert capsys.readouterr().err == (
        "Compared with v0.3.0. Breaking changes allowed: 0.4.0 is a new major"
        " (a new minor below 1.0).\n"
    )


@pytest.mark.parametrize(
    ("base", "version"), [("0.3.0", "0.3.1"), ("1.2.0", "1.2.1"), ("1.2.0", "1.3.0")]
)
def test_once_the_version_moved_only_a_new_line_allows_a_break(
    monkeypatch, base, version
):
    """The mark stands for the next number only while the version is the baseline's."""
    fake_git(monkeypatch, base, "abc1234 feat!: drop `role`\n\x00\n")

    assert SCRIPT["why_breaking_allowed"](f"v{base}", SCHEMA.format(version)) == ""


def git(repository: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-c", "user.name=ci", "-c", "user.email=ci@example.com", *args],
        cwd=repository,
        check=True,
        capture_output=True,
        text=True,
    ).stdout


def test_main_reads_the_marks_from_git_since_the_tag(tmp_path, monkeypatch, capsys):
    """A real repository: the marked commit before the tag does not count, the one
    after it does, and its footer is in the body, under a blank line."""
    (tmp_path / "docs").mkdir()
    schema = tmp_path / "docs" / "openapi.yaml"
    schema.write_text(SCHEMA.format("0.3.0"))
    git(tmp_path, "init", "--quiet")
    git(tmp_path, "add", ".")
    git(tmp_path, "commit", "--quiet", "-m", "feat!: before the release")
    git(tmp_path, "tag", "-a", "v0.3.0", "-m", "v0.3.0")
    git(tmp_path, "commit", "--quiet", "--allow-empty", "-m", "fix: a typo")
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("COMPAT_BASELINE", raising=False)
    monkeypatch.delenv("GITHUB_STEP_SUMMARY", raising=False)
    monkeypatch.setitem(SCRIPT["main"].__globals__, "SCHEMA", schema)

    assert SCRIPT["main"]() == 0
    assert capsys.readouterr().out.endswith("breaking_allowed=false\n")

    git(
        tmp_path,
        "commit",
        "--quiet",
        "--allow-empty",
        "-m",
        "feat: one invite answer",
        "-m",
        "BREAKING CHANGE: clients read `status`.",
    )
    sha = git(tmp_path, "rev-parse", "--short", "HEAD").strip()

    assert SCRIPT["main"]() == 0
    captured = capsys.readouterr()
    assert captured.out == "tag=v0.3.0\nbuild=false\nbreaking_allowed=true\n"
    assert f"{sha} feat: one invite answer is marked breaking" in captured.err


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
    answers = {"show": shown, "log": "0123abcd docs: notes\n\x00\n"}
    monkeypatch.setitem(
        SCRIPT["main"].__globals__, "_git", lambda *args: answers[args[0]]
    )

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
