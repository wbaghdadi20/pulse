"""Before release-please runs (release-pull-request.yml, docs/adr/0075): whether it may,
and the text of its own pull request put out of its way.

release-please reads that text back as HTML, and it holds the commits' own words: one
`<details>` in a commit's subject stops every later run. So its open pull request gets
a text without any, which the run replaces, and a merged one loses the label it is found
by. Prints `ready=<true|false>` for $GITHUB_OUTPUT:

    python .github/release_pull_request.py
"""

import json
import os
import runpy
import subprocess
import sys
from datetime import UTC, datetime
from pathlib import Path

FILES = runpy.run_path(str(Path(__file__).with_name("release_files.py")))

LABEL = "autorelease: pending"
# release-please looks for the two rules, and finds no release between them.
REBUILT = "This text is being written again. If it stays, the workflow failed.\n\n---\n\n---\n"
# GITHUB_TOKEN has 1,000 requests an hour for the whole repository, and release-please
# needs up to one for each commit since the last release. A run that a merge started
# leaves enough for one more, started by hand to release; both leave some for the rest.
FOR_THE_REST = 100
MOST = 1000 - FOR_THE_REST


class Refused(Exception):
    """release-please does not run: the reason is the message."""


def _run(*args: str) -> str:
    result = subprocess.run(args, capture_output=True, text=True, check=False)
    if result.returncode != 0:
        raise Refused(f"{' '.join(args[:3])} failed: {result.stderr.strip()}")
    return result.stdout


def too_few_requests(commits: int, *, runs: int) -> str:
    """Why `runs` runs do not fit into what is left of this hour; empty if they do."""
    left = json.loads(_run("gh", "api", "rate_limit"))["resources"]["core"]
    if left["remaining"] >= min(runs * commits + FOR_THE_REST, MOST):
        return ""
    again = datetime.fromtimestamp(left["reset"], UTC).strftime("%H:%M UTC")
    return (
        f"The release pull request is not up to date: GitHub allows {left['remaining']} "
        f"more requests until {again}, too few for {commits} commits"
    )


def put_the_text_away(repository: str, branch: str) -> None:
    owner = repository.partition("/")[0]
    found = json.loads(
        _run(
            "gh",
            "api",
            f"repos/{repository}/pulls?head={owner}:{branch}&state=all&per_page=100",
        )
    )
    for pull in found:
        number = pull["number"]
        if pull["state"] == "open":
            path = f"repos/{repository}/pulls/{number}"
            _run("gh", "api", "-X", "PATCH", path, "-f", f"body={REBUILT}")
        elif LABEL in {label["name"] for label in pull["labels"]}:
            path = f"repos/{repository}/issues/{number}/labels/autorelease:%20pending"
            _run("gh", "api", "-X", "DELETE", path)


def main() -> int:
    version = json.loads((FILES["ROOT"] / FILES["MANIFEST"]).read_text())["."]
    try:
        if not _run("git", "tag", "--list", f"v{version}").strip():
            print("ready=false")
            print(
                f"v{version} is merged and has no tag yet: the next release waits for it.",
                file=sys.stderr,
            )
            return 0
        commits = int(_run("git", "rev-list", "--count", f"v{version}..HEAD"))
        by_hand = os.environ["GITHUB_EVENT_NAME"] == "workflow_dispatch"
        if why := too_few_requests(commits, runs=1 if by_hand else 2):
            if by_hand:
                raise Refused(why)
            print("ready=false")
            print(f"::notice::{why}. To release, run this by hand.", file=sys.stderr)
            return 0
        put_the_text_away(os.environ["GITHUB_REPOSITORY"], os.environ["BRANCH"])
    except Refused as refused:
        print(f"::error::{refused}.", file=sys.stderr)
        return 1
    print("ready=true")
    return 0


if __name__ == "__main__":
    sys.exit(main())
