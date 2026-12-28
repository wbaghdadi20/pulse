"""What keeps third-party code pinned, watched and scanned (docs/adr/0043)."""

import fnmatch
import re
import shutil
import subprocess
from datetime import date, timedelta
from pathlib import Path
from typing import Any

import pytest
import yaml

ROOT = Path(__file__).resolve().parent.parent
WORKFLOWS = sorted((ROOT / ".github" / "workflows").glob("*.yml"))
UNTIL = re.compile(r"#\s*until (?P<date>\d{4}-\d{2}-\d{2}):\s*\S")


def load(name: str) -> Any:
    return yaml.safe_load((ROOT / name).read_text())


def assert_dated(exception: str, comment: str) -> None:
    """An exception lives until a date, with a reason; then someone looks again (docs/adr/0043)."""
    until = UNTIL.search(comment)
    assert until, f"{exception}: needs `# until YYYY-MM-DD: <reason>` on the line above"
    until_date = date.fromisoformat(until["date"])
    assert until_date >= date.today(), f"{exception}: expired"
    assert until_date <= date.today() + timedelta(days=30), (
        f"{exception}: at most 30 days ahead; renew it then, with a reason"
    )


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


DOCKERFILES = [ROOT / "Dockerfile", *sorted(ROOT.glob("*/Dockerfile"))]
COMPOSE_FILES = [
    *sorted(ROOT.glob("compose*.yaml")),
    *sorted(ROOT.glob("*/compose*.yaml")),
]
FROM = re.compile(
    r"FROM\s+(?:--platform=\S+\s+)?(?P<image>\S+)(?:\s+AS\s+(?P<stage>\S+))?",
    re.IGNORECASE,
)
IMAGE_TAG_DIGEST = re.compile(r"[\w./-]+:[\w.-]+@sha256:[0-9a-f]{64}")


def base_images(dockerfile: Path) -> list[str]:
    """Its images from a registry: not `scratch` (empty, nothing to pin), nor an earlier
    stage, by its name or by a name built from a build argument."""
    stages: set[str] = set()
    images = []
    for line in dockerfile.read_text().splitlines():
        if not line.upper().startswith("FROM"):
            continue
        match = FROM.fullmatch(line.strip())
        assert match, f"{dockerfile.relative_to(ROOT)}: cannot read {line!r}"
        named = re.sub(r"\$\{\w+\}", "*", match["image"])
        literal = match["image"].split("${")[0]
        a_stage = (
            literal == match["image"] or literal.endswith(("-", "_"))
        ) and fnmatch.filter(stages, named)
        if match["image"] != "scratch" and not a_stage:
            images.append(match["image"])
        if match["stage"]:
            stages.add(match["stage"])
    return images


def test_a_base_image_named_only_by_a_build_argument_is_still_checked(tmp_path):
    """`FROM ${IMAGE}` could be any registry image: only a name with a literal part
    matching an earlier stage counts as that stage."""
    dockerfile = tmp_path / "Dockerfile"
    dockerfile.write_text(
        "ARG TARGETARCH\nARG IMAGE\n"
        "FROM scratch AS tool-amd64\n"
        "FROM tool-${TARGETARCH} AS tool\n"
        "FROM ${IMAGE}\n"
        "FROM ${REGISTRY}-${NAME}\n"
        "FROM tool${TAG}\n"
    )

    assert base_images(dockerfile) == ["${IMAGE}", "${REGISTRY}-${NAME}", "tool${TAG}"]


def test_a_base_image_after_a_platform_flag_is_still_checked(tmp_path):
    dockerfile = tmp_path / "Dockerfile"
    dockerfile.write_text(
        "FROM --platform=$BUILDPLATFORM golang:1 AS build\nFROM --platform=linux/amd64 build\n"
    )

    assert base_images(dockerfile) == ["golang:1"]


class ComposeLoader(yaml.SafeLoader):
    """Reads Compose's own tags (`!reset`, `!override`) as the value they carry."""


ComposeLoader.add_multi_constructor(
    "!",
    lambda loader, _tag, node: (
        loader.construct_scalar(node)
        if isinstance(node, yaml.ScalarNode)
        else loader.construct_sequence(node)
        if isinstance(node, yaml.SequenceNode)
        else loader.construct_mapping(node)
    ),
)


def compose_images(compose: Path) -> list[str]:
    """Third-party images; one named by a variable is Pulse's own (a release, a load-test build)."""
    services = (yaml.load(compose.read_text(), ComposeLoader) or {}).get("services", {})
    return [
        service["image"]
        for service in services.values()
        if "image" in service and "${" not in service["image"]
    ]


