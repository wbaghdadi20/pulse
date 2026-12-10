"""What keeps third-party code pinned, watched and scanned (docs/adr/0043)."""

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
WORKFLOWS = sorted((ROOT / ".github" / "workflows").glob("*.yml"))

USES = re.compile(r"^\s*(?:-\s+)?uses:\s*(?P<ref>\S+)(?:\s+#\s*(?P<comment>.*?))?\s*$")
ACTION_BY_COMMIT = re.compile(r"[\w.-]+/[\w.-]+(?:/[\w./-]+)?@[0-9a-f]{40}")
IMAGE_BY_DIGEST = re.compile(r"docker://\S+@sha256:[0-9a-f]{64}")
RELEASE = re.compile(r"v\d+\.\d+\.\d+")


def test_every_action_is_pinned_to_a_commit_with_its_version():
    """A tag can be moved to other code; a commit cannot. The comment is what Dependabot updates with it."""
    unpinned = []
    for workflow in WORKFLOWS:
        for number, line in enumerate(workflow.read_text().splitlines(), start=1):
            match = USES.match(line)
            if not match or match["ref"].startswith("./"):
                continue
            if IMAGE_BY_DIGEST.fullmatch(match["ref"]):
                continue
            if ACTION_BY_COMMIT.fullmatch(match["ref"]) and RELEASE.fullmatch(
                match["comment"] or ""
            ):
                continue
            unpinned.append(f"{workflow.name}:{number}: {line.strip()}")

    assert WORKFLOWS
    assert not unpinned, (
        "Pin each action as `owner/repo@<40-hex commit> # vX.Y.Z` (docker:// images by @sha256:):\n"
        + "\n".join(unpinned)
    )
