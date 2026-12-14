"""The release the weekly scan checks (docs/adr/0053, D8): the newest version tag HEAD
contains, HEAD's own tag included, that is not a pre-release, not withdrawn and at or
above the compat floor. Prints `tag=<tag>` and `backup=<true|false>` (whether that
release published pulse-backup) for $GITHUB_OUTPUT; fails when there is none.

    python .github/released_tag.py
"""

import runpy
import subprocess
import sys
from pathlib import Path

COMPAT = runpy.run_path(str(Path(__file__).with_name("compat_baseline.py")))
# The first release that published pulse-backup beside pulse.
FIRST_WITH_BACKUP = (0, 3, 0)


def withdrawn_tags() -> set[str]:
    return set(COMPAT["withdrawn"](COMPAT["WITHDRAWN"]))


def _git(*args: str) -> str:
    return subprocess.run(
        ["git", *args], capture_output=True, text=True, check=True
    ).stdout


def main() -> int:
    tags = _git("tag", "--merged", "HEAD", "--list", "v*").split()
    tag = COMPAT["baseline"](tags, withdrawn_tags())
    if tag is None:
        print("no release to scan: no version tag on main yet", file=sys.stderr)
        return 1
    backup = COMPAT["parse"](tag) >= FIRST_WITH_BACKUP
    print(f"tag={tag}")
    print(f"backup={str(backup).lower()}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
