"""A release's notes: the upgrade file its pull requests wrote, checked here and in CI,
then composed and published by release.yml's notes job with the asset
release-images.txt (.github/release_notes.py, docs/adr/0053)."""

import json
import os
import re
import runpy
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

from orgs.releases import PREVIOUS_RELEASE, RELEASE
from tests.test_project_files import ROOT

SCRIPT = ROOT / ".github" / "release_notes.py"
NOTES: dict[str, Any] = runpy.run_path(str(SCRIPT)) if SCRIPT.exists() else {}

PULSE = "ghcr.io/acme/pulse@sha256:" + "a" * 64
BACKUP = "ghcr.io/acme/pulse-backup@sha256:" + "b" * 64
ASSET = (
    "version v9.9.9\n"
    f"pulse ghcr.io/acme/pulse sha256:{'a' * 64}\n"
    f"pulse-backup ghcr.io/acme/pulse-backup sha256:{'b' * 64}\n"
)
UPGRADE = """\
# Upgrading from v9.8.0

## Before upgrading: breaking changes and required actions

**Nothing beyond the usual steps ([DEPLOY.md](../DEPLOY.md#running-one)).**

### Configuration

- **`PULSE_EXAMPLE` is new.** See [the README](../../README.md#configuration).

## Highlights

- Something people can use.

## Deprecated

None. Nothing in this release's API is deprecated.
"""


def check(text: str) -> list[str]:
    result: list[str] = NOTES["check"](text)
    return result


def compose(upgrade: str = UPGRADE, **given: str) -> str:
    arguments = {
        "tag": "v9.9.9",
        "previous": "9.8.0",
        "pulse": PULSE,
        "backup": BACKUP,
        "changelog": "## What's Changed\n* feat: something by @acme\n",
        "repository": "acme/pulse",
    } | given
    result: str = NOTES["compose"](upgrade, **arguments)
    return result


def headings(text: str) -> list[str]:
    return [line for line in text.splitlines() if line.startswith("## ")]


# --- check -----------------------------------------------------------------------


def test_a_complete_upgrade_file_has_no_problem():
    assert check(UPGRADE) == []


def test_highlights_may_be_left_out():
    without = re.sub(r"## Highlights\n\n.*?\n\n", "", UPGRADE, flags=re.DOTALL)

    assert "Highlights" not in without
    assert check(without) == []


@pytest.mark.parametrize(
    ("broken", "problem"),
    [
        (
            UPGRADE.replace(
                "## Before upgrading: breaking changes and required actions",
                "## Before",
            ),
            "no section '## Before upgrading: breaking changes and required actions'",
        ),
        (
            UPGRADE.replace(
                "## Deprecated\n\nNone. Nothing in this release's API is deprecated.\n",
                "",
            ),
            "no section '## Deprecated'",
        ),
        (
            UPGRADE.replace("**Nothing beyond", "Nothing beyond"),
            "the first line under '## Before upgrading: breaking changes and required "
            "actions' is not in bold",
        ),
        (
            UPGRADE.replace("None. Nothing in this release's API is deprecated.\n", ""),
            "'## Deprecated' is empty",
        ),
        (UPGRADE + "\n<!-- left from the template -->\n", "a <!-- comment is left in"),
        (UPGRADE.replace("v9.8.0", "vX.Y.Z"), "the placeholder vX.Y.Z is left in"),
        (
            UPGRADE.replace("v9.8.0", "vPREVIOUS"),
            "the placeholder vPREVIOUS is left in",
        ),
        (UPGRADE + "\n## Images\n\nA table.\n", "'## Images' is not written by hand"),
        (UPGRADE + "\n## Deprecated\n\nTwice.\n", "'## Deprecated' is there twice"),
        (
            UPGRADE.replace("# Upgrading from v9.8.0\n", "# Upgrading\n\nA line.\n"),
            "text before the first section is never published",
        ),
        (
            UPGRADE.replace("../../README.md", "../../../README.md"),
            "the link ../../../README.md#configuration is not a path from docs/upgrade/",
        ),
        (
            UPGRADE + "\n[readme]: ../../README.md\n",
            "a reference-style link: write [text](path) so the link is rewritten",
        ),
    ],
)
def test_each_problem_is_named(broken, problem):
    assert problem in "\n".join(check(broken))


def test_a_heading_inside_a_code_block_is_not_a_section():
    fenced = UPGRADE.replace(
        "## Highlights", "```\n## Images, a shell comment\n```\n\n## Highlights"
    )

    assert check(fenced) == []


