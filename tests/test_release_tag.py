"""What follows a merge (docs/adr/0075): .github/release_due.py says which version the
push releases, and release-tag.yml tags it once the environment's approver said yes."""

import re
import subprocess
from pathlib import Path
from typing import Any

import pytest

from tests.release_repository import Repository, git
from tests.test_project_files import ROOT
from tests.test_release_workflow import needs, steps_using, workflow

REPOSITORY = "acme/pulse"
ENVIRONMENT = f"api repos/{REPOSITORY}/environments/release"
BRANCHES = f"{ENVIRONMENT}/deployment-branch-policies?per_page=100"
REVIEWERS = {"type": "required_reviewers", "reviewers": [{"type": "User"}]}
PROTECTED = {
    "protection_rules": [REVIEWERS, {"type": "branch_policy"}],
    "deployment_branch_policy": {
        "protected_branches": False,
        "custom_branch_policies": True,
    },
}
MAIN = {"name": "main", "type": "branch"}
MANIFEST = ".github/release-please-manifest.json"
NOTHING = "version=\napproval=false\n"


def only(*policies: dict[str, str]) -> dict[str, Any]:
    return {"total_count": len(policies), "branch_policies": list(policies)}


@pytest.fixture
def repository(tmp_path: Path) -> Repository:
    made = Repository(tmp_path, released="96.0.1")
    made.github_answers({ENVIRONMENT: PROTECTED, BRANCHES: only(MAIN)})
    return made


def due(
    repository: Repository, before: str, after: str = ""
) -> subprocess.CompletedProcess[str]:
    return repository.run(
        "python",
        ".github/release_due.py",
        before,
        after or repository.head(),
        GITHUB_REPOSITORY=REPOSITORY,
    )


# --- Which version ---------------------------------------------------------------


def test_the_release_commit_releases_its_number(repository):
    before = repository.head()
    after = repository.release_commit("96.1.0")

    result = due(repository, before)

    assert result.returncode == 0, result.stderr
    assert result.stdout == "version=96.1.0\napproval=true\n"
    released = git(repository.path, "rev-parse", "refs/tags/v96.0.1^{commit}")
    assert f"/compare/{released}...{after})" in result.stderr
    assert "_Review deployments_" in result.stderr


def test_any_other_push_releases_nothing_and_asks_github_nothing(repository):
    before = repository.head()
    repository.commit("feat: tags on a monitor", {"README.md": "x"})

    result = due(repository, before)

    assert (result.returncode, result.stdout) == (0, NOTHING)
    assert repository.github_was_asked() == []


@pytest.mark.parametrize(
    "message",
    [
        "feat: the page keeps its `<details>` open",
        "fix: x `<details><summary>9.9.8</summary>a</details>"
        "<details><summary>9.9.9</summary>b</details>`",
        "chore(main): release 9.9.9\n\nRelease-As: 9.9.9\n\n## [9.9.9]\nversion=9.9.9",
        "fix: $(touch ran) `touch ran` ::set-output name=version::9.9.9",
        "fix: " + "long " * 5_000,
    ],
    ids=["details", "two versions", "another number", "shell", "long"],
)
def test_a_commits_words_change_neither_the_number_nor_the_page(repository, message):
    before = repository.commit(message, {"README.md": "x"})
    after = repository.release_commit("96.1.0", message)

    result = due(repository, before)

    assert result.stdout == "version=96.1.0\napproval=true\n"
    assert "9.9.9" not in result.stderr
    assert "ran" not in {file.name for file in repository.path.iterdir()}
    # What the approver reads names the commit, and quotes nothing of it.
    assert after in result.stderr
    assert "details" not in result.stderr


def test_the_merge_that_brings_the_manifest_releases_nothing(repository):
    """It starts the workflow, and the commit before has no number to compare with."""
    git(repository.path, "rm", "--quiet", MANIFEST)
    before = repository.commit("before release pull requests")
    repository.commit("build: release pull requests", {MANIFEST: '{".": "96.0.1"}\n'})

    result = due(repository, before)

    assert (result.returncode, result.stdout) == (0, NOTHING), result.stderr
    assert "Nothing to release" in result.stderr


def test_a_run_started_again_after_the_tag_releases_nothing(repository):
    before = repository.head()
    repository.release_commit("96.1.0")
    repository.tag("96.1.0")

    assert due(repository, before).stdout == NOTHING


def test_a_number_taken_back_releases_nothing(repository):
    """Spent or declined: the revert puts the last release's number back."""
    before = repository.release_commit("96.1.0")
    git(repository.path, "revert", "--no-edit", "HEAD")

    assert due(repository, before).stdout == NOTHING


def test_a_number_whose_tag_is_on_another_commit_is_refused(repository):
    """Taken back after it was spent, and then used again: nothing would be tagged."""
    repository.release_commit("96.1.0")
    repository.tag("96.1.0")
    git(repository.path, "revert", "--no-edit", "HEAD")
    before = repository.head()
    repository.release_commit("96.1.0")

    assert_refused(due(repository, before), "already the tag of another commit")