def test_every_base_image_is_pinned_by_digest():
    """The tag is for people; the digest makes the CI build and the release build start from the same bytes."""
    references = [
        (dockerfile.relative_to(ROOT), image)
        for dockerfile in DOCKERFILES
        for image in base_images(dockerfile)
    ]
    references += [
        (compose.relative_to(ROOT), image)
        for compose in COMPOSE_FILES
        for image in compose_images(compose)
    ]
    unpinned = [
        f"{path}: {image}"
        for path, image in references
        if not IMAGE_TAG_DIGEST.fullmatch(image)
    ]

    assert len(DOCKERFILES) >= 5
    assert not unpinned, "Pin each as `name:tag@sha256:<index digest>`:\n" + "\n".join(
        unpinned
    )


def ci_step(job: str, name: str) -> Any:
    steps = load(".github/workflows/ci.yml")["jobs"][job]["steps"]
    (step,) = [step for step in steps if step.get("name") == name]
    return step


def test_the_audit_reads_both_requirement_files():
    """With --disable-pip, requirements-dev.txt's `-r requirements.txt` is not followed: Django would go unread."""
    step = ci_step("ci", "Known vulnerabilities in the packages (pip-audit)")
    lines = step["run"].splitlines()

    assert step.keys() == {"name", "run"}, (
        "no continue-on-error or if: the audit always gates"
    )
    assert "||" not in step["run"], "nothing may swallow the audit's exit status"
    (start,) = [
        number for number, line in enumerate(lines) if line.startswith("pip-audit ")
    ]
    end = start
    while lines[end].endswith("\\"):
        end += 1
    command = " ".join(line.rstrip("\\") for line in lines[start : end + 1]).split()
    files = [command[i + 1] for i, word in enumerate(command) if word == "-r"]

    assert {"--strict", "--no-deps", "--disable-pip"} <= set(command)
    assert sorted(files) == ["requirements-dev.txt", "requirements.txt"]
    for number, line in enumerate(lines):
        if line.startswith("ignore+="):
            assert_dated(line, lines[number - 1] if number else "")


def test_the_link_checker_is_pinned_by_digest_has_no_network_and_gates():
    step = ci_step("ci", "Links between the documents (lychee)")
    script = (ROOT / ".github/check-links").read_text()

    assert step.keys() == {"name", "run"}, "no continue-on-error or if:"
    assert step["run"] == ".github/check-links"
    assert "--network none" in script
    assert ':/repository:ro" --workdir / ' in script
    assert "--config /dev/null --offline --include-fragments " in script
    assert len(IMAGE_TAG_DIGEST.findall(script)) == script.count("lycheeverse/") == 1


@pytest.mark.skipif(shutil.which("docker") is None, reason="needs docker")
def test_no_file_in_the_repository_switches_the_link_checker_off(tmp_path):
    documents = ["README.md", "#notes.md", "é.md", "a[1].md"]
    settings = {
        "lychee.toml": 'exclude = [".*"]\n',
        ".lycheeignore": ".*\n",
        "pyproject.toml": '[tool.lychee]\nexclude = [".*"]\n',
    }
    for number, name in enumerate(documents):
        (tmp_path / name).write_text(f"[link](gone-{number}.md)\n")
    for name, text in settings.items():
        (tmp_path / name).write_text(text)
    for command in (["init", "--quiet"], ["add", "--", *documents, *settings]):
        subprocess.run(["git", *command], cwd=tmp_path, check=True)

    checked = subprocess.run(
        [ROOT / ".github/check-links"], cwd=tmp_path, capture_output=True, text=True
    )

    assert checked.returncode == 2, checked.stderr
    for number in range(len(documents)):
        assert f"gone-{number}.md" in checked.stdout


def test_every_grype_exception_has_a_reason_and_a_date():
    path = ROOT / ".grype.yaml"
    rules = yaml.safe_load(path.read_text())["ignore"]
    lines = path.read_text().splitlines()
    starts = [number for number, line in enumerate(lines) if re.match(r"\s*- ", line)]

    assert isinstance(rules, list)
    assert len(starts) == len(rules), "one `- ` line per rule, comments above each"
    for number in starts:
        assert_dated(lines[number].strip(), lines[number - 1])