def test_the_template_is_not_publishable_until_filled_in():
    problems = check((ROOT / ".github" / "release-notes-template.md").read_text())

    assert "a <!-- comment is left in" in problems


# --- compose ---------------------------------------------------------------------


def test_the_sections_come_in_order_with_the_images_second():
    assert headings(compose()) == [
        "## Before upgrading: breaking changes and required actions",
        "## Images",
        "## Highlights",
        "## What is new since v9.8.0",
        "## Deprecated",
    ]


def test_without_highlights_there_is_no_such_section():
    without = re.sub(r"## Highlights\n\n.*?\n\n", "", UPGRADE, flags=re.DOTALL)

    assert "## Highlights" not in compose(without)


def test_unfinished_notes_are_never_composed():
    with pytest.raises(NOTES["Refused"], match="a <!-- comment is left in"):
        compose(UPGRADE + "<!-- left -->\n")


def test_the_title_line_stays_in_the_repository():
    assert "# Upgrading from" not in compose()


def test_the_images_table_names_each_digest_with_its_tags():
    notes = compose()

    assert f"| `ghcr.io/acme/pulse` | v9.9.9 latest | `sha256:{'a' * 64}` |" in notes
    assert (
        f"| `ghcr.io/acme/pulse-backup` | v9.9.9 latest | `sha256:{'b' * 64}` |"
        in notes
    )
    assert "`release-images.txt`" in notes


def test_a_pre_release_never_takes_latest():
    notes = compose(tag="v9.9.9-rc.1")

    assert f"| `ghcr.io/acme/pulse` | v9.9.9-rc.1 | `sha256:{'a' * 64}` |" in notes
    assert "latest" not in notes


def test_relative_links_go_to_the_files_at_the_tag_on_this_repository():
    notes = compose()

    assert (
        "[DEPLOY.md](https://github.com/acme/pulse/blob/v9.9.9/docs/DEPLOY.md#running-one)"
        in notes
    )
    assert (
        "[the README](https://github.com/acme/pulse/blob/v9.9.9/README.md#configuration)"
        in notes
    )
    assert "](../" not in notes


def test_absolute_links_and_anchors_are_left_alone():
    upgrade = UPGRADE.replace(
        "None. Nothing",
        "None ([semver](https://semver.org/), [below](#deprecated)). Nothing",
    )

    notes = compose(upgrade)

    assert "[semver](https://semver.org/)" in notes
    assert "[below](#deprecated)" in notes


def test_the_changelog_sits_under_its_own_section_one_level_down():
    notes = compose(
        changelog="## [9.9.9](https://example.test) (2026-12-18)\n\n### Features\n\n* a\n"
    )
    after = notes.split("## What is new since v9.8.0\n", 1)[1]

    assert after.startswith("\n### [9.9.9](https://example.test) (2026-12-18)\n")
    assert "#### Features" in after


# --- the asset -------------------------------------------------------------------


def test_the_asset_holds_the_version_and_each_digest_one_per_line():
    assert NOTES["images_asset"]("v9.9.9", PULSE, BACKUP) == ASSET


@pytest.mark.parametrize(
    ("tag", "pulse", "backup"),
    [
        ("v9.9.9", "ghcr.io/acme/pulse:v9.9.9", BACKUP),
        ("v9.9.9", PULSE, "ghcr.io/acme/pulse-backup@sha256:abc"),
        ("v9.9.9", PULSE + "\nversion v1.0.0", BACKUP),
        ("9.9.9", PULSE, BACKUP),
        ("v9.9.9; rm -rf /", PULSE, BACKUP),
    ],
)
def test_anything_but_a_version_tag_and_two_references_by_digest_is_refused(
    tag, pulse, backup
):
    with pytest.raises(NOTES["Refused"]):
        NOTES["images_asset"](tag, pulse, backup)


# --- publish ---------------------------------------------------------------------


