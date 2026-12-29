"""A release's notes. Its pull requests write the upgrade notes on main, in
docs/upgrade/from-v<the release before it>.md; release.yml's notes job, after promote,
adds the images promote tagged and the changelog, attaches the digests as the asset
release-images.txt and publishes the release page (docs/adr/0053, README, Releases):

    python .github/release_notes.py check docs/upgrade/from-v0.2.0.md
    python .github/release_notes.py publish    # release.yml: TAG, PULSE, BACKUP

A published release is never changed: its asset is locked (immutable releases).
"""

import json
import os
import posixpath
import re
import subprocess
import sys
import tempfile
from collections.abc import Callable, Iterator, Mapping
from pathlib import Path
from typing import NamedTuple

ROOT = Path(__file__).resolve().parent.parent
RELEASES = ROOT / "orgs" / "releases.py"
UPGRADE_DIR = "docs/upgrade"
ASSET = "release-images.txt"

BEFORE = "## Before upgrading: breaking changes and required actions"
HIGHLIGHTS = "## Highlights"
DEPRECATED = "## Deprecated"
WRITTEN_BY_HAND = (BEFORE, HIGHLIGHTS, DEPRECATED)

TAG = re.compile(r"v\d+\.\d+\.\d+(-[0-9A-Za-z.]+)?")
REFERENCE = re.compile(
    r"(?P<name>[a-z0-9][a-z0-9./_-]*)@(?P<digest>sha256:[0-9a-f]{64})"
)
PREVIOUS = re.compile(r'^PREVIOUS_RELEASE = "([^"]*)"$', re.MULTILINE)
PLACEHOLDER = re.compile(r"\bv(?:X\.Y\.Z|PREVIOUS)\b")
LINK = re.compile(r"(\]\()([^)\s]+)(\))")
REFERENCE_LINK = re.compile(r"^\s*\[[^\]]+\]:\s", re.MULTILINE)
SCHEME = re.compile(r"[a-z][a-z0-9+.-]*:")

Gh = Callable[[list[str]], subprocess.CompletedProcess[str]]


class Refused(Exception):
    """Nothing is published: the reason is the message."""


class Existing(NamedTuple):
    draft: bool
    body: str
    assets: frozenset[str]


# --- The upgrade file ------------------------------------------------------------


def _outside_code(text: str) -> Iterator[tuple[str, bool]]:
    """Each line, and whether it is Markdown rather than inside a ``` block."""
    fenced = False
    for line in text.splitlines():
        if line.startswith("```"):
            fenced = not fenced
            yield line, False
        else:
            yield line, not fenced


def _sections(text: str) -> tuple[list[str], list[tuple[str, str]]]:
    """The lines before the first `## ` heading, then each heading with its body."""
    preamble: list[str] = []
    sections: list[tuple[str, list[str]]] = []
    for line, markdown in _outside_code(text):
        if markdown and line.startswith("## "):
            sections.append((line.rstrip(), []))
        elif sections:
            sections[-1][1].append(line)
        else:
            preamble.append(line)
    return preamble, [(heading, "\n".join(body).strip()) for heading, body in sections]


def _repository_path(target: str) -> str | None:
    """A relative link's file in the repository, or None if it leads outside."""
    path = target.split("#", 1)[0]
    if path.startswith("/"):
        return None
    resolved = posixpath.normpath(posixpath.join(UPGRADE_DIR, path))
    return None if resolved.startswith("../") or resolved == ".." else resolved


def _is_relative(target: str) -> bool:
    return not (SCHEME.match(target) or target.startswith("#"))


def check(text: str) -> list[str]:
    """What stops this upgrade file from being published; empty when nothing does."""
    preamble, sections = _sections(text)
    found = [heading for heading, _ in sections]
    bodies = dict(sections)
    problems = [
        f"no section {heading!r}"
        for heading in (BEFORE, DEPRECATED)
        if heading not in found
    ]
    problems += [
        f"{heading!r} is there twice"
        for heading in sorted(set(found))
        if found.count(heading) > 1
    ]
    problems += [
        f"{heading!r} is not written by hand: release.yml adds the images and the "
        "changelog; the sections here are Before upgrading, Highlights and Deprecated"
        for heading in found
        if heading not in WRITTEN_BY_HAND
    ]
    if BEFORE in bodies and not bodies[BEFORE].startswith("**"):
        problems.append(
            f"the first line under {BEFORE!r} is not in bold: say what an upgrade costs"
        )
    if DEPRECATED in bodies and not bodies[DEPRECATED]:
        problems.append(f'{DEPRECATED!r} is empty: write "None." and why')
    if any(line.strip() and not line.startswith("# ") for line in preamble):
        problems.append(
            "text before the first section is never published: only a `# ` title goes there"
        )
    if "<!--" in text:
        problems.append("a <!-- comment is left in")
    problems += [
        f"the placeholder {placeholder} is left in"
        for placeholder in sorted(set(PLACEHOLDER.findall(text)))
    ]
    problems += [
        f"the link {target} is not a path from {UPGRADE_DIR}/ to a file of the repository"
        for _, target, _ in LINK.findall(text)
        if _is_relative(target) and _repository_path(target) is None
    ]
    if REFERENCE_LINK.search(text):
        problems.append(
            "a reference-style link: write [text](path) so the link is rewritten"
        )
    return problems


