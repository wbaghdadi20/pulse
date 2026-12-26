"""release.yml's promote job: both images are judged before any tag is written, and a
version's tag never moves (.github/promote_images.py, docs/adr/0053)."""

import os
import runpy
import subprocess
import sys
from collections.abc import Callable
from functools import partial
from pathlib import Path
from typing import Any

import pytest

from tests.test_project_files import ROOT

SCRIPT = ROOT / ".github" / "promote_images.py"
PROMOTE: dict[str, Any] = runpy.run_path(str(SCRIPT)) if SCRIPT.exists() else {}

PULSE = "ghcr.io/acme/pulse"
BACKUP = "ghcr.io/acme/pulse-backup"


def digest(character: str) -> str:
    return "sha256:" + character * 64


TESTED_PULSE, TESTED_BACKUP = digest("a"), digest("b")
REBUILT_PULSE, REBUILT_BACKUP = digest("c"), digest("d")
OLD_PULSE, OLD_BACKUP = digest("1"), digest("2")
VERSIONS = {
    TESTED_PULSE: "v0.3.0",
    TESTED_BACKUP: "v0.3.0",
    REBUILT_PULSE: "v0.3.0",
    REBUILT_BACKUP: "v0.3.0",
    OLD_PULSE: "v0.2.0",
    OLD_BACKUP: "v0.2.0",
}
AFTER_V020 = {f"{PULSE}:v0.2.0": OLD_PULSE, f"{PULSE}:latest": OLD_PULSE}
PROMOTED = {
    f"{PULSE}:v0.2.0": OLD_PULSE,
    f"{PULSE}:v0.3.0": TESTED_PULSE,
    f"{PULSE}:latest": TESTED_PULSE,
    f"{BACKUP}:v0.3.0": TESTED_BACKUP,
    f"{BACKUP}:latest": TESTED_BACKUP,
}


class Registry:
    """The tags of a registry; `before_write` runs ahead of each write, with its number."""

    def __init__(
        self,
        tags: dict[str, str],
        versions: dict[str, str] | None = None,
        before_write: Callable[[int], None] = lambda number: None,
    ) -> None:
        self.tags = dict(tags)
        self.versions = VERSIONS | (versions or {})
        self.before_write = before_write
        self.written: list[str] = []
        self.unreadable: set[str] = set()

    def digest(self, tag: str) -> str | None:
        if tag in self.unreadable:
            raise PROMOTE["Refused"](f"{tag} cannot be read: 503 Service Unavailable")
        return self.tags.get(tag)

    def version(self, reference: str) -> str:
        return self.versions[reference.partition("@")[2]]

    def write(self, tag: str, reference: str) -> None:
        self.before_write(len(self.written) + 1)
        self.tags[tag] = reference.partition("@")[2]
        self.written.append(tag)


def promote(
    registry: Registry,
    version: str = "v0.3.0",
    pulse: str = TESTED_PULSE,
    backup: str = TESTED_BACKUP,
) -> str:
    summary: str = PROMOTE["promote"](
        version, (f"{PULSE}@{pulse}", f"{BACKUP}@{backup}"), registry
    )
    return summary


def refusal(registry: Registry, **given: str) -> str:
    with pytest.raises(PROMOTE["Refused"]) as refused:
        promote(registry, **given)
    return str(refused.value)


# --- A first run, and the same run again -------------------------------------------


def test_a_new_version_gets_its_tag_on_both_images_before_latest_moves():
    registry = Registry(AFTER_V020)

    summary = promote(registry)

    assert registry.tags == PROMOTED
    assert registry.written == [
        f"{PULSE}:v0.3.0",
        f"{BACKUP}:v0.3.0",
        f"{PULSE}:latest",
        f"{BACKUP}:latest",
    ]
    assert f"| `{PULSE}` | v0.3.0 latest | `{TESTED_PULSE}` |" in summary
    assert f"| `{BACKUP}` | v0.3.0 latest | `{TESTED_BACKUP}` |" in summary


