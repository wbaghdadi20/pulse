"""Writes a release's number into the files that hold it: the manifest release-please
reads, SPECTACULAR_SETTINGS["VERSION"], docs/openapi.yaml, and PREVIOUS_RELEASE, the
newest release this commit follows that was not withdrawn (docs/adr/0075). The release
pull request's workflow runs it with the number release-please chose; so can you, to
cut a release by hand:

    python .github/release_files.py 0.4.0
"""

import json
import re
import runpy
import sys
from collections.abc import Mapping
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
COMPAT = runpy.run_path(str(Path(__file__).with_name("compat_baseline.py")))

MANIFEST = ".github/release-please-manifest.json"
SETTINGS = "config/settings.py"
SCHEMA = "docs/openapi.yaml"
RELEASES = "orgs/releases.py"
FILES = (MANIFEST, SETTINGS, SCHEMA, RELEASES)

VERSION = re.compile(r"\d+\.\d+\.\d+(-[0-9A-Za-z.]+)?")
# What stands before each number; the number is the rest of the match.
SETTINGS_LINE = re.compile(r'^(    "VERSION": ")[^"]*(?=",$)', re.MULTILINE)
SCHEMA_LINE = re.compile(r"(\Aopenapi: .*\ninfo:\n  title: .*\n  version: ).*")
RELEASES_LINE = re.compile(r'^(PREVIOUS_RELEASE = ")[^"]*(?="$)', re.MULTILINE)


class Refused(Exception):
    """No file is written: the reason is the message."""


def rewritten(
    texts: Mapping[str, str], version: str, *, previous: str
) -> dict[str, str]:
    """FILES with the new number in them, from their text before the release."""
    for number in (version, previous):
        if VERSION.fullmatch(number) is None:
            raise Refused(f"{number!r} is not a version such as 0.4.0 or 0.4.0-rc.1")
    written = {MANIFEST: json.dumps({".": version}, indent=2) + "\n"}
    for name, line, number in (
        (SETTINGS, SETTINGS_LINE, version),
        (SCHEMA, SCHEMA_LINE, version),
        (RELEASES, RELEASES_LINE, previous),
    ):
        if len(line.findall(texts[name])) != 1:
            raise Refused(f"{name}: not exactly one line like {line.pattern}")
        written[name] = line.sub(rf"\g<1>{number}", texts[name])
    return written


def write(root: Path, version: str, *, previous: str) -> None:
    texts = {name: (root / name).read_text() for name in FILES}
    for name, text in rewritten(texts, version, previous=previous).items():
        (root / name).write_text(text)


def last_release() -> str:
    tags = COMPAT["_git"]("tag", "--merged", "HEAD", "--list", "v*").split()
    tag = COMPAT["baseline"](tags, COMPAT["withdrawn"](COMPAT["WITHDRAWN"]))
    if tag is None:
        raise Refused("this commit follows no release: fetch the tags")
    return str(tag).removeprefix("v")


def main(argv: list[str]) -> int:
    try:
        (version,) = argv
    except ValueError:
        print(__doc__, file=sys.stderr)
        return 2
    try:
        previous = last_release()
        write(ROOT, version, previous=previous)
    except Refused as refused:
        print(refused, file=sys.stderr)
        return 1
    print(f"{version}, after {previous}")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
