"""What the compat baseline must contain before this code ships
(.github/compat_needs.py, docs/adr/0057 "Two releases")."""

import runpy
import subprocess

from tests.test_project_files import ROOT

SCRIPT = runpy.run_path(str(ROOT / ".github" / "compat_needs.py"))


def test_every_needed_file_is_in_this_tree():
    for path in SCRIPT["NEEDED"]:
        assert (ROOT / path).is_file(), path


def test_a_baseline_without_the_readers_is_refused():
    (problem,) = SCRIPT["missing"](lambda path: False)

    assert problem.startswith(
        "monitors/migrations/0032_check_outcome_allows_invalid.py"
    )


def test_a_baseline_with_the_readers_passes():
    assert SCRIPT["missing"](lambda path: True) == []


def test_a_commit_is_read_from_git():
    head = subprocess.run(
        ["git", "rev-parse", "HEAD"],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()

    assert SCRIPT["main"](head) == 0
