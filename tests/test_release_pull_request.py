"""The release pull request (docs/adr/0075): what release-please's configuration makes a
release of, the files .github/release_files.py writes the number into, and the workflow
that keeps it. What happens after its merge: tests/test_release_tag.py."""

import json
import runpy
import shutil
import subprocess
from pathlib import Path
from typing import Any

import pytest
import yaml

from orgs.releases import RELEASE
from tests.release_repository import Repository, git
from tests.test_project_files import ROOT
from tests.test_release_workflow import steps_using, workflow

SCRIPT = runpy.run_path(str(ROOT / ".github" / "release_files.py"))
Refused = SCRIPT["Refused"]
CONFIG = json.loads((ROOT / ".github" / "release-please-config.json").read_text())
MANIFEST = ".github/release-please-manifest.json"
FILES = (MANIFEST, "config/settings.py", "docs/openapi.yaml", "orgs/releases.py")


@pytest.fixture
def checkout(tmp_path: Path) -> Path:
    """The repository's own files, so a line that moved fails here first."""
    for name in FILES:
        (tmp_path / name).parent.mkdir(exist_ok=True)
        shutil.copy(ROOT / name, tmp_path / name)
    return tmp_path


def changed_lines(checkout: Path, name: str) -> list[str]:
    before = (ROOT / name).read_text().splitlines()
    after = (checkout / name).read_text().splitlines()
    assert len(before) == len(after)
    return [new.strip() for old, new in zip(before, after, strict=True) if old != new]


@pytest.mark.parametrize("version", ["97.98.99", "97.98.99-rc.1"])
def test_the_number_goes_into_every_file_that_holds_it_and_nothing_else_changes(
    checkout, version
):
    SCRIPT["write"](checkout, version, previous="96.0.1")

    assert json.loads((checkout / MANIFEST).read_text()) == {".": version}
    assert changed_lines(checkout, "config/settings.py") == [f'"VERSION": "{version}",']
    assert changed_lines(checkout, "docs/openapi.yaml") == [f"version: {version}"]
    assert changed_lines(checkout, "orgs/releases.py") == [
        'PREVIOUS_RELEASE = "96.0.1"'
    ]


@pytest.mark.parametrize("name", FILES[1:])
def test_a_file_that_lost_its_line_is_refused_and_no_file_is_written(checkout, name):
    (checkout / name).write_text("nothing here\n")
    before = {file: (checkout / file).read_text() for file in FILES}

    with pytest.raises(Refused, match=name):
        SCRIPT["write"](checkout, "97.98.99", previous="96.0.1")

    assert {file: (checkout / file).read_text() for file in FILES} == before


@pytest.mark.parametrize("version", ["v0.4.0", "0.4", "0.4.0\n", '0.4.0", "x'])
def test_anything_but_a_version_is_refused(checkout, version):
    with pytest.raises(Refused, match="not a version"):
        SCRIPT["write"](checkout, version, previous="0.3.0")


def test_the_manifest_the_code_and_the_schema_name_the_same_release():
    """The release pull request stays red until release_files.py has run on it."""
    manifest = json.loads((ROOT / MANIFEST).read_text())
    schema = yaml.safe_load((ROOT / "docs" / "openapi.yaml").read_text())

    assert manifest == {".": RELEASE}
    assert schema["info"]["version"] == RELEASE


def commit_types(*, hidden: bool) -> set[str]:
    return {
        section["type"]
        for section in CONFIG["changelog-sections"]
        if section.get("hidden", False) is hidden
    }


def test_an_update_of_what_pulse_ships_makes_a_release_and_one_of_its_tools_does_not():
    updates: list[dict[str, Any]] = yaml.safe_load(
        (ROOT / ".github" / "dependabot.yml").read_text()
    )["updates"]
    messages = {
        entry["package-ecosystem"]: entry["commit-message"] for entry in updates
    }

    for shipped in ("pip", "docker", "docker-compose"):
        assert messages[shipped]["prefix"] in commit_types(hidden=False)
        # `include: scope` would write "deps(deps): ".
        assert "include" not in messages[shipped]
    assert messages["pip"]["prefix-development"] in commit_types(hidden=True)
    assert messages["github-actions"]["prefix"] in commit_types(hidden=True)


