"""The weekly scan of what production runs (docs/adr/0053, D8; image-scan.yml).

    python .github/image_scan.py images     # the list job: TAG
    python .github/image_scan.py classify   # each image: IMAGE, PULL, SCAN, REPORT, RESULT
    python .github/image_scan.py report     # the report job: LISTED, IMAGES, RESULTS, TAG, RUN_URL

`images` prints the third-party images of the release's own compose.yaml, which
is what its hosts run. `classify` decides what one image's scan showed from the pull's and Grype's step
outcomes and Grype's JSON report, writes it to RESULT, and exits 1 unless the image
is clean: a scan that did not complete is never green. `report` opens, or comments
on, one issue labelled image-scan per kind of failure, and never closes one.
"""

import datetime
import json
import os
import subprocess
import sys
import tempfile
import unicodedata
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any

CLEAN = "clean"
FINDINGS = "findings"
COULD_NOT_PULL = "could_not_pull"
COULD_NOT_SCAN = "could_not_scan"
COULD_NOT_LIST = "could_not_list"

SAID = {
    CLEAN: "no fixable High or Critical vulnerability",
    FINDINGS: "fixable High or Critical vulnerabilities",
    COULD_NOT_PULL: "could not be pulled, so it was not scanned",
    COULD_NOT_SCAN: "was not scanned to the end",
    COULD_NOT_LIST: "the images to scan were not listed, so none was scanned",
}

LABEL = "image-scan"
TITLES = {
    FINDINGS: "Weekly image scan: fixable vulnerabilities in what production runs",
    COULD_NOT_PULL: "Weekly image scan: could not complete",
    COULD_NOT_SCAN: "Weekly image scan: could not complete",
    COULD_NOT_LIST: "Weekly image scan: could not complete",
}
SEVERITIES = ("High", "Critical")
ROWS_PER_IMAGE = 50
BODY_LIMIT = 60_000
VALUE_LIMIT = 200

Gh = Callable[[list[str]], subprocess.CompletedProcess[str]]


class Refused(Exception):
    """The report job fails: the reason is the message."""


# --- The images ------------------------------------------------------------------


def third_party_images(compose: str) -> list[str]:
    """Every image a compose.yaml runs that Pulse does not build, the demo profile
    left out."""
    import yaml  # Only the list job installs PyYAML.

    return [
        service["image"]
        for service in yaml.safe_load(compose)["services"].values()
        if "demo" not in service.get("profiles", []) and "build" not in service
    ]


# --- One image -------------------------------------------------------------------


def _grype_report(text: str | None) -> dict[str, Any] | None:
    if text is None:
        return None
    try:
        report = json.loads(text)
    except ValueError:
        return None
    if not isinstance(report, dict) or not isinstance(report.get("matches"), list):
        return None
    return report


def _field(value: Any) -> str:
    return value if isinstance(value, str) else ""


def _finding(match: Any) -> dict[str, str] | None:
    """A match Grype's verdict counts: High or Critical, with a fix. Ignored matches
    are in `ignoredMatches`, never in `matches`."""
    if not isinstance(match, dict):
        return None
    vulnerability = match.get("vulnerability")
    artifact = match.get("artifact")
    if not isinstance(vulnerability, dict) or not isinstance(artifact, dict):
        return None
    fix = vulnerability.get("fix")
    if not isinstance(fix, dict) or fix.get("state") != "fixed":
        return None
    if vulnerability.get("severity") not in SEVERITIES:
        return None
    versions = fix.get("versions")
    return {
        "id": _field(vulnerability.get("id")),
        "severity": _field(vulnerability.get("severity")),
        "package": _field(artifact.get("name")),
        "installed": _field(artifact.get("version")),
        "fixed_in": ", ".join(v for v in versions if isinstance(v, str))
        if isinstance(versions, list)
        else "",
        "type": _field(artifact.get("type")),
        "advisory": _field(vulnerability.get("dataSource")),
    }


