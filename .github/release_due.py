"""What a push to main releases (docs/adr/0075): nothing, or the version its one commit
wrote into the files of release_files.py. The number is read from those files only,
never from a commit's message or a pull request's text. release-tag.yml runs it on the
pushed commit, checked out with every tag:

    python .github/release_due.py <commit before the push> <pushed commit>

Prints `version=<number or nothing>` and `approval=<true|false>` for $GITHUB_OUTPUT:
whether the environment `release` waits for someone's approval and takes `main` only, so
that its job may run. What a person needs before approving goes to stderr and
$GITHUB_STEP_SUMMARY. A commit that is not exactly a release is refused (exit 1), and
nothing is tagged.
"""

import json
import os
import runpy
import subprocess
import sys
from pathlib import Path
from typing import Any

FILES = runpy.run_path(str(Path(__file__).with_name("release_files.py")))
COMPAT = FILES["COMPAT"]
MANIFEST: str = FILES["MANIFEST"]
Refused = FILES["Refused"]

# What is in it decides what runs beside the key.
WORKFLOWS = ".github"


def _git(*args: str) -> str:
    return str(COMPAT["_git"](*args))


def _changed(what: str, before: str, after: str, *paths: str) -> list[str]:
    # .gitmodules can say that a change of a submodule is not shown.
    shown = ("--no-renames", "--ignore-submodules=none", what)
    return _git("diff", *shown, before, after, "--", *paths).splitlines()


def _texts(commit: str) -> dict[str, str]:
    return {name: _git("show", f"{commit}:{name}") for name in FILES["FILES"]}


def _tagged(version: str) -> str:
    return _git("rev-parse", f"refs/tags/v{version}^{{commit}}").strip()


def _number(texts: dict[str, str]) -> str:
    version = str(json.loads(texts[MANIFEST])["."])
    if FILES["VERSION"].fullmatch(version) is None:
        raise Refused(f"{version!r} is not a version")
    return version


def _core(version: str) -> tuple[int, ...]:
    """0.4.0-rc.1 counts as 0.4.0."""
    return tuple(int(part) for part in version.partition("-")[0].split("."))


def due(before: str, after: str) -> tuple[str, str] | None:
    """The version to release and the release before it; None when there is none."""
    if not _git("ls-tree", "--name-only", before, MANIFEST):
        return None
    old, new = _texts(before), _texts(after)
    if new[MANIFEST] == old[MANIFEST]:
        return None
    was, version = _number(old), _number(new)
    if _git("tag", "--list", f"v{version}"):
        taken_back = _core(version) < _core(was)
        if not taken_back and _tagged(version) != after:
            raise Refused(f"v{version} is already the tag of another commit")
        return None
    previous = FILES["last_release"]()
    if new != FILES["rewritten"](old, version, previous=previous):
        raise Refused(
            f"{after} is not what release_files.py {version} writes after v{previous}"
        )
    changed = set(_changed("--name-only", before, after))
    if extra := sorted(changed - set(FILES["FILES"])):
        raise Refused(f"the push also changes {', '.join(extra)}")
    if _core(version) <= _core(previous):
        raise Refused(f"{version} is not above {previous}, the last release")
    return version, previous


def _environment(repository: str, path: str = "") -> dict[str, Any] | None:
    result = subprocess.run(
        ["gh", "api", f"repos/{repository}/environments/release{path}"],
        capture_output=True,
        text=True,
        check=False,
    )
    if result.returncode != 0:
        if "(HTTP 404)" in result.stderr:
            return None
        raise Refused(f"the environment could not be read: {result.stderr.strip()}")
    return dict(json.loads(result.stdout))


def approval_is_required(repository: str) -> bool:
    """Whether the environment has an approver and takes runs on `main` only. GitHub makes
    one that does not exist when a job names it, and such a one lets every run through."""
    environment = _environment(repository)
    if environment is None:
        return False
    rules = {rule["type"] for rule in environment["protection_rules"]}
    policy = environment["deployment_branch_policy"] or {}
    if "required_reviewers" not in rules or not policy.get("custom_branch_policies"):
        return False
    named = _environment(repository, "/deployment-branch-policies?per_page=100") or {}
    branches = [(it["name"], it["type"]) for it in named.get("branch_policies", [])]
    return branches == [("main", "branch")]


def what_to_read(previous: str, commit: str, *, repository: str) -> list[str]:
    """What changed under .github/ since the last release: the approver has to know it."""
    released = _tagged(previous)
    commits = _git(
        "log", "--full-history", "--format=%H", f"{released}..{commit}", "--", WORKFLOWS
    )
    return [
        f"**Before you release it, read what changed under `{WORKFLOWS}/` since "
        f"v{previous}**: these files decide what runs beside the key that makes the tag. "
        "A changed workflow could have changed this page too, so read them in a checkout, "
        "with the commands of README, _Cutting one_, step 2.",
        "",
        # git quotes a name that holds a line break, so none can end the block.
        "```text",
        *_changed("--name-status", released, commit, WORKFLOWS),
        "```",
        "",
        "Commits:",
        "",
        *(
            f"- [{it}](https://github.com/{repository}/commit/{it})"
            for it in commits.split()
        ),
        "",
    ]


def summary(
    version: str, previous: str, commit: str, *, repository: str, approval: bool
) -> str:
    held = f"https://github.com/{repository}/compare/{_tagged(previous)}...{commit}"
    lines = [
        f"**v{version}** would be released, after v{previous}: [what it holds]({held}).",
        "",
        f"The commit is {commit}. It changes the release's number and nothing else; "
        f"everything merged since v{previous} is released with it.",
        "",
        *what_to_read(previous, commit, repository=repository),
    ]
    if approval:
        lines += [
            "The job _tag_ waits for approval: _Review deployments_, on this page."
        ]
    else:
        lines += [
            "The environment _release_ does not ask for an approval, or takes other "
            "branches than `main` (docs/DEVELOPMENT.md, _The release approval_), so "
            "nothing is tagged here. An admin of the repository tags it: README, "
            "Releases, _By hand_.",
        ]
    return "\n".join(lines) + "\n"


def _tell(text: str) -> None:
    print(text, file=sys.stderr)
    if path := os.environ.get("GITHUB_STEP_SUMMARY"):
        with open(path, "a") as step_summary:
            step_summary.write(text + "\n")


def main(argv: list[str]) -> int:
    before, after = argv
    repository = os.environ["GITHUB_REPOSITORY"]
    try:
        found = due(before, after)
        approval = found is not None and approval_is_required(repository)
    except Refused as refused:
        _tell(
            f"Nothing is released: {refused}. README, Releases, _Cutting one_, step 3, "
            "says how to take the number back."
        )
        return 1
    print(f"version={found[0] if found else ''}")
    print(f"approval={str(approval).lower()}")
    if found is None:
        _tell(
            "Nothing to release: the number is new here, did not change, or has its tag."
        )
    else:
        _tell(summary(*found, after, repository=repository, approval=approval))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