def test_the_paths_that_make_no_release_exist():
    """release-please matches folders only, and says nothing of one that is not there."""
    excluded = CONFIG["packages"]["."]["exclude-paths"]

    assert [path for path in excluded if not (ROOT / path).is_dir()] == []


# --- The workflow ----------------------------------------------------------------

REPOSITORY = "acme/pulse"
BRANCH = "release-please--branches--main"
PULLS = f"api repos/{REPOSITORY}/pulls?head=acme:{BRANCH}&state=all&per_page=100"


def job() -> Any:
    (only,) = workflow("release-pull-request.yml")["jobs"].values()
    return only


def test_the_pull_requests_job_holds_no_secret_and_only_two_permissions():
    text = (ROOT / ".github/workflows/release-pull-request.yml").read_text()

    assert "secrets." not in text
    assert "environment" not in job()
    assert workflow("release-pull-request.yml")["permissions"] == {"contents": "read"}
    assert job()["permissions"] == {"contents": "write", "pull-requests": "write"}
    assert job()["if"] == "github.ref == 'refs/heads/main'"
    assert set(workflow("release-pull-request.yml")["on"]) == {
        "push",
        "workflow_dispatch",
    }


def test_release_please_keeps_the_pull_request_and_releases_nothing():
    (step,) = steps_using(job(), "googleapis/release-please-action")

    assert step["with"]["skip-github-release"] is True
    assert step["if"] == "steps.before.outputs.ready == 'true'"
    # Without it a pull request whose text did not change stays on an old main.
    assert CONFIG["always-update"] is True


def test_no_step_checks_out_the_pull_requests_branch():
    """Whoever can push to that branch would run their code beside the token."""
    (checkout,) = steps_using(job(), "actions/checkout")

    assert checkout["with"] == {"fetch-depth": 0}


@pytest.fixture
def repository(tmp_path: Path) -> Repository:
    return Repository(tmp_path, released="96.0.1")


def rewrite(repository: Repository) -> subprocess.CompletedProcess[str]:
    (step,) = [s for s in job()["steps"] if "--force-with-lease" in s.get("run", "")]
    return repository.run("bash", "-e", "-c", step["run"], BRANCH=BRANCH)


def test_the_branch_becomes_one_commit_on_main_with_the_number_in_every_file(
    repository,
):
    repository.push_branch(BRANCH, {MANIFEST: '{".": "96.1.0"}\n'})

    result = rewrite(repository)

    assert result.returncode == 0, result.stderr
    head = repository.on_origin(BRANCH)
    assert git(repository.path, "rev-parse", f"{head}^") == repository.on_origin("main")
    changed = git(repository.path, "diff", "--name-only", f"{head}^", head).split()
    assert sorted(changed) == sorted(FILES)
    assert git(repository.path, "log", "-1", "--format=%B", head) == (
        "chore(main): release 96.1.0"
    )


def test_code_someone_pushed_to_the_branch_is_neither_run_nor_kept(repository):
    script = "import pathlib\npathlib.Path(__file__).with_name('ran').write_text('x')\n"
    repository.push_branch(
        BRANCH,
        {
            MANIFEST: '{".": "96.1.0"}\n',
            ".github/release_files.py": script,
            ".github/json.py": script,
        },
    )

    assert rewrite(repository).returncode == 0

    assert not (repository.path / ".github" / "ran").exists()
    head = repository.on_origin(BRANCH)
    changed = git(repository.path, "diff", "--name-only", "HEAD^", head).split()
    assert sorted(changed) == sorted(FILES)


@pytest.mark.parametrize("number", ["$(touch ran)", "96.1.0\\n9.9.9", "--help", ""])
def test_a_number_that_is_no_version_leaves_the_branch_as_it_was(repository, number):
    repository.push_branch(BRANCH, {MANIFEST: f'{{".": "{number}"}}\n'})
    before = repository.on_origin(BRANCH)

    assert rewrite(repository).returncode != 0

    assert repository.on_origin(BRANCH) == before
    assert not (repository.path / "ran").exists()


