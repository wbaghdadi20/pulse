"""A release host runs only the images whose digests the release published
(docs/adr/0053-deployment-artefact.md, amended 2026-12-18; docs/DEPLOY.md).

The Makefile, `deploy/release` and its list of releases without metadata are copied
to a folder of their own, with fake `docker`, `curl` and `git` that log their calls.
"""

import os
import re
import runpy
import shutil
import stat
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent

pytestmark = pytest.mark.skipif(
    shutil.which("make") is None or shutil.which("sh") is None,
    reason="needs make and sh",
)

REGISTRY = "ghcr.io/acme"
ORIGIN = "https://github.com/acme/pulse.git"
ASSETS = "https://github.com/acme/pulse/releases/download"
PULSE = "sha256:" + "1" * 64
BACKUP = "sha256:" + "2" * 64
OTHER = "sha256:" + "9" * 64
V020 = "sha256:e22ca5ac350b094e2912b94b99756d57604221e885236a99c62b126031ad3905"
REFUSED = "not upgrading; nothing was started or migrated"

FAKE_DOCKER = """#!/bin/sh
echo "docker $* | PULSE_VERSION=${PULSE_VERSION-} PULSE_BACKUP_VERSION=${PULSE_BACKUP_VERSION-}\
 PULSE_IMAGE=${PULSE_IMAGE-} PULSE_DIGEST=${PULSE_DIGEST-}\
 PULSE_BACKUP_IMAGE=${PULSE_BACKUP_IMAGE-} PULSE_BACKUP_DIGEST=${PULSE_BACKUP_DIGEST-}" >> "$FAKE/calls"
for ref; do :; done
case "$1" in
  pull)
    if grep -qxF "$ref" "$FAKE/unpullable"; then echo "manifest unknown" >&2; exit 1; fi ;;
  image)
    line=$(grep -F "$ref " "$FAKE/tags" | head -n 1)
    [ -n "$line" ] || { echo "No such image: $ref" >&2; exit 1; }
    echo "${line#* }" ;;
esac
"""

FAKE_CURL = """#!/bin/sh
out=
while [ $# -gt 1 ]; do
  [ "$1" = --output ] && out=$2
  shift
done
echo "curl $1" >> "$FAKE/calls"
name=$(printf '%s' "$1" | sed 's|^https://github.com/||; s|/|_|g')
[ -f "$FAKE/assets/$name" ] || { echo "curl: (22) The requested URL returned error: 404" >&2; printf 404; exit 22; }
cp "$FAKE/assets/$name" "$out"
printf 200
"""

FAKE_GIT = """#!/bin/sh
[ "$*" = "remote get-url origin" ] || exit 1
cat "$FAKE/origin"
"""


def asset_text(
    version: str, pulse: str = PULSE, backup: str = BACKUP, registry: str = REGISTRY
) -> str:
    """The asset as release.yml's `notes` job writes it (.github/release_notes.py)."""
    notes = runpy.run_path(str(ROOT / ".github" / "release_notes.py"))
    text: str = notes["images_asset"](
        version, f"{registry}/pulse@{pulse}", f"{registry}/pulse-backup@{backup}"
    )
    return text


def v020_reference() -> str:
    """Where v0.2.0 was published, as the committed list says."""
    listed = (ROOT / "deploy" / "releases-without-metadata.txt").read_text()
    found = re.search(r"^v0\.2\.0 pulse (\S+) ", listed, re.MULTILINE)
    assert found is not None
    return found[1]


