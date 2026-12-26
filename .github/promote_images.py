"""Tags the release's two tested images; release.yml's promote job runs it with TAG,
PULSE and BACKUP (docs/adr/0053, README, Releases):

    python .github/promote_images.py

Every tag is judged before one is written. A version's tag never moves: another digest
under it is a refusal. `latest` moves to a newer full release only.
"""

import os
import re
import subprocess
import sys
from collections.abc import Callable, Mapping
from typing import NamedTuple, Protocol

VERSION = re.compile(r"v(\d+)\.(\d+)\.(\d+)(-[0-9A-Za-z][0-9A-Za-z.-]*)?")
REFERENCE = re.compile(
    r"(?P<name>[a-z0-9][a-z0-9./_:-]*)@(?P<digest>sha256:[0-9a-f]{64})"
)
DIGEST = re.compile(r"sha256:[0-9a-f]{64}")
LATEST = "latest"
DOCKER_TIMEOUT_S = 60

DIGEST_FORMAT = "{{.Manifest.Digest}}"
VERSION_FORMAT = '{{index .Image.Config.Labels "org.opencontainers.image.version"}}'

Docker = Callable[[list[str]], subprocess.CompletedProcess[str]]


class Refused(Exception):
    """The release stops: the reason is the message."""


class Registry(Protocol):
    def digest(self, tag: str) -> str | None:
        """What the tag names, None only when the registry says there is no such tag."""

    def version(self, reference: str) -> str: ...

    def write(self, tag: str, reference: str) -> None: ...


class DockerRegistry:
    def __init__(self, docker: Docker) -> None:
        self._docker = docker

    def _inspect(
        self, reference: str, template: str
    ) -> subprocess.CompletedProcess[str]:
        return self._docker(
            ["buildx", "imagetools", "inspect", reference, "--format", template]
        )

    def digest(self, tag: str) -> str | None:
        result = self._inspect(tag, DIGEST_FORMAT)
        if result.returncode != 0:
            # buildx has no exit code for a 404: this line, naming this tag, is its only sign.
            if result.stderr.strip().splitlines()[-1:] == [f"ERROR: {tag}: not found"]:
                return None
            raise Refused(f"{tag} cannot be read: {result.stderr.strip()}")
        found = result.stdout.strip()
        if DIGEST.fullmatch(found) is None:
            raise Refused(f"{tag} cannot be read: {found!r} is not a digest")
        return found

    def version(self, reference: str) -> str:
        result = self._inspect(reference, VERSION_FORMAT)
        if result.returncode != 0:
            raise Refused(
                f"{reference}: its version cannot be read: {result.stderr.strip()}"
            )
        return result.stdout.strip()

    def write(self, tag: str, reference: str) -> None:
        result = self._docker(
            ["buildx", "imagetools", "create", "--tag", tag, reference]
        )
        if result.returncode != 0:
            raise Refused(
                f"{tag} was not written: {result.stderr.strip()}\n"
                "Run this job again (Re-run failed jobs): it completes the same digests"
            )


class Image(NamedTuple):
    name: str
    digest: str

    @property
    def reference(self) -> str:
        return f"{self.name}@{self.digest}"


class Held(NamedTuple):
    """A tag that must name `image` in the end, and what it named when it was judged."""

    tag: str
    image: Image
    judged: str | None


def _image(reference: str) -> Image:
    found = REFERENCE.fullmatch(reference)
    if found is None:
        raise Refused(
            f"{reference!r} is not an image reference by digest (name@sha256:<64 hex>)"
        )
    return Image(found["name"], found["digest"])


def _full_release(version: str) -> tuple[int, int, int] | None:
    """Its numbers, to compare; None for a pre-release or anything else."""
    found = VERSION.fullmatch(version)
    if found is None or found[4] is not None:
        return None
    return int(found[1]), int(found[2]), int(found[3])