def test_the_same_digests_again_write_nothing_and_succeed():
    registry = Registry(PROMOTED)

    summary = promote(registry)

    assert registry.written == []
    assert f"| `{PULSE}` | v0.3.0 latest | `{TESTED_PULSE}` |" in summary


@pytest.mark.parametrize("write", [1, 2, 3, 4])
def test_a_run_that_died_before_any_write_completes_when_run_again(write):
    def die(number: int) -> None:
        if number == write:
            raise PROMOTE["Refused"]("connection reset")

    registry = Registry(AFTER_V020, before_write=die)
    refusal(registry)
    assert len(registry.written) == write - 1

    registry.before_write = lambda number: None
    promote(registry)

    assert registry.tags == PROMOTED
    assert len(registry.written) == 4


# --- A version's tag never moves ---------------------------------------------------


@pytest.mark.parametrize(
    "taken",
    [
        pytest.param({f"{PULSE}:v0.3.0": TESTED_PULSE}, id="pulse only"),
        pytest.param({f"{BACKUP}:v0.3.0": TESTED_BACKUP}, id="pulse-backup only"),
        pytest.param(PROMOTED, id="a finished release"),
    ],
)
def test_a_rebuilt_version_is_refused_with_nothing_changed(taken):
    before = AFTER_V020 | taken
    registry = Registry(before)

    message = refusal(registry, pulse=REBUILT_PULSE, backup=REBUILT_BACKUP)

    assert registry.tags == before
    assert registry.written == []
    for tag in (tag for tag in taken if tag.endswith(":v0.3.0")):
        assert f"{tag} names {taken[tag]}" in message
    assert "nothing was tagged" in message


def test_every_conflict_is_named_not_only_the_first():
    message = refusal(Registry(PROMOTED), pulse=REBUILT_PULSE, backup=REBUILT_BACKUP)

    assert f"{PULSE}:v0.3.0 names {TESTED_PULSE}" in message
    assert f"{BACKUP}:v0.3.0 names {TESTED_BACKUP}" in message


# --- latest, the one tag that moves ------------------------------------------------


def test_a_pre_release_leaves_latest_alone():
    registry = Registry(AFTER_V020)

    summary = promote(registry, version="v0.3.0-rc.1")

    assert registry.written == [f"{PULSE}:v0.3.0-rc.1", f"{BACKUP}:v0.3.0-rc.1"]
    assert registry.tags[f"{PULSE}:latest"] == OLD_PULSE
    assert f"| `{PULSE}` | v0.3.0-rc.1 | `{TESTED_PULSE}` |" in summary


@pytest.mark.parametrize("newer", ["v0.3.1", "v0.10.0", "v1.0.0"])
def test_latest_never_goes_back_to_an_older_release(newer):
    """An older release's promote job run again, after a newer release."""
    tags = PROMOTED | {f"{PULSE}:latest": digest("e"), f"{BACKUP}:latest": digest("f")}
    registry = Registry(tags, versions={digest("e"): newer, digest("f"): newer})

    summary = promote(registry)

    assert registry.written == []
    assert registry.tags == tags
    assert f"| `{PULSE}` | v0.3.0 | `{TESTED_PULSE}` |" in summary


@pytest.mark.parametrize("version", ["", "main", "v0.3.0", "v0.4.0-rc.1"])
def test_a_latest_whose_place_is_unclear_stops_the_release_before_any_tag(version):
    """No version, or this very version under another digest."""
    tags = {f"{PULSE}:latest": digest("e")}
    registry = Registry(tags, versions={digest("e"): version})

    message = refusal(registry)

    assert registry.written == []
    assert f"{PULSE}:latest names {digest('e')}" in message


# --- The registry fails, or someone else writes ------------------------------------


@pytest.mark.parametrize("name", ["v0.3.0", "latest"])
@pytest.mark.parametrize("image", [PULSE, BACKUP])
def test_a_tag_that_cannot_be_read_stops_the_release_before_any_tag(image, name):
    registry = Registry(AFTER_V020)
    registry.unreadable = {f"{image}:{name}"}

    assert "503" in refusal(registry)
    assert registry.written == []