class Host:
    """A release checkout with fake Docker, curl and git."""

    def __init__(self, tmp_path: Path, env: str = "PULSE_VERSION=v0.3.0\n") -> None:
        self.root = tmp_path / "pulse"
        (self.root / "deploy").mkdir(parents=True)
        for name in ("Makefile", "compose.release.yaml"):
            shutil.copy(ROOT / name, self.root / name)
        for name in ("release", "releases-without-metadata.txt"):
            shutil.copy2(ROOT / "deploy" / name, self.root / "deploy" / name)
        (self.root / ".env").write_text(env)
        (self.root / ".env").chmod(0o600)
        self.fake = tmp_path / "fake"
        (self.fake / "assets").mkdir(parents=True)
        (self.fake / "unpullable").write_text("")
        (self.fake / "tags").write_text("")
        (self.fake / "origin").write_text(ORIGIN + "\n")
        self.bin = tmp_path / "bin"
        self.bin.mkdir()
        for name, text in (
            ("docker", FAKE_DOCKER),
            ("curl", FAKE_CURL),
            ("git", FAKE_GIT),
        ):
            (self.bin / name).write_text(text)
            (self.bin / name).chmod(0o755)

    def publish(
        self,
        version: str,
        text: str | None = None,
        registry: str = REGISTRY,
        **digests: str,
    ) -> None:
        """The release's asset, and the registry's tags naming its digests."""
        url = f"{ASSETS}/{version}/release-images.txt"
        name = url.removeprefix("https://github.com/").replace("/", "_")
        (self.fake / "assets" / name).write_text(
            text or asset_text(version, registry=registry, **digests)
        )
        self.tag(f"{registry}/pulse:{version}", digests.get("pulse", PULSE))
        self.tag(f"{registry}/pulse-backup:{version}", digests.get("backup", BACKUP))

    def tag(self, ref: str, digest: str) -> None:
        repository = ref.rsplit(":", 1)[0]
        lines = [
            line
            for line in (self.fake / "tags").read_text().splitlines()
            if not line.startswith(f"{ref} ")
        ]
        lines.append(f"{ref} {repository}@{digest}")
        (self.fake / "tags").write_text("\n".join(lines) + "\n")

    def unpullable(self, ref: str) -> None:
        with (self.fake / "unpullable").open("a") as file:
            file.write(ref + "\n")

    def run(self, *command: str, **env: str) -> subprocess.CompletedProcess[str]:
        clean = {
            k: v
            for k, v in os.environ.items()
            if not k.startswith(("PULSE_", "COMPOSE_"))
        }
        return subprocess.run(
            command,
            cwd=self.root,
            env={
                **clean,
                "PATH": f"{self.bin}:{os.environ['PATH']}",
                "FAKE": str(self.fake),
                **env,
            },
            capture_output=True,
            text=True,
            check=False,
        )

    def make(self, target: str, **env: str) -> subprocess.CompletedProcess[str]:
        return self.run("make", "--no-print-directory", target, **env)

    def calls(self) -> list[str]:
        path = self.fake / "calls"
        return path.read_text().splitlines() if path.exists() else []

    def composed(self) -> list[str]:
        return [call for call in self.calls() if call.startswith("docker compose ")]

    def record(self) -> str:
        path = self.root / ".release-images"
        return path.read_text() if path.exists() else ""


@pytest.fixture
def host(tmp_path):
    return Host(tmp_path)


def refused(result: subprocess.CompletedProcess[str]) -> str:
    assert result.returncode != 0, result.stdout + result.stderr
    assert REFUSED in result.stderr, result.stderr
    return result.stderr


# ---------------------------------------------------------------- refused before Compose


def no_asset(host: Host) -> str:
    host.tag(f"{REGISTRY}/pulse:v0.3.0", PULSE)
    return "check that v0.3.0 is a published release; if acme/pulse is private"


def another_version(host: Host) -> str:
    host.publish("v0.3.0", asset_text("v0.2.9"))
    return "release-images.txt is not v0.3.0's"


def no_backup_line(host: Host) -> str:
    host.publish("v0.3.0", asset_text("v0.3.0").replace("pulse-backup ", "# "))
    return "pulse-backup v0.3.0: the release's release-images.txt has no line for it"


def malformed_digest(host: Host) -> str:
    host.publish("v0.3.0", asset_text("v0.3.0").replace(PULSE, "sha256:" + "1" * 63))
    return "pulse v0.3.0: the release's release-images.txt has no line for it"