def _latest_stays(version: str, image: Image, current: str, registry: Registry) -> bool:
    """Whether `latest` names a newer release than `version`."""
    holds = registry.version(f"{image.name}@{current}")
    held, ours = _full_release(holds), _full_release(version)
    if held is None or ours is None or held == ours:
        raise Refused(
            f"{image.name}:{LATEST} names {current}, whose version is {holds!r}: whether "
            f"{version} is newer cannot be told; nothing was tagged. Point it at the "
            "newest release, then run this job again (README, Releases, Cutting one, step 3)"
        )
    return held > ours


def _tags_to_hold(version: str, images: list[Image], registry: Registry) -> list[Held]:
    """The version's tags first: `latest` then never names a release whose other image
    is not tagged."""
    held = []
    conflicts = []
    for image in images:
        tag = f"{image.name}:{version}"
        current = registry.digest(tag)
        if current not in (None, image.digest):
            conflicts.append(f"{tag} names {current}, this run built {image.digest}")
        held.append(Held(tag, image, current))
    if conflicts:
        raise Refused(
            "\n".join(conflicts)
            + f"\nA version's tag never moves: nothing was tagged. If {version} is "
            "published, it stands and there is nothing to do; if not, release the next "
            "version (README, Releases, Cutting one, step 3)"
        )
    if _full_release(version) is None:
        return held
    for image in images:
        tag = f"{image.name}:{LATEST}"
        current = registry.digest(tag)
        if current in (None, image.digest) or not _latest_stays(
            version, image, current, registry
        ):
            held.append(Held(tag, image, current))
    return held


def _moved(tag: str, now: str | None, expected: str | None) -> Refused:
    return Refused(
        f"{tag} names {now or 'nothing'}, not {expected or 'nothing'}: someone else wrote "
        "it during this run. This job stops, and notes publishes nothing (README, "
        "Releases, Cutting one, step 3)"
    )


def _summary(images: list[Image], tags: list[str]) -> str:
    rows = []
    for image in images:
        prefix = f"{image.name}:"
        names = [tag.removeprefix(prefix) for tag in tags if tag.startswith(prefix)]
        rows.append(f"| `{image.name}` | {' '.join(names)} | `{image.digest}` |")
    return "\n".join(
        ["## Images", "", "| Image | Tags | Digest |", "|---|---|---|", *rows, ""]
    )


def promote(version: str, references: tuple[str, ...], registry: Registry) -> str:
    """Gives each image its tags; the run's summary."""
    if VERSION.fullmatch(version) is None:
        raise Refused(f"{version!r} is not a version tag such as v0.3.0 or v0.3.0-rc.1")
    images = [_image(reference) for reference in references]
    held = _tags_to_hold(version, images, registry)
    # The registry has no "only if unchanged". Reading again just before each write leaves
    # the moment between the two: a tag someone else writes then is overwritten, unseen.
    for tag, image, judged in held:
        now = registry.digest(tag)
        if now != judged:
            raise _moved(tag, now, judged)
        if now != image.digest:
            registry.write(tag, image.reference)
    # What was written over this run's tags since.
    for tag, image, _ in held:
        now = registry.digest(tag)
        if now != image.digest:
            raise _moved(tag, now, image.digest)
    return _summary(images, [tag for tag, _, _ in held])


def _run_docker(
    arguments: list[str], timeout_s: float = DOCKER_TIMEOUT_S
) -> subprocess.CompletedProcess[str]:
    command = ["docker", *arguments]
    try:
        return subprocess.run(
            command, capture_output=True, text=True, check=False, timeout=timeout_s
        )
    except subprocess.TimeoutExpired:
        return subprocess.CompletedProcess(
            command, 124, "", f"no answer within {timeout_s} s"
        )


def main(environ: Mapping[str, str]) -> int:
    try:
        summary = promote(
            environ["TAG"],
            (environ["PULSE"], environ["BACKUP"]),
            DockerRegistry(_run_docker),
        )
    except Refused as refused:
        print(refused, file=sys.stderr)
        return 1
    print(summary)
    with open(environ["GITHUB_STEP_SUMMARY"], "a") as file:
        file.write(summary)
    return 0


if __name__ == "__main__":
    sys.exit(main(os.environ))