# --- The release page ------------------------------------------------------------


def _absolute_links(text: str, tag: str, repository: str) -> str:
    def absolute(found: re.Match[str]) -> str:
        opening, target, closing = found.groups()
        if not _is_relative(target):
            return found.group(0)
        path = _repository_path(target)
        if path is None:
            raise Refused(
                f"the link {target} is not a path from {UPGRADE_DIR}/ to a file of the repository"
            )
        fragment = target[len(target.split("#", 1)[0]) :]
        return f"{opening}https://github.com/{repository}/blob/{tag}/{path}{fragment}{closing}"

    return LINK.sub(absolute, text)


def _one_level_down(changelog: str) -> str:
    """Its headings under ours: release-please's and GitHub's start at `## `."""
    return "\n".join(
        f"#{line}" if markdown and re.match(r"#{1,5} ", line) else line
        for line, markdown in _outside_code(changelog.strip())
    )


def _reference(given: str) -> tuple[str, str]:
    found = REFERENCE.fullmatch(given)
    if found is None:
        raise Refused(
            f"{given!r} is not an image reference by digest (name@sha256:<64 hex>)"
        )
    return found["name"], found["digest"]


def _tag(given: str) -> str:
    if TAG.fullmatch(given) is None:
        raise Refused(f"{given!r} is not a version tag such as v0.3.0 or v0.3.0-rc.1")
    return given


def _is_pre_release(tag: str) -> bool:
    return "-" in tag


def images_asset(tag: str, pulse: str, backup: str) -> str:
    """release-images.txt: the version, then each image with its digest, one per line."""
    lines = [f"version {_tag(tag)}"]
    for image, reference in (("pulse", pulse), ("pulse-backup", backup)):
        name, digest = _reference(reference)
        lines.append(f"{image} {name} {digest}")
    return "\n".join(lines) + "\n"


def _images(tag: str, pulse: str, backup: str, repository: str) -> str:
    tags = tag if _is_pre_release(tag) else f"{tag} latest"
    rows = []
    for reference in (pulse, backup):
        name, digest = _reference(reference)
        rows.append(f"| `{name}` | {tags} | `{digest}` |")
    deploy = f"https://github.com/{repository}/blob/{tag}/docs/DEPLOY.md#running-one"
    return "\n".join(
        [
            "| Image | Tags | Digest |",
            "|---|---|---|",
            *rows,
            "",
            f"The same digests are in this release's asset `{ASSET}`. After an upgrade, "
            "`make deployed` shows the digest each service runs: it must be the one above "
            f"([DEPLOY.md → Running one]({deploy})).",
        ]
    )


def compose(
    upgrade: str,
    *,
    tag: str,
    previous: str,
    pulse: str,
    backup: str,
    changelog: str,
    repository: str,
) -> str:
    """The release page: Before upgrading, Images, Highlights if any, What is new, Deprecated."""
    problems = check(upgrade)
    if problems:
        raise Refused("the upgrade notes cannot be published: " + "; ".join(problems))
    _, sections = _sections(_absolute_links(upgrade, tag, repository))
    written = dict(sections)
    parts = [
        (BEFORE, written[BEFORE]),
        ("## Images", _images(tag, pulse, backup, repository)),
    ]
    if written.get(HIGHLIGHTS):
        parts.append((HIGHLIGHTS, written[HIGHLIGHTS]))
    parts += [
        (
            f"## What is new since v{previous}",
            _one_level_down(changelog) or "Nothing listed.",
        ),
        (DEPRECATED, written[DEPRECATED]),
    ]
    return "\n\n".join(f"{heading}\n\n{body}" for heading, body in parts) + "\n"


# --- Publishing ------------------------------------------------------------------


def _gh(gh: Gh, *args: str) -> str:
    result = gh(list(args))
    if result.returncode != 0:
        raise Refused(f"gh {' '.join(args[:2])} failed: {result.stderr.strip()}")
    return result.stdout