def tag_moved(host: Host) -> str:
    host.publish("v0.3.0")
    host.tag(f"{REGISTRY}/pulse:v0.3.0", OTHER)
    return (
        f"pulse v0.3.0: the registry's tag {REGISTRY}/pulse:v0.3.0 names another image"
        f" than the release published ({PULSE}): tell whoever cuts releases"
    )


def digest_not_pullable(host: Host) -> str:
    host.publish("v0.3.0")
    host.unpullable(f"{REGISTRY}/pulse-backup@{BACKUP}")
    return (
        f"pulse-backup v0.3.0: {REGISTRY}/pulse-backup@{BACKUP} cannot be pulled:"
        " check the network and, for private images, the docker login (docs/DEPLOY.md,"
        " Private downloads), or tell whoever cuts releases"
    )


FAILURES = [
    no_asset,
    another_version,
    no_backup_line,
    malformed_digest,
    tag_moved,
    digest_not_pullable,
]


@pytest.mark.parametrize("target", ["up", "deploy-check", "preflight"])
@pytest.mark.parametrize("failure", FAILURES)
def test_a_release_its_metadata_does_not_vouch_for_never_starts_or_migrates(
    host, target, failure
):
    cause = failure(host)

    stderr = refused(host.make(target))

    assert cause in stderr
    assert host.composed() == []
    assert host.record() == ""


def test_a_moved_tag_is_not_left_naming_its_image_on_the_host(host):
    tag_moved(host)

    refused(host.make("verify-release"))

    removed = [call for call in host.calls() if call.startswith("docker image rm ")]
    assert [call.split(" | ")[0] for call in removed] == [
        f"docker image rm {REGISTRY}/pulse:v0.3.0"
    ]


# ---------------------------------------------------------------- verified, then run


def test_make_up_verifies_records_and_runs_the_recorded_digests(host):
    host.publish("v0.3.0")

    result = host.make("up")

    assert result.returncode == 0, result.stdout + result.stderr
    docker = [call.split(" | ")[0] for call in host.calls()]
    assert docker[:7] == [
        "docker network inspect pulse-targets",
        f"curl {ASSETS}/v0.3.0/release-images.txt",
        f"docker pull --quiet {REGISTRY}/pulse@{PULSE}",
        f"docker pull --quiet {REGISTRY}/pulse:v0.3.0",
        f'docker image inspect --format {{{{join .RepoDigests " "}}}} {REGISTRY}/pulse:v0.3.0',
        f"docker pull --quiet {REGISTRY}/pulse-backup@{BACKUP}",
        f"docker pull --quiet {REGISTRY}/pulse-backup:v0.3.0",
    ]
    migrate, start = host.composed()
    environment = (
        f"PULSE_VERSION=v0.3.0 PULSE_BACKUP_VERSION= PULSE_IMAGE={REGISTRY}/pulse"
        f" PULSE_DIGEST={PULSE} PULSE_BACKUP_IMAGE={REGISTRY}/pulse-backup"
        f" PULSE_BACKUP_DIGEST={BACKUP}"
    )
    assert migrate == (
        "docker compose -f compose.yaml -f compose.release.yaml run --build --rm api"
        f" python manage.py migrate_all | {environment}"
    )
    assert start.startswith(
        "docker compose -f compose.yaml -f compose.release.yaml up -d"
    )
    assert start.endswith(environment)
    assert host.record() == (
        f"v0.3.0 pulse {REGISTRY}/pulse {PULSE}\n"
        f"v0.3.0 pulse-backup {REGISTRY}/pulse-backup {BACKUP}\n"
    )
    assert stat.S_IMODE((host.root / ".release-images").stat().st_mode) == 0o644
    assert (
        f"pulse v0.3.0: {PULSE} verified (release metadata and registry tag agree)"
        in (result.stderr)
    )


