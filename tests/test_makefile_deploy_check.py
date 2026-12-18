"""`make deploy-check` refuses an .env other accounts can open, before any Docker command (docs/adr/0053)."""

import os
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent

pytestmark = pytest.mark.skipif(shutil.which("make") is None, reason="needs make")


def deploy_check(
    tmp_path: Path, mode: int, backup_mode: int | None = None
) -> tuple[subprocess.CompletedProcess[str], Path]:
    for name in ("Makefile", "compose.release.yaml"):
        shutil.copy(ROOT / name, tmp_path / name)
    (tmp_path / "deploy").mkdir()
    for name in ("release", "releases-without-metadata.txt"):
        shutil.copy2(ROOT / "deploy" / name, tmp_path / "deploy" / name)
    # Verified before (tests/test_release_images.py): no request is made.
    (tmp_path / ".release-images").write_text(
        f"v0.3.0 pulse ghcr.io/acme/pulse sha256:{'1' * 64}\n"
        f"v0.3.0 pulse-backup ghcr.io/acme/pulse-backup sha256:{'2' * 64}\n"
    )
    env_file = tmp_path / ".env"
    env_file.write_text("PULSE_VERSION=v0.3.0\n")
    env_file.chmod(mode)
    if backup_mode is not None:
        backup_env = tmp_path / ".env.backup"
        backup_env.write_text("PULSE_BACKUP_OFFSITE_REPOSITORY=\n")
        backup_env.chmod(backup_mode)
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    calls = tmp_path / "docker-calls"
    docker = bin_dir / "docker"
    docker.write_text(f'#!/bin/sh\necho "$@" >> {calls}\n')
    docker.chmod(0o755)
    result = subprocess.run(
        ["make", "--no-print-directory", "deploy-check"],
        cwd=tmp_path,
        env={**os.environ, "PATH": f"{bin_dir}:{os.environ['PATH']}"},
        capture_output=True,
        text=True,
        check=False,
    )
    return result, calls


@pytest.mark.parametrize("mode", [0o644, 0o640, 0o604, 0o660])
def test_an_env_other_accounts_can_open_is_refused_before_docker_runs(tmp_path, mode):
    result, calls = deploy_check(tmp_path, mode)

    assert result.returncode != 0
    assert (
        f".env has mode {mode:o}, so other accounts can read or change it: chmod 600 .env"
        in (result.stdout + result.stderr)
    )
    assert not calls.exists()


def test_an_env_only_its_owner_can_open_goes_on_to_the_checklist(tmp_path):
    result, calls = deploy_check(tmp_path, 0o600)

    assert result.returncode == 0, result.stdout + result.stderr
    (call,) = calls.read_text().splitlines()
    assert call.startswith("compose -f compose.yaml -f compose.release.yaml run ")
    assert call.endswith("api python manage.py check --deploy --fail-level WARNING")


def test_an_env_backup_other_accounts_can_open_is_refused_too(tmp_path):
    """It holds the off-site repository's password and the storage's login
    (docs/adr/0052-offsite-backups.md)."""
    result, calls = deploy_check(tmp_path, 0o600, backup_mode=0o644)

    assert result.returncode != 0
    assert (
        ".env.backup has mode 644, so other accounts can read or change it:"
        " chmod 600 .env.backup" in (result.stdout + result.stderr)
    )
    assert not calls.exists()


def test_an_env_backup_only_its_owner_can_open_goes_on(tmp_path):
    result, calls = deploy_check(tmp_path, 0o600, backup_mode=0o600)

    assert result.returncode == 0, result.stdout + result.stderr
    assert calls.exists()