def test_after_a_withdrawn_release_the_one_before_it_is_named(repository):
    repository.release_commit("96.1.0")
    repository.tag("96.1.0")
    withdrawn = {".github/withdrawn_releases.txt": "v96.1.0  # rolled back\n"}
    before = repository.commit("chore: v96.1.0 is withdrawn", withdrawn)
    repository.release_commit("96.1.1")

    result = due(repository, before)

    assert result.stdout == "version=96.1.1\napproval=true\n"
    assert "after v96.0.1:" in result.stderr
    named = 'PREVIOUS_RELEASE = "96.0.1"'
    assert named in (repository.path / "orgs/releases.py").read_text()


def test_a_pre_release_then_its_final_release(repository):
    before = repository.head()
    repository.release_commit("96.1.0-rc.1")
    assert "version=96.1.0-rc.1\n" in due(repository, before).stdout
    repository.tag("96.1.0-rc.1")

    before = repository.head()
    repository.release_commit("96.1.0")

    assert "version=96.1.0\n" in due(repository, before).stdout


def assert_refused(result: subprocess.CompletedProcess[str], why: str) -> None:
    assert result.returncode == 1
    assert result.stdout == ""
    assert why in result.stderr


def test_a_commit_someone_added_to_the_pull_request_is_refused(repository):
    before = repository.head()
    repository.release_commit("96.1.0")
    repository.commit("fix: one more", {"config/extra.py": "x = 1\n"})

    assert_refused(due(repository, before), "also changes config/extra.py")


def test_one_more_line_in_a_file_of_the_release_is_refused(repository):
    before = repository.head()
    repository.release_commit("96.1.0")
    settings = repository.path / "config" / "settings.py"
    repository.commit("x", {"config/settings.py": settings.read_text() + "DEBUG = 1\n"})

    assert_refused(due(repository, before), "is not what release_files.py 96.1.0")


def test_a_submodule_that_a_file_says_to_ignore_is_refused(repository):
    ignored = '[submodule "a"]\n\tpath = held\n\turl = x\n\tignore = all\n'
    before = repository.commit("x", {".gitmodules": ignored})
    (repository.path / "held").mkdir()
    held = f"160000,{before},held"
    git(repository.path, "update-index", "--add", "--cacheinfo", held)
    repository.release_commit("96.1.0")

    assert_refused(due(repository, before), "also changes held")


@pytest.mark.parametrize("version", ["96.0.0-rc.1", "95.9.9"])
def test_a_number_that_is_not_above_the_last_release_is_refused(repository, version):
    before = repository.head()
    repository.release_commit(version)

    assert_refused(due(repository, before), "is not above 96.0.1")


@pytest.mark.parametrize(
    "number", ["96.1.0\\nversion=9.9.9", "$(touch ran)", "v96.1.0"]
)
def test_a_number_that_is_no_version_is_refused(repository, number):
    before = repository.head()
    repository.commit("x", {MANIFEST: f'{{".": "{number}"}}\n'})

    assert_refused(due(repository, before), "is not a version")


# --- The approval ----------------------------------------------------------------


@pytest.mark.parametrize(
    "answers",
    [
        {},
        {ENVIRONMENT: {"protection_rules": [], "deployment_branch_policy": None}},
        {ENVIRONMENT: {**PROTECTED, "protection_rules": [{"type": "branch_policy"}]}},
        {
            ENVIRONMENT: {
                "protection_rules": [REVIEWERS],
                "deployment_branch_policy": None,
            }
        },
        {
            ENVIRONMENT: {
                **PROTECTED,
                "deployment_branch_policy": {
                    "protected_branches": True,
                    "custom_branch_policies": False,
                },
            },
        },
        {ENVIRONMENT: PROTECTED, BRANCHES: only()},
        {ENVIRONMENT: PROTECTED, BRANCHES: only({"name": "*", "type": "branch"})},
        {ENVIRONMENT: PROTECTED, BRANCHES: only({"name": "main", "type": "tag"})},
        {
            ENVIRONMENT: PROTECTED,
            BRANCHES: only(MAIN, {"name": "fix/*", "type": "branch"}),
        },
    ],
    ids=[
        "no environment",
        "nothing set",
        "no reviewer",
        "any branch",
        "protected branches",
        "no branch named",
        "a pattern for every branch",
        "a tag named main",
        "main and others",
    ],
)
def test_without_an_approval_nothing_is_tagged_and_an_admin_is_sent_to_the_readme(
    repository, answers
):
    repository.github_answers({BRANCHES: only(MAIN), **answers})
    before = repository.head()
    repository.release_commit("96.1.0")

    result = due(repository, before)

    assert result.stdout == "version=96.1.0\napproval=false\n"
    assert "nothing is tagged here" in result.stderr
    assert "README, Releases, _By hand_" in result.stderr