def test_a_recorded_release_runs_again_without_the_network(host):
    host.publish("v0.3.0")
    assert host.make("up").returncode == 0
    (host.fake / "calls").unlink()

    result = host.make("up")

    assert result.returncode == 0, result.stderr
    assert not [
        call for call in host.calls() if call.startswith(("curl", "docker pull"))
    ]
    assert len(host.composed()) == 2
    assert f"PULSE_IMAGE={REGISTRY}/pulse PULSE_DIGEST={PULSE} " in host.composed()[0]


def test_a_record_from_before_it_held_the_reference_is_verified_again(tmp_path):
    host = Host(tmp_path)
    (host.root / ".release-images").write_text(
        f"v0.3.0 pulse {PULSE}\nv0.3.0 pulse-backup {BACKUP}\nv0.2.9 pulse {OTHER}\n"
    )
    host.publish("v0.3.0")

    result = host.make("up")

    assert result.returncode == 0, result.stderr
    assert f"curl {ASSETS}/v0.3.0/release-images.txt" in host.calls()
    assert host.record() == (
        f"v0.3.0 pulse {REGISTRY}/pulse {PULSE}\n"
        f"v0.3.0 pulse-backup {REGISTRY}/pulse-backup {BACKUP}\n"
    )


def test_after_a_refused_upgrade_the_running_release_works_once_env_is_put_back(
    host,
):
    """docs/DEPLOY.md, _Running one_, step 3: until step 2 is undone, every target
    refuses, a backup included."""
    host.publish("v0.3.0")
    assert host.make("up").returncode == 0
    (host.root / ".env").write_text("PULSE_VERSION=v0.3.1\n")
    refused(host.make("verify-release"))
    refused(host.make("backup"))
    (host.fake / "calls").unlink()

    (host.root / ".env").write_text("PULSE_VERSION=v0.3.0\n")
    result = host.make("backup")

    assert result.returncode == 0, result.stderr
    assert not [
        call for call in host.calls() if call.startswith(("curl", "docker pull"))
    ]
    assert f"PULSE_DIGEST={PULSE} " in host.composed()[0]
    assert host.composed()[0].endswith(f"PULSE_BACKUP_DIGEST={BACKUP}")


@pytest.mark.parametrize("target", ["loadtest-up", "loadtest-seed"])
def test_a_load_test_is_refused_on_a_release_host_before_docker_runs(host, target):
    host.publish("v0.3.0")

    result = host.make(target)

    assert result.returncode != 0
    assert (
        f"make {target} is for development only: it runs api built from the checkout,"
        " and a release host runs only the release's verified images"
    ) in result.stdout + result.stderr
    assert host.calls() == []


def test_make_verify_release_checks_again_and_runs_nothing(host):
    host.publish("v0.3.0")
    assert host.run("deploy/release", "verify").returncode == 0
    (host.fake / "calls").unlink()

    result = host.make("verify-release")

    assert result.returncode == 0, result.stderr
    verbs = {" ".join(call.split()[:2]) for call in host.calls()}
    assert verbs == {
        f"curl {ASSETS}/v0.3.0/release-images.txt",
        "docker pull",
        "docker image",
    }


def test_verifying_on_the_way_to_compose_leaves_its_output_alone(host):
    """`$(deploy/release compose ps --quiet api)` and `config --format json | jq`
    read Compose's output only."""
    host.publish("v0.3.0")

    result = host.run("deploy/release", "compose", "ps", "--quiet", "api")

    assert result.returncode == 0, result.stderr
    assert result.stdout == ""
    assert "pulse v0.3.0: " in result.stderr


def test_a_digest_set_in_the_shell_or_env_file_never_wins(tmp_path):
    host = Host(tmp_path, env=f"PULSE_VERSION=v0.3.0\nPULSE_DIGEST={OTHER}\n")
    host.publish("v0.3.0")

    result = host.run("deploy/release", "compose", "config", PULSE_BACKUP_DIGEST=OTHER)

    assert result.returncode == 0, result.stderr
    (call,) = host.composed()
    assert f"PULSE_DIGEST={PULSE} PULSE_BACKUP_IMAGE" in call
    assert f"PULSE_BACKUP_DIGEST={BACKUP}" in call