def classify(
    image: str, pull: str, scan: str, report_text: str | None
) -> dict[str, Any]:
    """`pull` and `scan` are the steps' outcomes (success, failure, skipped,
    cancelled); Grype's own verdict is the scan step's."""
    report = _grype_report(report_text)
    if pull != "success":
        return _result(image, COULD_NOT_PULL, "the Pull step failed")
    if scan == "success":
        if report is None:
            return _result(
                image, COULD_NOT_SCAN, "Grype passed but left no readable report"
            )
        return _result(image, CLEAN)
    if scan != "failure":
        return _result(image, COULD_NOT_SCAN, f"the Grype step was {scan or 'not run'}")
    if report is None:
        return _result(
            image, COULD_NOT_SCAN, "Grype failed and left no readable report"
        )
    findings = [f for f in map(_finding, report["matches"]) if f is not None]
    if not findings:
        return _result(
            image,
            COULD_NOT_SCAN,
            "Grype failed, and its report holds no fixable High or Critical match",
        )
    return _result(image, FINDINGS, findings=findings)


def _result(
    image: str, kind: str, why: str = "", findings: list[dict[str, str]] | None = None
) -> dict[str, Any]:
    return {"image": image, "class": kind, "why": why, "findings": findings or []}


# --- The issues ------------------------------------------------------------------


def _code(value: str) -> str:
    """A value from an image or an advisory database, inert in Markdown and in a
    step's log: no mention, link, table cell, line break or workflow command
    (`::name::` at a line's start) can come out of it."""
    kept = "".join(
        " " if unicodedata.category(c)[0] in "CZ" else c for c in value if c not in "`|"
    )
    kept = " ".join(kept.split())[:VALUE_LIMIT]
    return f"`{kept}`" if kept else "-"


def _image_section(result: dict[str, Any]) -> str:
    said = SAID[result["class"]]
    if result.get("why"):
        said += f" ({result['why']})"
    lines = [f"### {_code(result['image'])}: {said}"]
    findings = result.get("findings", [])
    if result["class"] == FINDINGS:
        lines += [
            "",
            "| Vulnerability | Severity | Package | Installed | Fixed in | Type | Advisory |",
            "|---|---|---|---|---|---|---|",
        ]
        for finding in findings[:ROWS_PER_IMAGE]:
            lines.append(
                "| "
                + " | ".join(
                    _code(finding[key])
                    for key in (
                        "id",
                        "severity",
                        "package",
                        "installed",
                        "fixed_in",
                        "type",
                        "advisory",
                    )
                )
                + " |"
            )
        if len(findings) > ROWS_PER_IMAGE:
            lines += ["", f"And {len(findings) - ROWS_PER_IMAGE} more: see the run."]
    return "\n".join(lines)


def body(
    title: str, results: list[dict[str, Any]], tag: str, run_url: str, day: str
) -> str:
    if title == TITLES[FINDINGS]:
        opening = (
            f"The weekly image scan of {day} found fixable High or Critical "
            "vulnerabilities in images production runs."
        )
    else:
        opening = (
            f"The weekly image scan of {day} could not complete. What it could not "
            "check is not known to be clean."
        )
    parts = [
        opening,
        f"- Run: {run_url}\n- Release scanned: {_code(tag)}",
        *(
            _image_section(r)
            if r["class"] != COULD_NOT_LIST
            else f"{SAID[COULD_NOT_LIST]} ({r['why']})."
            for r in results
        ),
        "What to do: DEBUGGING.md, _The weekly image scan opened an issue_. "
        "Close this issue once a later scan is clean.",
    ]
    text = "\n\n".join(parts) + "\n"
    if len(text) > BODY_LIMIT:
        cut = "\n\n(Cut here: see the run for the rest.)\n"
        text = text[: text.rindex("\n", 0, BODY_LIMIT - len(cut))] + cut
    return text


def _gh(gh: Gh, *args: str) -> str:
    result = gh(list(args))
    if result.returncode != 0:
        raise Refused(f"gh {' '.join(args[:2])} failed: {result.stderr.strip()}")
    return result.stdout


def _open_issues(gh: Gh) -> list[dict[str, Any]]:
    listed = _gh(
        gh,
        "issue",
        "list",
        "--label",
        LABEL,
        "--state",
        "open",
        "--json",
        "number,title",
        "--limit",
        "200",
    )
    issues = json.loads(listed)
    if not isinstance(issues, list):
        raise Refused("gh issue list answered something other than a list")
    return issues


