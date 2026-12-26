"""A release host installs and upgrades from a private repository
(docs/adr/0053-deployment-artefact.md, amended 2026-12-26; docs/DEPLOY.md, _Private
downloads_).

The real git, curl and jq against a stand-in GitHub; Docker is the fake one of
`test_release_images`. What only a real private repository can show is in the ADR.
"""

import os
import shutil
import subprocess
from pathlib import Path

import pytest

from tests.github_stand_in import API, ASSET, SIGNATURE, STORAGE, WEB, GitHub
from tests.test_release_images import (
    BACKUP,
    OTHER,
    PULSE,
    REGISTRY,
    ROOT,
    Host,
    asset_text,
    refused,
)

TOOLS = ("curl", "git", "jq", "make", "sh")

pytestmark = pytest.mark.skipif(
    any(shutil.which(tool) is None for tool in TOOLS) and "CI" not in os.environ,
    reason=f"needs {', '.join(TOOLS)}",
)

TOKEN = "github_pat_stand_in_0123456789"
ORIGIN = "https://github.com/acme/pulse.git"

# Logs the arguments, the environment and the script's temporary files, then runs
# the real tool.
WATCHED = """#!/bin/sh
{{ echo "{name} $*"; env; cat "$TMPDIR"/*/* 2>/dev/null; }} >> "$FAKE/seen"
exec {real} "$@"
"""


class PrivateHost(Host):
    """A release checkout with the real git, curl and jq, and an account of its own."""

    def __init__(self, tmp_path: Path, github: GitHub) -> None:
        super().__init__(tmp_path)
        self.github = github
        self.home = tmp_path / "home"
        self.home.mkdir()
        self.tmp = tmp_path / "tmp"
        self.tmp.mkdir()
        for name in ("curl", "git", "jq"):
            self.watch(name, shutil.which(name))
        (self.bin / "docker").rename(self.bin / "fake-docker")
        self.watch("docker", str(self.bin / "fake-docker"))
        self.ok("git", "init", "--quiet")
        self.ok("git", "remote", "add", "origin", ORIGIN)

    def watch(self, name: str, real: str | None) -> None:
        (self.bin / name).unlink(missing_ok=True)
        (self.bin / name).write_text(WATCHED.format(name=name, real=real))
        (self.bin / name).chmod(0o755)

    def run(self, *command: str, **env: str) -> subprocess.CompletedProcess[str]:
        return self.execute(command, env=env)

    def execute(
        self,
        command: tuple[str, ...],
        *,
        env: dict[str, str] | None = None,
        input: str | None = None,
        cwd: Path | None = None,
    ) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            command,
            cwd=cwd or self.root,
            env={
                "PATH": f"{self.bin}:{os.environ['PATH']}",
                "HOME": str(self.home),
                "TMPDIR": str(self.tmp),
                "FAKE": str(self.fake),
                "GIT_CONFIG_NOSYSTEM": "1",
                "https_proxy": self.github.proxy,
                "CURL_CA_BUNDLE": str(self.github.ca),
                "GIT_SSL_CAINFO": str(self.github.ca),
                **(env or {}),
            },
            input=input,
            capture_output=True,
            text=True,
            check=False,
            timeout=60,
            start_new_session=True,
        )

    def ok(
        self, *command: str, input: str | None = None, cwd: Path | None = None
    ) -> None:
        result = self.execute(command, input=input, cwd=cwd)
        assert result.returncode == 0, result.stdout + result.stderr

    def store_credential(self, token: str = TOKEN) -> None:
        self.ok(
            "git",
            "config",
            "--global",
            "credential.https://github.com.helper",
            "store",
        )
        self.ok(
            "git",
            "credential",
            "approve",
            input=f"protocol=https\nhost=github.com\nusername=x\npassword={token}\n",
        )

    def release(self, version: str, text: str | None = None, **digests: str) -> None:
        self.github.releases[version] = text or asset_text(version, **digests)
        self.tag(f"{REGISTRY}/pulse:{version}", digests.get("pulse", PULSE))
        self.tag(f"{REGISTRY}/pulse-backup:{version}", digests.get("backup", BACKUP))

    def seen(self) -> str:
        return (self.fake / "seen").read_text()