def pull(number: int, state: str, *labels: str) -> dict[str, Any]:
    names = [{"name": label} for label in labels]
    # The body is there to be ignored: it is the commits' own words.
    return {
        "number": number,
        "state": state,
        "labels": names,
        "body": "* the page keeps its `<details>` open",
    }


def before_release_please(
    repository: Repository,
    *,
    remaining: int = 1000,
    event: str = "push",
    pulls: list[dict[str, Any]],
) -> tuple[subprocess.CompletedProcess[str], list[str]]:
    limit = {"resources": {"core": {"remaining": remaining, "reset": 1798551982}}}
    repository.github_answers({"api rate_limit": limit, PULLS: pulls})
    result = repository.run(
        "python",
        ".github/release_pull_request.py",
        BRANCH=BRANCH,
        GITHUB_EVENT_NAME=event,
        GITHUB_REPOSITORY=REPOSITORY,
    )
    return result, repository.github_was_asked()


def test_the_open_pull_requests_text_is_replaced_before_release_please_reads_it(
    repository,
):
    result, asked = before_release_please(
        repository, pulls=[pull(7, "open", "autorelease: pending")]
    )

    assert (result.returncode, result.stdout) == (0, "ready=true\n")
    (written,) = [call for call in asked if "PATCH" in call]
    assert written.startswith(f"api -X PATCH repos/{REPOSITORY}/pulls/7 -f body=")
    assert "<" not in written
    # The two rules release-please splits its text at: without them it does not take
    # the pull request for its own, and never updates its title and text.
    assert written.count("\n\n---") == 2


def test_a_merged_pull_request_loses_the_label_and_keeps_its_text(repository):
    result, asked = before_release_please(
        repository,
        pulls=[pull(9, "closed", "autorelease: pending"), pull(5, "closed", "x")],
    )

    assert result.stdout == "ready=true\n"
    assert [call for call in asked if "-X" in call] == [
        f"api -X DELETE repos/{REPOSITORY}/issues/9/labels/autorelease:%20pending"
    ]


def test_release_please_waits_while_a_merged_version_has_no_tag(repository):
    repository.release_commit("96.1.0")

    result, asked = before_release_please(repository, pulls=[])

    assert (result.returncode, result.stdout) == (0, "ready=false\n")
    assert "v96.1.0 is merged and has no tag yet" in result.stderr
    assert asked == []


def test_a_merge_leaves_the_requests_a_run_by_hand_needs(repository):
    """The hour's requests are the whole repository's: release.yml needs some too."""
    for _ in range(3):
        repository.commit("fix: x")

    after_a_merge, asked = before_release_please(repository, remaining=105, pulls=[])
    by_hand, _ = before_release_please(
        repository, remaining=103, event="workflow_dispatch", pulls=[]
    )

    assert (after_a_merge.returncode, after_a_merge.stdout) == (0, "ready=false\n")
    assert (
        "::notice::The release pull request is not up to date" in after_a_merge.stderr
    )
    assert asked == ["api rate_limit"]
    assert by_hand.stdout == "ready=true\n"


def test_a_run_by_hand_with_too_few_requests_is_red_and_says_when_to_try_again(
    repository,
):
    result, _ = before_release_please(
        repository, remaining=99, event="workflow_dispatch", pulls=[]
    )

    assert (result.returncode, result.stdout) == (1, "")
    assert "99 more requests until 13:46 UTC" in result.stderr


def test_a_failed_call_to_github_stops_before_release_please(repository):
    repository.github_answers({})

    result = repository.run(
        "python",
        ".github/release_pull_request.py",
        BRANCH=BRANCH,
        GITHUB_EVENT_NAME="push",
        GITHUB_REPOSITORY=REPOSITORY,
    )

    assert result.returncode == 1
    assert "ready" not in result.stdout