def report(
    results: list[dict[str, Any]],
    *,
    tag: str,
    run_url: str,
    day: str,
    gh: Gh,
    workdir: Path,
) -> list[str]:
    """Comments on, or creates, one issue per title; returns what it did, a line each."""
    by_title: dict[str, list[dict[str, Any]]] = {}
    for result in results:
        if result["class"] != CLEAN:
            by_title.setdefault(TITLES[result["class"]], []).append(result)
    if not by_title:
        return []
    _gh(
        gh,
        "label",
        "create",
        LABEL,
        "--force",
        "--color",
        "B60205",
        "--description",
        "The weekly scan of what production runs (image-scan.yml)",
    )
    issues = _open_issues(gh)
    done: list[str] = []
    for title, grouped in by_title.items():
        text = workdir / f"{len(done)}.md"
        text.write_text(body(title, grouped, tag, run_url, day))
        same = sorted(
            int(issue["number"]) for issue in issues if issue.get("title") == title
        )
        if same:
            _gh(gh, "issue", "comment", str(same[0]), "--body-file", str(text))
            done.append(f"Commented on #{same[0]}: {title}")
            if len(same) > 1:
                others = ", ".join(f"#{n}" for n in same[1:])
                done.append(f"Also open with the same title, left alone: {others}")
        else:
            _gh(
                gh,
                "issue",
                "create",
                "--title",
                title,
                "--label",
                LABEL,
                "--body-file",
                str(text),
            )
            done.append(f"Opened: {title}")
    return done


def collected(
    listed: bool, images: list[str], results: list[dict[str, Any]]
) -> list[dict[str, Any]]:
    """Every image the list job named, with its result; one it has none for was not
    scanned to the end."""
    if not listed or not images:
        return [_result("", COULD_NOT_LIST, "the list job failed, or listed no image")]
    found = {r["image"]: r for r in results}
    return [
        found.get(image, _result(image, COULD_NOT_SCAN, "the scan job left no result"))
        for image in images
    ]


# --- The workflow's calls ---------------------------------------------------------


def _run_gh(args: list[str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(["gh", *args], capture_output=True, text=True, check=False)


def _summary(environ: Mapping[str, str], line: str) -> None:
    print(line)
    path = environ.get("GITHUB_STEP_SUMMARY")
    if path:
        with open(path, "a") as file:
            file.write(line + "\n")


def _read(path: str) -> str | None:
    try:
        return Path(path).read_text() if path else None
    except OSError:
        return None


def main(argv: list[str], environ: Mapping[str, str]) -> int:
    match argv:
        case ["images"]:
            compose = subprocess.run(
                ["git", "show", f"{environ['TAG']}:compose.yaml"],
                stdout=subprocess.PIPE,
                text=True,
                check=True,
            ).stdout
            for image in third_party_images(compose):
                print(image)
            return 0
        case ["classify"]:
            result = classify(
                environ["IMAGE"],
                environ["PULL"],
                environ["SCAN"],
                _read(environ.get("REPORT", "")),
            )
            Path(environ["RESULT"]).write_text(json.dumps(result))
            why = f" ({result['why']})" if result["why"] else ""
            for finding in result["findings"][:ROWS_PER_IMAGE]:
                print(" ".join(_code(value) for value in finding.values()))
            _summary(environ, f"{environ['IMAGE']}: {SAID[result['class']]}{why}")
            return 0 if result["class"] == CLEAN else 1
        case ["report"]:
            images = json.loads(environ.get("IMAGES") or "[]")
            results = [
                json.loads(path.read_text())
                for path in sorted(Path(environ["RESULTS"]).glob("*/scan-result.json"))
            ]
            listed = environ["LISTED"] == "success" and isinstance(images, list)
            try:
                with tempfile.TemporaryDirectory() as workdir:
                    for line in report(
                        collected(listed, images, results),
                        tag=environ.get("TAG", ""),
                        run_url=environ["RUN_URL"],
                        day=datetime.datetime.now(datetime.UTC).date().isoformat(),
                        gh=_run_gh,
                        workdir=Path(workdir),
                    ):
                        _summary(environ, line)
            except Refused as refused:
                print(refused, file=sys.stderr)
                return 1
            return 0
        case _:
            print(__doc__, file=sys.stderr)
            return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:], os.environ))