def test_a_version_tag_written_by_someone_else_after_the_judgement_is_not_overwritten():
    registry = Registry(AFTER_V020)

    def someone_else(number: int) -> None:
        if number == 1:
            registry.tags[f"{BACKUP}:v0.3.0"] = REBUILT_BACKUP

    registry.before_write = someone_else

    message = refusal(registry)

    assert registry.tags[f"{BACKUP}:v0.3.0"] == REBUILT_BACKUP
    assert registry.written == [f"{PULSE}:v0.3.0"]
    assert f"{BACKUP}:v0.3.0 names {REBUILT_BACKUP}" in message


def test_a_tag_another_run_moved_meanwhile_fails_this_run():
    registry = Registry(AFTER_V020)

    def another_run(number: int) -> None:
        if number == 4:
            registry.tags[f"{PULSE}:v0.3.0"] = REBUILT_PULSE

    registry.before_write = another_run

    message = refusal(registry)

    assert f"{PULSE}:v0.3.0 names {REBUILT_PULSE}" in message
    assert TESTED_PULSE in message


# --- Reading the registry through docker buildx ------------------------------------


class Docker:
    """`docker`, giving one answer and keeping what it was asked."""

    def __init__(self, returncode: int, stdout: str = "", stderr: str = "") -> None:
        self.answer = (returncode, stdout, stderr)
        self.asked: list[list[str]] = []

    def __call__(self, arguments: list[str]) -> subprocess.CompletedProcess[str]:
        self.asked.append(arguments)
        returncode, stdout, stderr = self.answer
        return subprocess.CompletedProcess(arguments, returncode, stdout, stderr)


def through(docker: Callable[[list[str]], Any]) -> Any:
    return PROMOTE["DockerRegistry"](docker)


def test_a_tags_digest_is_read():
    docker = Docker(0, stdout=f"{TESTED_PULSE}\n")

    assert through(docker).digest(f"{PULSE}:v0.3.0") == TESTED_PULSE
    assert docker.asked == [
        [
            "buildx",
            "imagetools",
            "inspect",
            f"{PULSE}:v0.3.0",
            "--format",
            "{{.Manifest.Digest}}",
        ]
    ]


def test_only_the_registrys_not_found_for_that_tag_means_no_tag():
    docker = Docker(1, stderr=f"ERROR: {PULSE}:v0.3.0: not found\n")

    assert through(docker).digest(f"{PULSE}:v0.3.0") is None


# As buildx 0.38.1 printed them, against a registry answering with that status.
HEAD = f"unexpected status from HEAD request to https://ghcr.io/v2/{PULSE}/manifests/v0.3.0"


@pytest.mark.parametrize(
    "stderr",
    [
        f"ERROR: {HEAD}: 401 Unauthorized",
        f"ERROR: {HEAD}: 403 Forbidden",
        f"ERROR: {HEAD}: 429 Too Many Requests",
        f"ERROR: {HEAD}: 503 Service Unavailable",
        "ERROR: failed to authorize: failed to fetch anonymous token: 403 Forbidden",
        "ERROR: failed to do request: dial tcp: lookup ghcr.io: host not found",
        f"ERROR: {PULSE}:v0.2.0: not found",
        f"ERROR: {PULSE}@{TESTED_PULSE}: not found",
        "",
    ],
)
def test_any_other_failure_is_never_read_as_no_tag(stderr):
    with pytest.raises(PROMOTE["Refused"], match="cannot be read"):
        through(Docker(1, stderr=stderr)).digest(f"{PULSE}:v0.3.0")


@pytest.mark.parametrize("stdout", ["", "<no value>", "sha256:abc"])
def test_an_answer_that_is_not_a_digest_is_refused(stdout):
    with pytest.raises(PROMOTE["Refused"], match="cannot be read"):
        through(Docker(0, stdout=stdout)).digest(f"{PULSE}:v0.3.0")


def test_a_version_is_read_from_the_images_label():
    docker = Docker(0, stdout="v0.2.0")

    assert through(docker).version(f"{PULSE}@{OLD_PULSE}") == "v0.2.0"
    assert "org.opencontainers.image.version" in docker.asked[0][-1]