@pytest.fixture
def github(tmp_path):
    folder = tmp_path / "github"
    folder.mkdir()
    stand_in = GitHub(folder, TOKEN)
    yield stand_in
    stand_in.close()


@pytest.fixture
def host(tmp_path, github):
    made = PrivateHost(tmp_path, github)
    made.release("v0.3.0")
    return made


# ---------------------------------------------------------------- reading the release


def test_a_private_repositorys_release_is_verified_with_gits_credential(host):
    host.store_credential()

    result = host.make("up")

    assert result.returncode == 0, result.stdout + result.stderr
    assert host.record() == (
        f"v0.3.0 pulse {REGISTRY}/pulse {PULSE}\n"
        f"v0.3.0 pulse-backup {REGISTRY}/pulse-backup {BACKUP}\n"
    )
    assert "curl:" not in result.stderr


def test_a_public_repository_is_read_without_the_credential(host, github):
    github.private = False
    host.store_credential("expired")

    assert host.run("deploy/release", "verify").returncode == 0

    assert {request.host for request in github.requests} == {WEB, STORAGE}
    assert github.authorized() == []


def test_the_credential_goes_to_githubs_api_only(host, github):
    host.store_credential()

    assert host.run("deploy/release", "verify").returncode == 0

    assert {request.host for request in github.authorized()} == {API}
    assert [r.path for r in github.requests if r.host == STORAGE] == [
        f"/v0.3.0/asset?sig={SIGNATURE}"
    ]


def test_a_file_github_sends_without_a_redirect_is_read_too(host, github):
    """GitHub documents both answers for a release's file."""
    host.store_credential()
    github.redirects = False

    assert host.run("deploy/release", "verify").returncode == 0

    assert {request.host for request in github.requests} == {WEB, API}


def test_the_storages_address_is_one_literal_address(host, github):
    """curl would read `{1,2}` and `[3-4]` as several addresses."""
    host.store_credential()
    github.signature = "{1,2}[3-4]"

    assert host.run("deploy/release", "verify").returncode == 0

    assert len([r for r in github.requests if r.host == STORAGE]) == 1


def test_the_storages_address_never_reaches_compose(host):
    """A variable the caller exported stays exported when the script assigns it."""
    host.store_credential()

    result = host.run("deploy/release", "compose", "up", answer="x", location="x")

    assert result.returncode == 0, result.stderr
    assert "docker compose" in host.seen()
    assert SIGNATURE not in host.seen().partition("docker compose")[2]


def test_the_accounts_curlrc_cannot_send_or_print_the_credential(host, github):
    host.store_credential()
    trace = host.home / "trace"
    (host.home / ".curlrc").write_text(
        f"location-trusted\nverbose\ntrace-ascii = {trace}\n"
    )

    result = host.run("deploy/release", "verify")

    assert result.returncode == 0, result.stderr
    assert {request.host for request in github.authorized()} == {API}
    assert TOKEN not in result.stdout + result.stderr
    assert not trace.exists() or TOKEN not in trace.read_text()


def test_the_credential_is_in_no_argument_environment_file_or_output(host):
    host.store_credential()

    result = host.run("sh", "-x", "deploy/release", "compose", "up")

    assert result.returncode == 0, result.stderr
    assert "docker compose" in host.seen()
    assert "/repos/acme/pulse/releases/tags/v0.3.0" in host.seen()
    for text in (result.stdout, result.stderr, host.seen(), host.record()):
        assert TOKEN not in text
    assert SIGNATURE not in host.seen()
    assert list(host.tmp.iterdir()) == []


@pytest.mark.parametrize("origin", [ORIGIN, "git@github.com:acme/pulse.git"])
def test_a_credential_kept_per_repository_is_found(host, origin):
    """`credential.useHttpPath`: git asks its helper with the repository's path."""
    host.ok("git", "config", "--global", "credential.useHttpPath", "true")
    host.ok("git", "config", "--global", "credential.helper", "store")
    other = "https://github.com/acme/other.git"
    for url, token in ((ORIGIN, TOKEN), (other, "github_pat_other")):
        answer = f"url={url}\nusername=x\npassword={token}\n"
        host.ok("git", "credential", "approve", input=answer)
    host.ok("git", "remote", "set-url", "origin", origin)

    assert host.run("deploy/release", "verify").returncode == 0


