"""What the compat baseline must contain for this code to be released (docs/adr/0041).

The baseline is the release a rollback returns to. Code that writes something only
a later release can read ships after that release, never with it: each entry is a
file the reading release brings, and why the writer needs it. The compat job runs
this with its baseline and fails while one is missing, so the writer cannot reach
a release that could be rolled back to code that misreads what it wrote:

    python .github/compat_needs.py <baseline tag or commit>
"""

import subprocess
import sys
from collections.abc import Callable

NEEDED = {
    "monitors/migrations/0032_check_outcome_allows_invalid.py": (
        "the readers of the outcome invalid, which this code writes: a release "
        "without them counts an invalid check as up (docs/adr/0057, Two releases)"
    ),
}


def missing(has: Callable[[str], bool]) -> list[str]:
    return [f"{path}: {why}" for path, why in NEEDED.items() if not has(path)]


def _in(tag: str) -> Callable[[str], bool]:
    def has(path: str) -> bool:
        found = subprocess.run(
            ["git", "cat-file", "-e", f"{tag}:{path}"], capture_output=True
        )
        return found.returncode == 0

    return has


def main(tag: str) -> int:
    problems = missing(_in(tag))
    for problem in problems:
        print(f"{tag} lacks {problem}", file=sys.stderr)
    if problems:
        print(
            "Release one that has them first, then this code; if that release was "
            "withdrawn, the next one ships without the writer.",
            file=sys.stderr,
        )
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1]))
