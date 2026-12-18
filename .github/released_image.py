"""Where a release published one of its images, printed as `<reference>@<digest>`: from
the release's release-images.txt, or from deploy/releases-without-metadata.txt for a
release published before that asset (docs/adr/0053, amended 2026-12-18). CI's compat
job and the weekly scan pull what it prints, as deploy/release does on a host.

    python .github/released_image.py v0.3.0 pulse        # gh reads GH_REPO, GH_TOKEN
"""

import re
import subprocess
import sys
from collections.abc import Callable
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
WITHOUT_METADATA = ROOT / "deploy" / "releases-without-metadata.txt"
ASSET = "release-images.txt"
IMAGES = ("pulse", "pulse-backup")
TAG = re.compile(r"v\d+\.\d+\.\d+(-[0-9A-Za-z.]+)?")
DIGEST = re.compile(r"sha256:[0-9a-f]{64}")
# As deploy/release's is_reference: a registry and path that ends in /<image>.
REFERENCE = re.compile(r"[0-9a-z][0-9a-z._:/-]*")

Download = Callable[[str], str]


class Refused(Exception):
    """Nothing is printed: the reason is the message."""


def _fields(text: str) -> list[list[str]]:
    return [
        line.split()
        for line in text.splitlines()
        if line.strip() and not line.startswith("#")
    ]


def _is_reference(reference: str, image: str) -> bool:
    return (
        REFERENCE.fullmatch(reference) is not None
        and ".." not in reference
        and "//" not in reference
        and reference.endswith(f"/{image}")
    )


def released(tag: str, image: str, download: Download, without_metadata: str) -> str:
    if TAG.fullmatch(tag) is None or image not in IMAGES:
        raise Refused(
            f"{tag} {image}: not a release's tag and one of {', '.join(IMAGES)}"
        )
    listed = [fields for fields in _fields(without_metadata) if fields[0] == tag]
    if listed:
        where = str(WITHOUT_METADATA.relative_to(ROOT))
        found = [
            fields[2:] for fields in listed if len(fields) == 4 and fields[1] == image
        ]
        if not found:
            raise Refused(f"{image} {tag}: never published ({where})")
    else:
        where = f"the release's {ASSET}"
        record = _fields(download(tag))
        if [line for line in record if line[0] == "version"] != [["version", tag]]:
            raise Refused(f"{image} {tag}: {where} is not {tag}'s")
        found = [line[1:] for line in record if line[0] == image]
    if len(found) != 1 or len(found[0]) != 2:
        raise Refused(f"{image} {tag}: {where} has no line for it, or more than one")
    reference, digest = found[0]
    if not _is_reference(reference, image) or DIGEST.fullmatch(digest) is None:
        raise Refused(f"{image} {tag}: {where} names no {image} image by digest for it")
    return f"{reference}@{digest}"


def _download(tag: str) -> str:
    done = subprocess.run(
        ["gh", "release", "download", tag, "--pattern", ASSET, "--output", "-"],
        capture_output=True,
        text=True,
        check=False,
    )
    if done.returncode != 0:
        raise Refused(f"{tag}: its {ASSET} cannot be read: {done.stderr.strip()}")
    return done.stdout


def main(argv: list[str]) -> int:
    match argv:
        case [tag, image]:
            try:
                print(released(tag, image, _download, WITHOUT_METADATA.read_text()))
            except Refused as refused:
                print(refused, file=sys.stderr)
                return 1
            return 0
        case _:
            print(__doc__, file=sys.stderr)
            return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