def _existing(gh: Gh, tag: str) -> Existing | None:
    """The release of this tag, a draft included, or None when there is none."""
    result = gh(["release", "view", tag, "--json", "isDraft,body,assets"])
    if result.returncode != 0:
        if result.stderr.strip() == "release not found":
            return None
        raise Refused(f"gh release view failed: {result.stderr.strip()}")
    shown = json.loads(result.stdout)
    return Existing(
        draft=bool(shown["isDraft"]),
        body=str(shown["body"]),
        assets=frozenset(str(asset["name"]) for asset in shown["assets"]),
    )


def _published_already(gh: Gh, tag: str, release: Existing, asset: str) -> str:
    if ASSET not in release.assets:
        raise Refused(
            f"{tag} is published without {ASSET}, and a published release is locked: "
            "withdraw it (.github/withdrawn_releases.txt) and release the next version "
            "(README, Releases)"
        )
    attached = _gh(gh, "release", "download", tag, "--pattern", ASSET, "--output", "-")
    if attached != asset:
        raise Refused(
            f"{tag} is published with other digests than this run's: its {ASSET} says\n"
            f"{attached}and this run tagged\n{asset}"
        )
    return f"{tag} is already published with these digests: immutable, notes left as they are"


def publish(
    *,
    tag: str,
    previous: str,
    pulse: str,
    backup: str,
    repository: str,
    upgrade: str,
    gh: Gh,
    workdir: Path,
) -> str:
    """Publishes the release of `tag`: a new one, or a draft that exists, whose text is
    then the changelog. The asset is attached while the release is still a draft."""
    asset = images_asset(tag, pulse, backup)
    release = _existing(gh, tag)
    if release is not None and not release.draft:
        return _published_already(gh, tag, release, asset)

    if release is None:
        changelog = _gh(
            gh,
            "api",
            f"repos/{repository}/releases/generate-notes",
            "-f",
            f"tag_name={tag}",
            "-f",
            f"previous_tag_name=v{previous}",
            "--jq",
            ".body",
        )
    else:
        changelog = release.body
    notes = workdir / "notes.md"
    notes.write_text(
        compose(
            upgrade,
            tag=tag,
            previous=previous,
            pulse=pulse,
            backup=backup,
            changelog=changelog,
            repository=repository,
        )
    )
    asset_file = workdir / ASSET
    asset_file.write_text(asset)
    pre_release = _is_pre_release(tag)
    if release is None:
        # gh makes a draft, uploads the asset, then publishes it.
        flags = ["--prerelease", "--latest=false"] if pre_release else []
        _gh(
            gh,
            "release",
            "create",
            tag,
            str(asset_file),
            "--verify-tag",
            "--title",
            tag,
            "--notes-file",
            str(notes),
            *flags,
        )
        return f"{tag} created and published with {ASSET}"
    _gh(gh, "release", "upload", tag, str(asset_file), "--clobber")
    flags = (
        ["--prerelease=true", "--latest=false"]
        if pre_release
        else ["--prerelease=false"]
    )
    _gh(
        gh,
        "release",
        "edit",
        tag,
        "--title",
        tag,
        "--notes-file",
        str(notes),
        "--draft=false",
        *flags,
    )
    return f"{tag}'s draft published with {ASSET}"


def _run_gh(args: list[str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(["gh", *args], capture_output=True, text=True, check=False)


def _upgrade_file(previous: str) -> Path:
    return ROOT / UPGRADE_DIR / f"from-v{previous}.md"


def _check_file(path: Path) -> None:
    if not path.is_file():
        raise Refused(
            f"{path.relative_to(ROOT)} does not exist: a release needs its upgrade notes "
            "(.github/release-notes-template.md; README, Releases)"
        )
    problems = check(path.read_text())
    if problems:
        raise Refused(
            f"{path.relative_to(ROOT)} cannot be published:\n"
            + "\n".join(f"- {problem}" for problem in problems)
        )


def main(argv: list[str], environ: Mapping[str, str]) -> int:
    try:
        match argv:
            case ["check", path]:
                _check_file(Path(path).resolve())
                print(f"{path}: nothing stops it from being published.")
            case ["publish"]:
                found = PREVIOUS.search(RELEASES.read_text())
                if found is None:
                    raise Refused("orgs/releases.py has no PREVIOUS_RELEASE line")
                previous = found.group(1)
                upgrade = _upgrade_file(previous)
                _check_file(upgrade)
                with tempfile.TemporaryDirectory() as workdir:
                    print(
                        publish(
                            tag=environ["TAG"],
                            previous=previous,
                            pulse=environ["PULSE"],
                            backup=environ["BACKUP"],
                            repository=environ["GITHUB_REPOSITORY"],
                            upgrade=upgrade.read_text(),
                            gh=_run_gh,
                            workdir=Path(workdir),
                        )
                    )
            case _:
                print(__doc__, file=sys.stderr)
                return 2
    except Refused as refused:
        print(refused, file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:], os.environ))
