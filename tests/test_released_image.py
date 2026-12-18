"""Where a release published one of its images, for CI's compat job and the weekly
scan: from the release's own record, never from the account the repository is under
(.github/released_image.py, docs/adr/0053)."""

import runpy
from typing import Any

import pytest

from tests.test_project_files import ROOT

SCRIPT = runpy.run_path(str(ROOT / ".github" / "released_image.py"))
PULSE = "sha256:" + "1" * 64
BACKUP = "sha256:" + "2" * 64
V020 = "sha256:e22ca5ac350b094e2912b94b99756d57604221e885236a99c62b126031ad3905"
WITHOUT_METADATA = (
    f"# v0.2.0: before release-images.txt\nv0.2.0 pulse ghcr.io/acme/pulse {V020}\n"
)


def asset(version: str = "v0.3.0", registry: str = "ghcr.io/acme") -> str:
    notes = runpy.run_path(str(ROOT / ".github" / "release_notes.py"))
    text: str = notes["images_asset"](
        version, f"{registry}/pulse@{PULSE}", f"{registry}/pulse-backup@{BACKUP}"
    )
    return text


class Releases:
    """`gh release download`, answering from the assets given."""

    def __init__(self, **assets: str) -> None:
        self.assets = assets
        self.asked: list[str] = []

    def __call__(self, tag: str) -> str:
        self.asked.append(tag)
        if tag not in self.assets:
            raise SCRIPT["Refused"](f"{tag}: release not found")
        return self.assets[tag]


def released(tag: str, image: str, releases: Releases) -> Any:
    return SCRIPT["released"](tag, image, releases, WITHOUT_METADATA)


@pytest.mark.parametrize(
    ("image", "expected"),
    [
        ("pulse", f"ghcr.io/acme/pulse@{PULSE}"),
        ("pulse-backup", f"ghcr.io/acme/pulse-backup@{BACKUP}"),
    ],
)
def test_a_release_with_its_record_names_where_it_published_each_image(image, expected):
    releases = Releases(**{"v0.3.0": asset()})

    assert released("v0.3.0", image, releases) == expected
    assert releases.asked == ["v0.3.0"]


def test_a_release_published_under_another_account_keeps_its_own_names():
    releases = Releases(**{"v0.3.1": asset("v0.3.1", registry="ghcr.io/globex")})

    assert released("v0.3.1", "pulse", releases) == f"ghcr.io/globex/pulse@{PULSE}"


def test_a_release_without_a_record_is_read_from_the_committed_list():
    releases = Releases()

    assert released("v0.2.0", "pulse", releases) == f"ghcr.io/acme/pulse@{V020}"
    assert releases.asked == []


def test_the_committed_list_names_v020s_pulse():
    text = (ROOT / "deploy" / "releases-without-metadata.txt").read_text()

    found = SCRIPT["released"]("v0.2.0", "pulse", Releases(), text)

    assert found.endswith(f"/pulse@{V020}")
    assert found.startswith("ghcr.io/")


def test_an_image_a_release_never_published_is_refused():
    with pytest.raises(SCRIPT["Refused"], match="pulse-backup v0.2.0: never published"):
        released("v0.2.0", "pulse-backup", Releases())


def without_backup_line(text: str) -> str:
    return text.replace("pulse-backup ", "# ")


def twice(text: str) -> str:
    return text + f"pulse ghcr.io/acme/pulse {PULSE}\n"


def other_image(text: str) -> str:
    return text.replace("pulse ghcr.io/acme/pulse ", "pulse ghcr.io/acme/pulse-backup ")


def climbing(text: str) -> str:
    return text.replace("ghcr.io/acme/pulse ", "ghcr.io/acme/../globex/pulse ")


def short_digest(text: str) -> str:
    return text.replace(PULSE, PULSE[:-1])


@pytest.mark.parametrize(
    ("change", "image", "message"),
    [
        (
            lambda text: asset("v0.2.9"),
            "pulse",
            "the release's release-images.txt is not v0.3.0's",
        ),
        (without_backup_line, "pulse-backup", "has no line for it, or more than one"),
        (twice, "pulse", "has no line for it, or more than one"),
        (other_image, "pulse", "names no pulse image by digest for it"),
        (climbing, "pulse", "names no pulse image by digest for it"),
        (short_digest, "pulse", "names no pulse image by digest for it"),
    ],
)
def test_a_record_that_does_not_vouch_for_the_image_is_refused(change, image, message):
    releases = Releases(**{"v0.3.0": change(asset())})

    with pytest.raises(SCRIPT["Refused"], match=message):
        released("v0.3.0", image, releases)


@pytest.mark.parametrize(
    ("tag", "image"),
    [
        ("v0.3.0;id", "pulse"),
        ("--repo=globex/pulse", "pulse"),
        ("latest", "pulse"),
        ("v0.3.0", "postgres"),
    ],
)
def test_a_tag_or_image_that_is_not_a_releases_is_refused_before_any_request(
    tag, image
):
    releases = Releases(**{"v0.3.0": asset()})

    with pytest.raises(SCRIPT["Refused"]):
        released(tag, image, releases)
    assert releases.asked == []


def test_main_prints_the_reference_and_fails_with_the_reason(monkeypatch, capsys):
    monkeypatch.setitem(
        SCRIPT["main"].__globals__, "_download", Releases(**{"v0.3.0": asset()})
    )

    assert SCRIPT["main"](["v0.3.0", "pulse-backup"]) == 0
    assert capsys.readouterr().out == f"ghcr.io/acme/pulse-backup@{BACKUP}\n"
    assert SCRIPT["main"](["v0.3.1", "pulse"]) == 1
    assert "v0.3.1: release not found" in capsys.readouterr().err
    assert SCRIPT["main"](["v0.3.0"]) == 2


def test_the_asset_is_downloaded_by_gh_from_the_repository_ci_runs_in(monkeypatch):
    """GH_REPO and GH_TOKEN come from the workflow: no owner is written here."""
    runs: list[list[str]] = []

    class Done:
        returncode = 0
        stdout = asset()
        stderr = ""

    def run(args: list[str], **kwargs: Any) -> Done:
        runs.append(args)
        return Done()

    monkeypatch.setattr(SCRIPT["subprocess"], "run", run)

    assert SCRIPT["_download"]("v0.3.0") == asset()
    assert runs == [
        [
            "gh",
            "release",
            "download",
            "v0.3.0",
            "--pattern",
            "release-images.txt",
            "--output",
            "-",
        ]
    ]
