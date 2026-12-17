"""`make migrate-orgs-back` is for development only: a release goes back by restoring a backup (docs/RESTORE.md)."""

import os
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent

pytestmark = pytest.mark.skipif(shutil.which("make") is None, reason="needs make")


def migrate_orgs_back(
    tmp_path: Path, env: str, *args: str
) -> tuple[subprocess.CompletedProcess[str], Path]:
    shutil.copy(ROOT / "Makefile", tmp_path / "Makefile")
    (tmp_path / ".env").write_text(env)
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    calls = tmp_path / "docker-calls"
    docker = bin_dir / "docker"
    docker.write_text(f'#!/bin/sh\necho "$@" >> {calls}\n')
    docker.chmod(0o755)
    result = subprocess.run(
        ["make", "--no-print-directory", "migrate-orgs-back", *args],
        cwd=tmp_path,
        env={
            **{k: v for k, v in os.environ.items() if k != "PULSE_VERSION"},
            "PATH": f"{bin_dir}:{os.environ['PATH']}",
        },
        capture_output=True,
        text=True,
        check=False,
    )
    return result, calls


def test_a_release_host_is_refused_before_docker_runs(tmp_path):
    result, calls = migrate_orgs_back(tmp_path, "PULSE_VERSION=v0.3.0\n", "TO=0012")

    assert result.returncode != 0
    assert (
        "make migrate-orgs-back is for development only: a release goes back by "
        "restoring a backup (docs/RESTORE.md)" in (result.stdout + result.stderr)
    )
    assert not calls.exists()


def test_no_migration_named_is_refused_before_docker_runs(tmp_path):
    result, calls = migrate_orgs_back(tmp_path, "")

    assert result.returncode != 0
    assert "make migrate-orgs-back TO=<migration>" in (result.stdout + result.stderr)
    assert not calls.exists()


def test_development_goes_back_to_the_migration_named(tmp_path):
    result, calls = migrate_orgs_back(tmp_path, "", "TO=0012")

    assert result.returncode == 0, result.stdout + result.stderr
    (call,) = calls.read_text().splitlines()
    assert (
        call
        == "compose --profile demo run --build --rm api python manage.py migrate orgs 0012"
    )