def test_the_shells_own_variables_never_choose_the_repository(host, github):
    host.store_credential()

    result = host.run(
        "deploy/release", "verify", repo="globex/other", origin="https://globex.example"
    )

    assert result.returncode == 0, result.stderr
    assert not [r for r in github.requests if "globex" in r.path]


# ---------------------------------------------------------------- refused, one message


def the_one_message(host: PrivateHost) -> str:
    stderr = refused(host.run("deploy/release", "verify"))
    lines = stderr.splitlines()
    assert len(lines) == 1, stderr
    assert host.record() == ""
    assert not [call for call in host.calls() if " pull " in call]
    return lines[0]


def test_without_a_credential_the_message_says_where_one_is_set_up(host, github):
    message = the_one_message(host)

    assert (
        "pulse v0.3.0: its release-images.txt cannot be read: check that v0.3.0 is a"
        " published release; if acme/pulse is private, this account has no GitHub"
        " credential for git (docs/DEPLOY.md, Private downloads)"
    ) in message
    assert github.authorized() == []


def test_a_helper_that_asks_the_terminal_is_never_waited_for(host):
    asked = host.home / "asked"
    askpass = host.bin / "askpass"
    askpass.write_text(f"#!/bin/sh\ntouch {asked}\necho typed\n")
    askpass.chmod(0o755)
    host.ok("git", "config", "--global", "core.askPass", str(askpass))

    message = refused(
        host.run("deploy/release", "verify", SSH_ASKPASS=str(askpass), DISPLAY=":0")
    )

    assert "this account has no GitHub credential" in message
    assert not asked.exists()


def test_a_refused_credential_is_named(host):
    host.store_credential("github_pat_expired")

    message = the_one_message(host)

    assert (
        "GitHub refused this account's credential (401): it is wrong, expired or"
        " revoked: replace it (docs/DEPLOY.md, Private downloads)"
    ) in message
    assert "github_pat_expired" not in message


@pytest.mark.parametrize("status", [401, 403])
def test_an_unpublished_version_is_not_blamed_on_the_credential_alone(
    host, github, status
):
    """On a public repository the credential is not needed, so it may well be old."""
    github.private = False
    github.releases.clear()
    github.answer = (status, {})
    host.store_credential("expired")

    assert (
        "check that v0.3.0 is a published release; if acme/pulse is private, GitHub"
    ) in the_one_message(host)


@pytest.mark.parametrize("status", [403, 429])
def test_a_forbidden_or_limited_credential_is_named(host, github, status):
    host.store_credential()
    github.answer = (status, {})

    assert (
        f"GitHub refused the request ({status}): the credential may not read"
        " acme/pulse's contents, or its hourly limit is used up"
    ) in the_one_message(host)


def test_a_credential_for_another_repository_or_no_release_is_named(host, github):
    host.store_credential()
    github.answer = (404, {})

    assert (
        "check that v0.3.0 is a published release, and that this account's GitHub"
        " credential can read acme/pulse"
    ) in the_one_message(host)


@pytest.mark.parametrize("status", [301, 302, 307, 308])
def test_a_moved_repository_is_never_followed_with_the_credential(host, github, status):
    host.store_credential()
    github.answer = (status, {"Location": f"https://{STORAGE}/elsewhere"})

    message = the_one_message(host)

    assert "acme/pulse has moved: git remote set-url origin <its new URL>" in message
    assert [r for r in github.requests if r.host == STORAGE] == []


def test_a_failure_at_github_is_not_blamed_on_the_credential(host, github):
    host.store_credential()
    github.answer = (503, {})

    message = the_one_message(host)

    assert "GitHub answered 503" in message
    assert "refused" not in message