def test_ci_scans_the_runtime_and_backup_images_for_fixable_high_vulnerabilities():
    for job, image in [("ci", "pulse:ci"), ("backup", "backup:ci")]:
        step = ci_step(
            job, "Image has no fixable high or critical vulnerability (grype)"
        )

        assert step.keys() == {"name", "uses", "with"}, (
            f"{job}: no continue-on-error or if: the scan always gates"
        )
        assert step["uses"].startswith("anchore/scan-action@")
        assert step["with"] == {
            "image": image,
            "config": ".grype.yaml",
            "only-fixed": True,
            "severity-cutoff": "high",
            "output-format": "table",
        }


def directories(paths: list[Path]) -> set[str]:
    return {
        "/" + str(path.parent.relative_to(ROOT)).removeprefix(".") for path in paths
    }


def ignored(entry: dict[str, Any]) -> dict[str, set[str]]:
    return {
        rule["dependency-name"]: set(rule.get("update-types", ["all"]))
        for rule in entry.get("ignore", [])
    }


def test_dependabot_watches_every_manifest():
    config = {
        entry["package-ecosystem"]: entry
        for entry in load(".github/dependabot.yml")["updates"]
    }
    requirements = [*ROOT.glob("requirements*.txt"), *ROOT.glob("*/requirements*.txt")]
    composes = [compose for compose in COMPOSE_FILES if compose_images(compose)]
    major = "version-update:semver-major"
    minor = "version-update:semver-minor"

    for ecosystem, manifests in [
        ("pip", requirements),
        ("docker", DOCKERFILES),
        ("docker-compose", composes),
    ]:
        missing = directories(manifests) - set(config[ecosystem]["directories"])
        assert not missing, (
            f"{ecosystem}: add {sorted(missing)} to .github/dependabot.yml"
        )
    assert config["github-actions"]["directory"] == "/"
    for ecosystem, entry in config.items():
        assert entry.get("cooldown") == {"default-days": 7}, (
            f"{ecosystem}: a release is offered after 7 days, unless it fixes a vulnerability"
        )
    assert config["pip"]["insecure-external-code-execution"] == "deny"
    assert ignored(config["pip"])["ruff"] == {"all"}
    assert ignored(config["docker"])["python"] == {major, minor}
    assert ignored(config["docker"])["postgres"] == {major}
    assert ignored(config["docker-compose"]) == {"postgres": {major}, "redis": {major}}


def test_the_release_attaches_an_sbom_and_provenance():
    """To both images it publishes: pulse and pulse-backup (docs/adr/0053)."""
    builds = {
        step["with"]["context"]: step["with"]
        for step in load(".github/workflows/release.yml")["jobs"]["build"]["steps"]
        if step.get("uses", "").startswith("docker/build-push-action@")
    }

    assert set(builds) == {".", "backup"}
    for context, build in builds.items():
        assert "push=true" in build["outputs"].split(","), context
        assert build["sbom"] is True, context
        assert build["provenance"] == "mode=max", context


def test_every_download_in_an_image_is_checked_by_its_sha256():
    """A file fetched by URL, restic's source (docs/adr/0052-offsite-backups.md), is the
    bytes its release's signed checksums name, or the build fails."""
    downloads = [
        (dockerfile.relative_to(ROOT), line.strip())
        for dockerfile in DOCKERFILES
        for line in dockerfile.read_text().replace("\\\n", " ").splitlines()
        if line.upper().startswith("ADD") and "://" in line
    ]
    unchecked = [
        f"{path}: {line}"
        for path, line in downloads
        if not re.search(r"--checksum=sha256:[0-9a-f]{64}\s", line)
    ]

    assert downloads
    assert not unchecked, "Add --checksum=sha256:<hex>:\n" + "\n".join(unchecked)


def test_the_backup_image_carries_the_licences_of_what_restic_is_built_from():
    """restic's binary is redistributed: its licence, Go's and its modules' travel
    with it (docs/THIRD_PARTY.md)."""
    dockerfile = (ROOT / "backup" / "Dockerfile").read_text().replace("\\\n", " ")

    assert "go mod vendor" in dockerfile
    assert "cp LICENSE /licenses/ " in dockerfile
    assert 'cp "$(go env GOROOT)/LICENSE" /licenses/go/' in dockerfile
    assert re.search(
        r"find \. -type f .*-iname 'licen\[cs\]e\*'.*-C /licenses/modules", dockerfile
    )
    assert "COPY --from=restic /licenses /usr/share/doc/restic" in dockerfile
