"""The release CI's compat job compares this commit with (docs/adr/0041): the newest
version tag the commit contains, other than its own, at or above COMPAT_FLOOR, and
not withdrawn (WITHDRAWN: a release rolled back in production, so the one before it
is what runs). COMPAT_BASELINE, when set, names the baseline instead: a tag or a
commit, whose image is then built from source. On a version bump, the release
orgs/releases.py says this code was proven against (PREVIOUS_RELEASE) must be the
baseline: migrate_all refuses a database that never ran it. A breaking API change is
allowed when the version is on a new line, or when a commit since the baseline is
marked breaking as Conventional Commits mark it (the 2026-12-18 amendment). Prints
`tag=<tag, commit or nothing>`, `build=<true|false>` and `breaking_allowed=<true|false>`
for $GITHUB_OUTPUT, and a sentence to stderr and $GITHUB_STEP_SUMMARY:

    python .github/compat_baseline.py
"""

import os
import re
import subprocess
import sys
from pathlib import Path

SCHEMA = Path(__file__).resolve().parent.parent / "docs" / "openapi.yaml"
RELEASES = Path(__file__).resolve().parent.parent / "orgs" / "releases.py"
WITHDRAWN = Path(__file__).resolve().parent / "withdrawn_releases.txt"
# v0.1.0 has no organizations: migrate_all refuses its database, so no release
# before this one can run against a newer schema.
COMPAT_FLOOR = (0, 2, 0)
RELEASE = re.compile(r"v(\d+)\.(\d+)\.(\d+)")
# A tag or a commit: never an option to git, never a second output line.
GIVEN = re.compile(r"[0-9A-Za-z._/][0-9A-Za-z._/-]*")
PREVIOUS = re.compile(r'^PREVIOUS_RELEASE = "([^"]*)"$', re.MULTILINE)
# Conventional Commits 1.0: `type!: ` or `type(scope)!: ` first, or a footer line.
MARKED_HEADER = re.compile(r"\w+(\([^)]+\))?!: ")
MARKED_FOOTER = re.compile(r"^BREAKING[ -]CHANGE: ", re.MULTILINE)

Version = tuple[int, int, int]


def parse(tag: str) -> Version | None:
    """A release's version; None for a pre-release or anything else."""
    found = RELEASE.fullmatch(tag)
    if found is None:
        return None
    major, minor, patch = map(int, found.groups())
    return major, minor, patch


def baseline(tags: list[str], withdrawn: set[str]) -> str | None:
    releases = [
        (version, tag)
        for tag in tags
        if (version := parse(tag)) is not None
        and version >= COMPAT_FLOOR
        and tag not in withdrawn
    ]
    return max(releases)[1] if releases else None


def withdrawn(path: Path) -> set[str]:
    """One tag per line; # starts a comment."""
    lines = (line.split("#")[0].strip() for line in path.read_text().splitlines())
    return {line for line in lines if line}


def breaking_allowed(base_schema: str, head_schema: str) -> bool:
    """Semver: below 1.0 a new minor may break, from 1.0 on only a new major."""
    base = _version(base_schema)
    head = _version(head_schema)
    if base[0] == 0:
        return head[:2] > base[:2]
    return head[0] > base[0]


def marked_breaking(message: str) -> bool:
    header, _, body = message.partition("\n")
    return bool(MARKED_HEADER.match(header) or MARKED_FOOTER.search(body))


def first_marked(log: str) -> str | None:
    """`<short sha> <subject>` of the first commit marked breaking, from
    `git log --reverse --format=%h %B%x00`."""
    for record in log.split("\0"):
        sha, _, message = record.strip("\n").partition(" ")
        if marked_breaking(message):
            subject = message.partition("\n")[0]
            return f"{sha} {subject}"
    return None


def _stated(schema: str) -> str:
    import yaml  # release_files.py reads the tags with this script, without PyYAML.

    return str(yaml.safe_load(schema)["info"]["version"])


def _version(schema: str) -> Version:
    stated = _stated(schema)
    found = parse(f"v{stated.split('-')[0]}")
    if found is None:
        raise ValueError(f"info.version {stated} is not MAJOR.MINOR.PATCH")
    return found


def previous_release_problem(tag: str | None, head_schema: str, previous: str) -> str:
    """Empty unless this commit bumps the version past the baseline release without
    naming it as the release it was proven against."""
    if tag is None or (base := parse(tag)) is None or _version(head_schema) == base:
        return ""
    expected = tag.removeprefix("v")
    if previous == expected:
        return ""
    return (
        f"orgs/releases.py says PREVIOUS_RELEASE = {previous!r}, but this version is "
        f"proven against {tag}: set it to {expected!r}."
    )


def why_breaking_allowed(tag: str, head_schema: str) -> str:
    """Empty when a breaking API change fails; otherwise what allows it."""
    base_schema = _git("show", f"{tag}:docs/openapi.yaml")
    if breaking_allowed(base_schema, head_schema):
        return f"{_stated(head_schema)} is a new major (a new minor below 1.0)"
    # A mark stands for the next number only while the version is still the
    # baseline's; a version already moved is the release's number (ADR 0041, B6).
    if _version(head_schema) != _version(base_schema):
        return ""
    log = _git("log", "--reverse", "--format=%h %B%x00", f"{tag}..HEAD")
    if marked := first_marked(log):
        return f"{marked} is marked breaking"
    return ""


def summary(tag: str | None, why: str) -> str:
    if tag is None:
        floor = ".".join(map(str, COMPAT_FLOOR))
        return f"No release since v{floor} to stay compatible with: nothing to compare."
    if why:
        return f"Compared with {tag}. Breaking changes allowed: {why}."
    return f"Compared with {tag}: a breaking API change fails."


def _git(*args: str) -> str:
    return subprocess.run(
        ["git", *args], capture_output=True, text=True, check=True
    ).stdout


def main() -> int:
    given = os.environ.get("COMPAT_BASELINE", "").strip()
    if given and not GIVEN.fullmatch(given):
        print(f"COMPAT_BASELINE is not a tag or a commit: {given!r}", file=sys.stderr)
        return 1
    if given:
        tag: str | None = given
    else:
        tags = _git("tag", "--merged", "HEAD", "--no-contains", "HEAD", "--list", "v*")
        tag = baseline(tags.split(), withdrawn(WITHDRAWN))
    head_schema = SCHEMA.read_text()
    if not given:
        found = PREVIOUS.search(RELEASES.read_text())
        problem = previous_release_problem(
            tag, head_schema, found.group(1) if found else ""
        )
        if problem:
            print(problem, file=sys.stderr)
            return 1
    why = why_breaking_allowed(tag, head_schema) if tag is not None else ""
    print(f"tag={tag or ''}")
    # A release has an image on ghcr.io; any other commit is built.
    print(f"build={str(bool(given) and parse(given) is None).lower()}")
    print(f"breaking_allowed={str(bool(why)).lower()}")
    sentence = summary(tag, why)
    print(sentence, file=sys.stderr)
    if path := os.environ.get("GITHUB_STEP_SUMMARY"):
        with open(path, "a") as step_summary:
            step_summary.write(sentence + "\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