class FakeGh:
    """GitHub's releases as gh shows them: one release at most, by its tag."""

    def __init__(
        self,
        *,
        draft: bool | None = None,
        assets: dict[str, str] | None = None,
        view_error: str = "",
    ) -> None:
        self.release: dict[str, Any] | None = (
            None
            if draft is None
            else {
                "draft": draft,
                "body": "## [9.9.9] (2026-12-18)\n\n### Features\n\n* drafted\n",
                "assets": dict(assets or {}),
                "flags": [],
            }
        )
        self.view_error = view_error
        self.calls: list[list[str]] = []

    def __call__(self, args: list[str]) -> subprocess.CompletedProcess[str]:
        self.calls.append(args)
        release = self.release
        if args[:2] == ["release", "view"]:
            if self.view_error:
                return subprocess.CompletedProcess(args, 1, "", self.view_error)
            if release is None:
                return subprocess.CompletedProcess(args, 1, "", "release not found\n")
            shown = {
                "isDraft": release["draft"],
                "body": release["body"],
                "assets": [{"name": name} for name in release["assets"]],
            }
            return subprocess.CompletedProcess(args, 0, json.dumps(shown), "")
        if args[:2] == ["api", "repos/acme/pulse/releases/generate-notes"]:
            return subprocess.CompletedProcess(
                args, 0, "## What's Changed\n* generated\n", ""
            )
        assert release is not None or args[:2] == ["release", "create"], args
        if args[:2] == ["release", "download"]:
            assert release is not None
            return subprocess.CompletedProcess(args, 0, release["assets"][args[4]], "")
        if args[:2] == ["release", "upload"]:
            assert release is not None and release["draft"], (
                "a published release is locked"
            )
            asset = Path(args[3])
            release["assets"][asset.name] = asset.read_text()
        elif args[:2] == ["release", "edit"]:
            assert release is not None and release["draft"], (
                "a published release is locked"
            )
            release["body"] = Path(args[args.index("--notes-file") + 1]).read_text()
            release["draft"] = "--draft=false" not in args
            release["flags"] = args
        elif args[:2] == ["release", "create"]:
            asset = Path(args[3])
            self.release = {
                "draft": False,
                "body": Path(args[args.index("--notes-file") + 1]).read_text(),
                "assets": {asset.name: asset.read_text()},
                "flags": args,
            }
        return subprocess.CompletedProcess(
            args, 0, "https://github.com/acme/pulse/releases/tag/v9.9.9\n", ""
        )

    def commands(self) -> list[str]:
        return [" ".join(call[:2]) for call in self.calls]


def publish(gh: FakeGh, tmp_path: Path, tag: str = "v9.9.9") -> str:
    message: str = NOTES["publish"](
        tag=tag,
        previous="9.8.0",
        pulse=PULSE,
        backup=BACKUP,
        repository="acme/pulse",
        upgrade=UPGRADE,
        gh=gh,
        workdir=tmp_path,
    )
    return message


def test_a_draft_gets_its_asset_then_is_published_with_the_composed_notes(tmp_path):
    gh = FakeGh(draft=True)

    publish(gh, tmp_path)

    assert gh.commands() == ["release view", "release upload", "release edit"]
    assert gh.release is not None
    assert gh.release["draft"] is False
    assert gh.release["assets"] == {"release-images.txt": ASSET}
    assert headings(gh.release["body"])[:2] == [
        "## Before upgrading: breaking changes and required actions",
        "## Images",
    ]
    assert "### [9.9.9] (2026-12-18)" in gh.release["body"], "the draft's changelog"
    assert {"--prerelease=false", "--title"} <= set(gh.release["flags"])


def test_a_draft_already_holding_the_asset_gets_it_again(tmp_path):
    gh = FakeGh(draft=True, assets={"release-images.txt": "stale\n"})

    publish(gh, tmp_path)

    upload = gh.calls[1]
    assert "--clobber" in upload
    assert gh.release is not None
    assert gh.release["assets"] == {"release-images.txt": ASSET}


def test_a_pre_release_draft_is_published_as_a_pre_release_and_never_latest(tmp_path):
    gh = FakeGh(draft=True)

    publish(gh, tmp_path, tag="v9.9.9-rc.1")

    assert gh.release is not None
    assert {"--prerelease=true", "--latest=false"} <= set(gh.release["flags"])


def test_a_tag_pushed_by_hand_creates_the_release_with_its_asset_and_generated_notes(
    tmp_path,
):
    gh = FakeGh()

    publish(gh, tmp_path)

    assert gh.commands() == [
        "release view",
        "api repos/acme/pulse/releases/generate-notes",
        "release create",
    ]
    assert "previous_tag_name=v9.8.0" in gh.calls[1]
    assert gh.release is not None
    assert gh.release["assets"] == {"release-images.txt": ASSET}
    assert "* generated" in gh.release["body"]
    # gh uploads the asset to a draft and publishes it only after (verified in gh's
    # release create, 2.103).
    assert {"--verify-tag", "--title"} <= set(gh.release["flags"])
    assert "--draft" not in " ".join(gh.release["flags"])