def test_an_image_name_set_in_the_shell_or_env_file_never_wins(tmp_path):
    host = Host(
        tmp_path, env="PULSE_VERSION=v0.3.0\nPULSE_IMAGE=evil.example.com/pulse\n"
    )
    host.publish("v0.3.0")

    result = host.run(
        "deploy/release",
        "compose",
        "config",
        PULSE_BACKUP_IMAGE="evil.example.com/pulse-backup",
    )

    assert result.returncode == 0, result.stderr
    (call,) = host.composed()
    assert f"PULSE_IMAGE={REGISTRY}/pulse " in call
    assert f"PULSE_BACKUP_IMAGE={REGISTRY}/pulse-backup " in call


def test_a_backup_version_is_verified_at_its_own_release(tmp_path):
    host = Host(tmp_path, env="PULSE_VERSION=v0.3.0\nPULSE_BACKUP_VERSION=v0.3.1\n")
    host.publish("v0.3.0")
    host.publish("v0.3.1", pulse=OTHER, backup=OTHER)

    result = host.make("deploy-check")

    assert result.returncode == 0, result.stderr
    assert [call for call in host.calls() if call.startswith("curl")] == [
        f"curl {ASSETS}/{v}/release-images.txt" for v in ("v0.3.0", "v0.3.1")
    ]
    (call,) = host.composed()
    assert "PULSE_BACKUP_VERSION=v0.3.1 " in call
    assert f"PULSE_DIGEST={PULSE} " in call
    assert call.endswith(f"PULSE_BACKUP_DIGEST={OTHER}")


def test_each_image_is_pulled_from_where_its_own_release_published_it(tmp_path):
    """A transfer of the repository changes no file: releases from before it keep
    their namespace, later ones have the new one (docs/adr/0053, amended 2026-12-18)."""
    host = Host(tmp_path, env="PULSE_VERSION=v0.3.1\nPULSE_BACKUP_VERSION=v0.3.0\n")
    host.publish("v0.3.0")
    host.publish("v0.3.1", registry="ghcr.io/globex", pulse=OTHER, backup=OTHER)

    result = host.make("up")

    assert result.returncode == 0, result.stderr
    pulled = [call.split(" | ")[0] for call in host.calls() if " pull " in call]
    assert pulled == [
        f"docker pull --quiet ghcr.io/globex/pulse@{OTHER}",
        "docker pull --quiet ghcr.io/globex/pulse:v0.3.1",
        f"docker pull --quiet {REGISTRY}/pulse-backup@{BACKUP}",
        f"docker pull --quiet {REGISTRY}/pulse-backup:v0.3.0",
    ]
    start = host.composed()[-1]
    assert f"PULSE_IMAGE=ghcr.io/globex/pulse PULSE_DIGEST={OTHER} " in start
    assert (
        f"PULSE_BACKUP_IMAGE={REGISTRY}/pulse-backup PULSE_BACKUP_DIGEST={BACKUP}"
        in (start)
    )
    assert host.record() == (
        f"v0.3.1 pulse ghcr.io/globex/pulse {OTHER}\n"
        f"v0.3.0 pulse-backup {REGISTRY}/pulse-backup {BACKUP}\n"
    )


def bad_reference(image: str, reference: str) -> str:
    good = f"{REGISTRY}/{image}"
    return asset_text("v0.3.0").replace(f"{image} {good} ", f"{image} {reference} ")