@pytest.mark.parametrize("call", [ENVIRONMENT, BRANCHES])
def test_an_environment_that_cannot_be_read_is_refused(repository, call):
    answers = {ENVIRONMENT: PROTECTED, BRANCHES: only(MAIN)}
    repository.github_answers({**answers, call: "gh: Server Error (HTTP 502)"})
    before = repository.head()
    repository.release_commit("96.1.0")

    assert_refused(due(repository, before), "HTTP 502")


# --- What the approver reads -----------------------------------------------------


def test_the_approver_sees_what_changed_under_github_since_the_last_release(repository):
    """Those files decide what runs beside the key, and nobody has to have read them."""
    workflows = repository.path / ".github" / "workflows"
    workflows.mkdir()
    changed = repository.commit(
        "docs: a word", {".github/workflows/release-tag.yml": "on: push\n"}
    )
    elsewhere = repository.commit("feat: tags on a monitor", {"README.md": "x"})
    before = repository.head()
    repository.release_commit("96.1.0")

    said = due(repository, before).stderr

    assert "A\t.github/workflows/release-tag.yml\n" in said
    assert f"https://github.com/{REPOSITORY}/commit/{changed}" in said
    assert elsewhere not in said
    assert "README.md" not in said
    assert "a word" not in said


def test_what_the_approver_sees_gives_no_command_and_no_name_that_can_be_taken(
    repository,
):
    """The page comes from the merged commit, so it cannot vouch for itself."""
    before = repository.head()
    repository.release_commit("96.1.0")

    said = due(repository, before).stderr

    assert "README, _Cutting one_, step 2" in said
    assert "```bash" not in said
    assert "git " not in said
    addresses = re.findall(r"https://\S+/(?:compare|commit)/([^)\s]+)", said)
    assert addresses
    for address in addresses:
        assert re.fullmatch(r"[0-9a-f]{40}(\.\.\.[0-9a-f]{40})?", address), address


def test_a_file_name_cannot_add_text_to_what_the_approver_reads(repository):
    before = repository.commit("x", {".github/a\n```\n**approve**": "x"})
    repository.release_commit("96.1.0")

    said = due(repository, before).stderr

    assert "**approve**" in said
    assert "\n**approve**" not in said


# --- The workflow ----------------------------------------------------------------


def release_tag() -> Any:
    return workflow("release-tag.yml")


def test_only_a_push_to_main_that_changes_the_manifest_starts_it():
    """An ordinary merge starts no run, so it waits for nobody."""
    assert release_tag()["on"] == {"push": {"branches": ["main"], "paths": [MANIFEST]}}
    assert "concurrency" not in release_tag(), "a waiting release would be cancelled"


def test_the_tag_waits_for_the_check_and_for_the_environments_approval():
    jobs = release_tag()["jobs"]

    assert set(jobs) == {"check", "tag"}
    assert needs(jobs["tag"]) == {"check"}
    assert jobs["tag"]["environment"] == "release"
    assert jobs["tag"]["if"] == (
        "needs.check.outputs.version != '' && needs.check.outputs.approval == 'true'"
    )


def test_the_key_is_in_the_approved_job_only_beside_no_code_of_the_repository():
    workflow_ = release_tag()
    text = (ROOT / ".github/workflows/release-tag.yml").read_text()
    tag = workflow_["jobs"]["tag"]
    (checkout,) = steps_using(tag, "actions/checkout")
    (run,) = [step for step in tag["steps"] if "run" in step]

    assert text.count("secrets.") == 1
    assert checkout["with"] == {"ssh-key": "${{ secrets.RELEASE_TAG_KEY }}"}
    assert len(tag["steps"]) == 2
    assert {line.split()[0] for line in run["run"].splitlines()} == {"git"}


def test_no_job_can_write_with_the_workflows_own_token():
    workflow_ = release_tag()

    assert workflow_["permissions"] == {"contents": "read"}
    assert workflow_["jobs"]["check"]["permissions"] == {
        "contents": "read",
        "actions": "read",
    }
    assert "permissions" not in workflow_["jobs"]["tag"]


def test_no_other_workflow_names_the_environment_or_its_key():
    others = [
        file.name
        for file in (ROOT / ".github" / "workflows").glob("*.yml")
        if "RELEASE_TAG_KEY" in (text := file.read_text())
        or "environment: release" in text
    ]

    assert others == ["release-tag.yml"]


def test_the_tag_names_the_checked_commit_even_when_main_moved_on(repository):
    released = repository.release_commit("96.1.0")
    repository.commit("feat: merged while it waited", {"README.md": "x"})
    (run,) = [s for s in release_tag()["jobs"]["tag"]["steps"] if "run" in s]

    result = repository.run(
        "bash", "-e", "-c", run["run"], VERSION="96.1.0", GITHUB_SHA=released
    )

    assert result.returncode == 0, result.stderr
    assert repository.on_origin("v96.1.0^{commit}") == released