def test_a_pre_release_pushed_by_hand_is_never_latest(tmp_path):
    gh = FakeGh()

    publish(gh, tmp_path, tag="v9.9.9-rc.1")

    assert gh.release is not None
    assert {"--prerelease", "--latest=false"} <= set(gh.release["flags"])


def test_a_release_published_with_this_asset_is_left_alone(tmp_path):
    gh = FakeGh(draft=False, assets={"release-images.txt": ASSET})

    message = publish(gh, tmp_path)

    assert gh.commands() == ["release view", "release download"]
    assert "already published" in message


def test_a_release_published_without_the_asset_fails_and_changes_nothing(tmp_path):
    gh = FakeGh(draft=False)

    with pytest.raises(NOTES["Refused"], match="release-images.txt"):
        publish(gh, tmp_path)

    assert gh.commands() == ["release view"]


def test_a_release_published_with_other_digests_fails_naming_both(tmp_path):
    other = ASSET.replace("a" * 64, "c" * 64)
    gh = FakeGh(draft=False, assets={"release-images.txt": other})

    with pytest.raises(NOTES["Refused"]) as refused:
        publish(gh, tmp_path)

    assert "c" * 64 in str(refused.value)
    assert "a" * 64 in str(refused.value)
    assert gh.commands() == ["release view", "release download"]


def test_github_failing_to_answer_is_never_taken_for_no_release(tmp_path):
    gh = FakeGh(view_error="HTTP 502: Bad Gateway\n")

    with pytest.raises(NOTES["Refused"], match="HTTP 502"):
        publish(gh, tmp_path)

    assert gh.commands() == ["release view"]


# --- the script, as release.yml and a person run it ------------------------------


def run(
    *args: str, env: dict[str, str] | None = None
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, str(SCRIPT), *args],
        capture_output=True,
        text=True,
        check=False,
        env=env,
    )


def test_check_on_the_command_line_lists_each_problem_and_fails():
    result = run("check", str(ROOT / ".github" / "release-notes-template.md"))

    assert result.returncode == 1
    assert "a <!-- comment is left in" in result.stderr


def test_publish_runs_gh_with_what_the_workflow_hands_it(tmp_path):
    """The release does not exist: gh answers "not found", then creates it."""
    calls = tmp_path / "gh-calls"
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    gh = bin_dir / "gh"
    gh.write_text(
        "#!/bin/sh\n"
        f'echo "$@" >> {calls}\n'
        'case "$1 $2" in\n'
        '  "release view") echo "release not found" >&2; exit 1 ;;\n'
        '  "api "*) echo "* generated" ;;\n'
        '  "release create") cp "$4" ' + f"{tmp_path}/asset" + " ;;\n"
        "esac\n"
    )
    gh.chmod(0o755)
    env = {
        **os.environ,
        "PATH": f"{bin_dir}:{os.environ['PATH']}",
        "TAG": "v9.9.9",
        "PULSE": PULSE,
        "BACKUP": BACKUP,
        "GITHUB_REPOSITORY": "acme/pulse",
    }

    result = run("publish", env=env)

    assert result.returncode == 0, result.stderr
    assert (tmp_path / "asset").read_text() == ASSET
    view, generate, create = calls.read_text().splitlines()
    assert view.startswith("release view v9.9.9 ")
    assert f"previous_tag_name=v{PREVIOUS_RELEASE}" in generate
    assert create.startswith("release create v9.9.9 ")


# --- this repository -------------------------------------------------------------


def upgrade_file() -> Path:
    return ROOT / "docs" / "upgrade" / f"from-v{PREVIOUS_RELEASE}.md"


@pytest.mark.skipif(
    RELEASE == PREVIOUS_RELEASE, reason="between releases, before a version bump"
)
def test_the_next_release_has_complete_upgrade_notes():
    """On a release's pull request, a missing or unfinished file fails here, not at the tag."""
    assert upgrade_file().exists(), (
        f"{upgrade_file().relative_to(ROOT)} is missing: copy "
        ".github/release-notes-template.md there and fill it in (README, Releases)"
    )
    assert check(upgrade_file().read_text()) == []


@pytest.mark.skipif(
    RELEASE == PREVIOUS_RELEASE, reason="between releases, before a version bump"
)
def test_every_link_of_the_upgrade_notes_names_a_file_of_the_repository():
    text = upgrade_file().read_text()
    targets = re.findall(r"\]\(([^)\s]+)\)", text)
    relative = [t for t in targets if not re.match(r"[a-z]+:|#", t)]

    assert relative
    for target in relative:
        path = (upgrade_file().parent / target.split("#")[0]).resolve()
        assert path.is_file(), target