@pytest.mark.parametrize(
    ("image", "reference"),
    [
        ("pulse", f"{REGISTRY}/pulse-backup"),
        ("pulse-backup", f"{REGISTRY}/pulse"),
        ("pulse", "ghcr.io/acme/other"),
        ("pulse", "ghcr.io/acme/../globex/pulse"),
        ("pulse", "ghcr.io/acme/pulse;id"),
        ("pulse", "-ghcr.io/acme/pulse"),
        ("pulse", "/pulse"),
        ("pulse", "GHCR.io/acme/pulse"),
    ],
)
def test_a_release_record_naming_another_or_no_valid_image_is_refused(
    host, image, reference
):
    host.publish("v0.3.0", bad_reference(image, reference))

    stderr = refused(host.make("up"))

    assert (
        f"{image} v0.3.0: the release's release-images.txt names no {image} image for it:"
        " tell whoever cuts releases"
    ) in stderr
    assert host.composed() == []
    assert host.record() == ""


def test_a_rollback_to_v020_verifies_pulse_from_the_committed_digest(tmp_path):
    host = Host(tmp_path, env="PULSE_VERSION=v0.2.0\nPULSE_BACKUP_VERSION=v0.3.0\n")
    host.publish("v0.3.0")
    host.tag(f"{v020_reference()}:v0.2.0", V020)

    result = host.make("up")

    assert result.returncode == 0, result.stderr
    assert [call for call in host.calls() if call.startswith("curl")] == [
        f"curl {ASSETS}/v0.3.0/release-images.txt"
    ]
    assert f"docker pull --quiet {v020_reference()}@{V020}" in "\n".join(host.calls())
    assert f"v0.2.0 pulse {v020_reference()} {V020}\n" in host.record()
    assert (
        f"pulse v0.2.0: {V020} verified (deploy/releases-without-metadata.txt and registry tag agree)"
        in result.stderr
    )


def test_v020_without_a_backup_version_is_refused_naming_it(tmp_path):
    host = Host(tmp_path, env="PULSE_VERSION=v0.2.0\n")
    host.tag(f"{v020_reference()}:v0.2.0", V020)

    stderr = refused(host.make("up"))

    assert (
        "pulse-backup v0.2.0: never published: set PULSE_BACKUP_VERSION to the release"
        " that migrated the database (docs/DEPLOY.md, Rolling back)"
    ) in stderr
    assert host.composed() == []


def test_a_mirror_is_checked_by_the_same_digests(tmp_path):
    host = Host(
        tmp_path,
        env="PULSE_VERSION=v0.3.0\nPULSE_REGISTRY=registry.example.com/pulse-team\n",
    )
    host.publish("v0.3.0", registry="registry.example.com/pulse-team")
    host.publish("v0.3.0")

    result = host.make("deploy-check")

    assert result.returncode == 0, result.stderr
    pulled = "\n".join(call for call in host.calls() if " pull " in call)
    assert (
        f"docker pull --quiet registry.example.com/pulse-team/pulse@{PULSE}" in pulled
    )
    assert REGISTRY not in pulled
    (call,) = host.composed()
    assert "PULSE_IMAGE=registry.example.com/pulse-team/pulse " in call
    assert "PULSE_BACKUP_IMAGE=registry.example.com/pulse-team/pulse-backup " in call
    # Where the release published it: the mirror can be dropped from .env later.
    assert f"v0.3.0 pulse {REGISTRY}/pulse {PULSE}\n" in host.record()


def test_a_v020_rollback_through_a_mirror_takes_the_mirror(tmp_path):
    host = Host(
        tmp_path,
        env="PULSE_VERSION=v0.2.0\nPULSE_BACKUP_VERSION=v0.3.0\n"
        "PULSE_REGISTRY=registry.example.com/pulse-team\n",
    )
    host.publish("v0.3.0", registry="registry.example.com/pulse-team")
    host.tag("registry.example.com/pulse-team/pulse:v0.2.0", V020)

    result = host.make("deploy-check")

    assert result.returncode == 0, result.stderr
    (call,) = host.composed()
    assert (
        f"PULSE_IMAGE=registry.example.com/pulse-team/pulse PULSE_DIGEST={V020}" in call
    )