def test_a_refused_write_stops_the_release():
    docker = Docker(1, stderr="ERROR: denied: permission_denied: write_package")

    with pytest.raises(PROMOTE["Refused"], match="write_package"):
        through(docker).write(f"{PULSE}:v0.3.0", f"{PULSE}@{TESTED_PULSE}")
    assert docker.asked == [
        [
            "buildx",
            "imagetools",
            "create",
            "--tag",
            f"{PULSE}:v0.3.0",
            f"{PULSE}@{TESTED_PULSE}",
        ]
    ]


def test_a_registry_that_never_answers_is_a_refusal(tmp_path, monkeypatch):
    stand_in(tmp_path, "exec sleep 30")
    monkeypatch.setenv("PATH", str(tmp_path), prepend=os.pathsep)
    docker = partial(PROMOTE["_run_docker"], timeout_s=0.2)

    with pytest.raises(PROMOTE["Refused"], match=r"no answer within 0\.2 s"):
        through(docker).digest(f"{PULSE}:v0.3.0")
    with pytest.raises(PROMOTE["Refused"], match="Re-run failed jobs"):
        through(docker).write(f"{PULSE}:v0.3.0", f"{PULSE}@{TESTED_PULSE}")


# --- The script as release.yml runs it ---------------------------------------------


def stand_in(folder: Path, script: str) -> None:
    """A `docker` in `folder`."""
    docker = folder / "docker"
    docker.write_text(f"#!/bin/sh\n{script}\n")
    docker.chmod(0o755)


# buildx's part: `imagetools inspect <tag>` and `imagetools create --tag <tag> <reference>`.
TAGS_IN_A_FOLDER = """
file() { echo "$TAGS/$(echo "$1" | tr '/:' '__')"; }
case "$3" in
inspect) cat "$(file "$4")" 2>/dev/null || { echo "ERROR: $4: not found" >&2; exit 1; } ;;
create) echo "${6#*@}" > "$(file "$5")" ;;
esac
"""


def run(tmp_path, **environment: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, str(SCRIPT)],
        env={
            "PATH": f"{tmp_path}{os.pathsep}{os.environ['PATH']}",
            "GITHUB_STEP_SUMMARY": str(tmp_path / "summary"),
            "TAGS": str(tmp_path),
        }
        | environment,
        capture_output=True,
        text=True,
        check=False,
    )


def test_the_digests_reach_the_runs_summary(tmp_path):
    stand_in(tmp_path, TAGS_IN_A_FOLDER)

    result = run(
        tmp_path,
        TAG="v0.3.0",
        PULSE=f"{PULSE}@{TESTED_PULSE}",
        BACKUP=f"{BACKUP}@{TESTED_BACKUP}",
    )

    assert (result.returncode, result.stderr) == (0, "")
    summary = (tmp_path / "summary").read_text()
    assert f"| `{PULSE}` | v0.3.0 latest | `{TESTED_PULSE}` |" in summary
    assert f"| `{BACKUP}` | v0.3.0 latest | `{TESTED_BACKUP}` |" in summary


@pytest.mark.parametrize(
    "wrong",
    [
        {"TAG": "main"},
        {"TAG": "latest"},
        {"TAG": "0.3.0"},
        {"PULSE": f"{PULSE}:v0.3.0"},
        {"PULSE": f"{PULSE}@"},
        {"BACKUP": ""},
    ],
)
def test_a_wrong_tag_or_a_reference_not_by_digest_is_refused(tmp_path, wrong):
    given = {
        "TAG": "v0.3.0",
        "PULSE": f"{PULSE}@{TESTED_PULSE}",
        "BACKUP": f"{BACKUP}@{TESTED_BACKUP}",
    } | wrong

    stand_in(tmp_path, "echo docker was called >&2; exit 1")

    result = run(tmp_path, **given)

    assert result.returncode == 1
    assert "docker was called" not in result.stderr
    assert next(iter(wrong.values())) in result.stderr
    assert "Traceback" not in result.stderr
