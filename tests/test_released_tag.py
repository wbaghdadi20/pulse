"""The release the weekly scan checks: the newest one production can run, the tag on
HEAD itself included (.github/released_tag.py, docs/adr/0053)."""

import runpy
from typing import Any

import pytest

from tests.test_project_files import ROOT

SCRIPT = runpy.run_path(str(ROOT / ".github" / "released_tag.py"))


def run(monkeypatch: pytest.MonkeyPatch, tags: str, withdrawn: str = "") -> Any:
    calls: list[tuple[str, ...]] = []

    def git(*args: str) -> str:
        calls.append(args)
        return tags

    monkeypatch.setitem(SCRIPT["main"].__globals__, "_git", git)
    monkeypatch.setitem(
        SCRIPT["main"].__globals__, "withdrawn_tags", lambda: set(withdrawn.split())
    )
    return SCRIPT["main"](), calls


def test_the_release_on_heads_own_commit_is_the_one_scanned(monkeypatch, capsys):
    code, calls = run(monkeypatch, "v0.2.0\nv0.3.0\n")

    assert code == 0
    assert capsys.readouterr().out == "tag=v0.3.0\nbackup=true\n"
    (args,) = calls
    assert args == ("tag", "--merged", "HEAD", "--list", "v*")


def test_a_release_before_pulse_backup_was_published_says_so(monkeypatch, capsys):
    code, _ = run(monkeypatch, "v0.1.0\nv0.2.0\n")

    assert code == 0
    assert capsys.readouterr().out == "tag=v0.2.0\nbackup=false\n"


def test_pre_releases_and_withdrawn_releases_are_not_what_production_runs(
    monkeypatch, capsys
):
    code, _ = run(monkeypatch, "v0.2.0\nv0.3.0\nv0.4.0-rc.1\n", withdrawn="v0.3.0")

    assert code == 0
    assert capsys.readouterr().out == "tag=v0.2.0\nbackup=false\n"


def test_no_release_to_scan_fails(monkeypatch, capsys):
    code, _ = run(monkeypatch, "v0.1.0\nv0.2.0-rc.1\n")

    assert code == 1
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "no release to scan" in captured.err