@pytest.mark.parametrize("status", [302, 403])
def test_only_a_file_the_storage_sends_is_read(host, github, status):
    host.store_credential()
    github.storage_status = status

    assert f"GitHub's storage answered {status}: try again later" in the_one_message(
        host
    )


def test_without_jq_a_private_release_is_refused_naming_it(host):
    host.store_credential()
    (host.bin / "jq").write_text("#!/bin/sh\nexit 127\n")

    assert "jq is needed" in the_one_message(host)


@pytest.mark.parametrize(
    "changes",
    [
        {"assets": []},
        {"assets": [{"id": 100, "name": ASSET}, {"id": 101, "name": ASSET}]},
        {"assets": [{"id": "100/../../x", "name": ASSET}]},
        {"draft": True},
        {"tag_name": "v0.2.9"},
    ],
)
def test_a_release_without_exactly_one_published_file_is_refused(host, github, changes):
    host.store_credential()
    github.release_changes = changes

    assert (
        "v0.3.0's release on GitHub has no single release-images.txt: tell whoever"
        " cuts releases"
    ) in the_one_message(host)


def test_github_unreachable_is_said_as_before(host, github):
    github.close()

    stderr = refused(host.run("deploy/release", "verify"))

    assert "check the network, or that v0.3.0 is a published release" in stderr


# ---------------------------------------------------------------- the checks still hold


def test_a_private_release_is_checked_as_strictly_as_a_public_one(host, github):
    host.store_credential()

    github.releases["v0.3.0"] = asset_text("v0.2.9")
    assert "release-images.txt is not v0.3.0's" in the_one_message(host)

    github.releases["v0.3.0"] = asset_text("v0.3.0").replace("pulse ", "# ")
    assert "has no line for it" in the_one_message(host)

    github.releases["v0.3.0"] = asset_text("v0.3.0", pulse=OTHER)
    assert "names another image than the release published" in refused(
        host.run("deploy/release", "verify")
    )
    assert host.record() == ""


# ---------------------------------------------------------------- git, as DEPLOY.md says


def test_a_private_repository_is_cloned_then_upgraded(tmp_path, host, github):
    source = tmp_path / "source"
    (source / "deploy").mkdir(parents=True)
    for name in ("Makefile", "compose.release.yaml"):
        shutil.copy(ROOT / name, source / name)
    for name in ("release", "releases-without-metadata.txt"):
        shutil.copy2(ROOT / "deploy" / name, source / "deploy" / name)
    bare = github.folder / "pulse.git"

    def git(*arguments: str, cwd: Path = source) -> None:
        host.ok("git", *arguments, cwd=cwd)

    def cut(version: str) -> None:
        (source / "release").write_text(version)
        git("add", ".")
        git(
            *("-c", "user.name=alice", "-c", "user.email=alice@acme.example"),
            *("commit", "--quiet", "--message", version),
        )
        git("tag", version)
        git("push", "--quiet", str(bare), "HEAD:main", version)
        # The stand-in serves the repository's files (git's "dumb" protocol).
        git("update-server-info", cwd=bare)

    git("init", "--quiet", "--initial-branch=main")
    git("init", "--quiet", "--bare", "--initial-branch=main", str(bare))
    cut("v0.3.0")
    clone = ("git", "clone", "--branch", "v0.3.0", ORIGIN, "clone")
    no_prompt = {"GIT_TERMINAL_PROMPT": "0"}
    assert host.execute(clone, cwd=tmp_path, env=no_prompt).returncode != 0

    host.store_credential()
    host.ok(*clone, cwd=tmp_path)
    host.root = tmp_path / "clone"
    (host.root / ".env").write_text("PULSE_VERSION=v0.3.0\n")
    assert host.make("verify-release").returncode == 0

    cut("v0.3.1")
    host.release("v0.3.1", pulse=OTHER)
    host.ok("git", "fetch", "--tags", "origin")
    host.ok("git", "checkout", "v0.3.1")
    (host.root / ".env").write_text("PULSE_VERSION=v0.3.1\n")
    result = host.make("verify-release")

    assert result.returncode == 0, result.stderr
    assert f"v0.3.1 pulse {REGISTRY}/pulse {OTHER}\n" in host.record()