def test_the_record_keeps_other_releases_for_a_rollback(host):
    host.publish("v0.3.0")
    host.publish("v0.3.1", pulse=OTHER, backup=OTHER)
    assert host.make("up").returncode == 0

    assert host.make("up", PULSE_VERSION="v0.3.1").returncode == 0

    assert host.record() == (
        f"v0.3.0 pulse {REGISTRY}/pulse {PULSE}\n"
        f"v0.3.0 pulse-backup {REGISTRY}/pulse-backup {BACKUP}\n"
        f"v0.3.1 pulse {REGISTRY}/pulse {OTHER}\n"
        f"v0.3.1 pulse-backup {REGISTRY}/pulse-backup {OTHER}\n"
    )


@pytest.mark.parametrize(
    "origin",
    ["https://github.com/acme/pulse", "git@github.com:acme/pulse.git"],
)
def test_both_github_remote_forms_are_read(host, origin):
    (host.fake / "origin").write_text(origin + "\n")
    host.publish("v0.3.0")

    assert host.run("deploy/release", "verify").returncode == 0


@pytest.mark.parametrize(
    "origin",
    [
        "https://gitlab.example.com/acme/pulse.git",
        "https://github.com.example.com/acme/pulse",
        "https://github.com/acme/pulse/../../other/repo",
        "/srv/mirror/pulse.git",
    ],
)
def test_an_origin_that_is_not_a_github_repository_is_refused(host, origin):
    (host.fake / "origin").write_text(origin + "\n")
    host.publish("v0.3.0")

    stderr = refused(host.run("deploy/release", "verify"))

    assert "the checkout's origin is not a GitHub repository" in stderr
    assert not [call for call in host.calls() if call.startswith("curl")]


@pytest.mark.parametrize(
    "version",
    ["v0.3.0;touch pwned", "v0.3.0$(id)", "v0.3.0\nv0.3.0", "0.3.0", "latest"],
)
def test_a_version_that_is_not_a_tag_is_refused_before_any_request(host, version):
    host.publish("v0.3.0")

    stderr = refused(host.run("deploy/release", "compose", "up", PULSE_VERSION=version))

    assert "PULSE_VERSION" in stderr
    assert host.calls() == []
    assert not (host.root / "pwned").exists()


def test_a_registry_with_a_character_no_reference_holds_is_refused(tmp_path):
    host = Host(
        tmp_path, env="PULSE_VERSION=v0.3.0\nPULSE_REGISTRY=evil.example.com/x y\n"
    )

    stderr = refused(host.run("deploy/release", "verify"))

    assert "PULSE_REGISTRY" in stderr
    assert host.calls() == []


def test_it_reads_env_as_the_makefile_does(tmp_path):
    host = Host(
        tmp_path,
        env='PULSE_VERSION=v0.1.0\n  export PULSE_VERSION = "v0.3.0"\n',
    )
    host.publish("v0.3.0")

    result = host.run("deploy/release", "verify")

    assert result.returncode == 0, result.stderr
    assert host.run("make", "-n", "up").stdout.count("deploy/release compose") == 2


# ---------------------------------------------------------------- the committed list


def test_only_v020_is_a_release_without_metadata():
    """Every release from v0.3.0 on has its asset; v0.2.0's reference and digest are its
    release run's (GitHub Actions run 48690279953, `pushing manifest for …`)."""
    lines = [
        line
        for line in (ROOT / "deploy" / "releases-without-metadata.txt")
        .read_text()
        .splitlines()
        if line and not line.startswith("#")
    ]

    assert lines == [f"v0.2.0 pulse {v020_reference()} {V020}"]
    assert re.fullmatch(r"ghcr\.io/[a-z0-9-]+/pulse", v020_reference())


def test_the_script_is_executable_posix_sh():
    script = ROOT / "deploy" / "release"

    assert script.stat().st_mode & stat.S_IXUSR
    assert script.read_text().startswith("#!/bin/sh\n")
