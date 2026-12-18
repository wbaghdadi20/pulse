"""The weekly scan of what production runs, and the issues it opens
(docs/adr/0053, D8; .github/workflows/image-scan.yml; .github/image_scan.py)."""

import json
import os
import runpy
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest
import yaml

ROOT = Path(__file__).resolve().parent.parent
SCRIPT = ROOT / ".github" / "image_scan.py"
SCAN: dict[str, Any] = runpy.run_path(str(SCRIPT))

FINDINGS_TITLE = "Weekly image scan: fixable vulnerabilities in what production runs"
INCOMPLETE_TITLE = "Weekly image scan: could not complete"
PULSE = "ghcr.io/acme/pulse:v0.3.0"
POSTGRES = "postgres:16@sha256:" + "1" * 64
RUN_URL = "https://github.com/acme/pulse/actions/runs/1"


def workflow(name: str) -> Any:
    # YAML 1.1 reads the key `on` as True.
    loaded = yaml.safe_load((ROOT / ".github" / "workflows" / name).read_text())
    loaded["on"] = loaded.pop(True)
    return loaded


def match(
    severity: str = "High",
    state: str = "fixed",
    package: str = "libssl3t64",
    vulnerability: str = "CVE-2026-0001",
) -> dict[str, Any]:
    """One entry of Grype's JSON `matches`, as `grype -o json` writes it."""
    return {
        "vulnerability": {
            "id": vulnerability,
            "dataSource": f"https://security-tracker.debian.org/tracker/{vulnerability}",
            "severity": severity,
            "fix": {"versions": ["3.5.10-1"], "state": state},
        },
        "artifact": {
            "name": package,
            "version": "3.5.9-1",
            "type": "deb",
            "locations": [{"path": "/var/lib/dpkg/status"}],
        },
    }


def grype(*matches: dict[str, Any], ignored: tuple[dict[str, Any], ...] = ()) -> str:
    return json.dumps(
        {"matches": list(matches), "ignoredMatches": list(ignored), "source": {}}
    )


# ---------------------------------------------------------------- one image


@pytest.mark.parametrize(
    ("pull", "scan", "report", "kind"),
    [
        ("failure", "skipped", None, "could_not_pull"),
        ("success", "failure", grype(match()), "findings"),
        ("success", "failure", grype(match("Critical")), "findings"),
        ("success", "failure", grype(match("Medium")), "could_not_scan"),
        ("success", "failure", grype(match(state="not-fixed")), "could_not_scan"),
        ("success", "failure", grype(match(state="wont-fix")), "could_not_scan"),
        ("success", "failure", grype(ignored=(match(),)), "could_not_scan"),
        ("success", "failure", None, "could_not_scan"),
        ("success", "failure", "{", "could_not_scan"),
        ("success", "failure", "[]", "could_not_scan"),
        ("success", "failure", '{"matches": "none"}', "could_not_scan"),
        ("success", "success", grype(), "clean"),
        ("success", "success", None, "could_not_scan"),
        ("success", "success", "", "could_not_scan"),
        ("success", "cancelled", grype(), "could_not_scan"),
        ("success", "skipped", None, "could_not_scan"),
        ("success", "", None, "could_not_scan"),
    ],
)
def test_each_outcome_is_classified_and_only_a_finished_scan_is_clean(
    pull, scan, report, kind
):
    assert SCAN["classify"](PULSE, pull, scan, report)["class"] == kind


def test_a_finding_keeps_what_the_issue_shows_and_nothing_from_inside_the_image():
    result = SCAN["classify"](
        PULSE, "success", "failure", grype(match(), match("Medium"))
    )

    assert result["findings"] == [
        {
            "id": "CVE-2026-0001",
            "severity": "High",
            "package": "libssl3t64",
            "installed": "3.5.9-1",
            "fixed_in": "3.5.10-1",
            "type": "deb",
            "advisory": "https://security-tracker.debian.org/tracker/CVE-2026-0001",
        }
    ]


def classify_step(
    tmp_path: Path, pull: str, scan: str, report: str | None
) -> tuple[subprocess.CompletedProcess[str], dict[str, Any], str]:
    report_path = tmp_path / "grype.json"
    if report is not None:
        report_path.write_text(report)
    summary = tmp_path / "summary"
    result = subprocess.run(
        ["python3", str(SCRIPT), "classify"],
        env={
            "PATH": os.environ["PATH"],
            "IMAGE": PULSE,
            "PULL": pull,
            "SCAN": scan,
            "REPORT": str(report_path),
            "RESULT": str(tmp_path / "scan-result.json"),
            "GITHUB_STEP_SUMMARY": str(summary),
        },
        capture_output=True,
        text=True,
        check=False,
    )
    written = json.loads((tmp_path / "scan-result.json").read_text())
    return result, written, summary.read_text()


@pytest.mark.parametrize(
    ("pull", "scan", "report", "code"),
    [
        ("success", "success", grype(), 0),
        ("success", "failure", grype(match()), 1),
        ("failure", "skipped", None, 1),
        ("success", "failure", None, 1),
        ("success", "success", None, 1),
    ],
)
def test_the_scan_job_is_red_for_everything_but_clean(
    tmp_path, pull, scan, report, code
):
    result, written, summary = classify_step(tmp_path, pull, scan, report)

    assert result.returncode == code, result.stderr
    assert written["image"] == PULSE
    assert summary.startswith(f"{PULSE}: ")


def test_the_step_log_lists_the_findings_and_the_summary_says_the_class(tmp_path):
    result, _, summary = classify_step(tmp_path, "success", "failure", grype(match()))

    assert "`CVE-2026-0001` `High` `libssl3t64` `3.5.9-1` `3.5.10-1`" in result.stdout
    assert summary == f"{PULSE}: fixable High or Critical vulnerabilities\n"


def test_a_value_from_an_image_cannot_run_a_workflow_command_in_the_log(tmp_path):
    hostile = match(
        vulnerability="::warning::spoofed",
        package="pkg\n::add-mask::v0.3.0\n::error title=x::injected",
    )

    result, _, _ = classify_step(tmp_path, "success", "failure", grype(hostile))

    finding, summary = result.stdout.splitlines()
    # The runner trims leading spaces before it looks for `::`.
    assert not finding.lstrip().startswith("::")
    assert "`pkg ::add-mask::v0.3.0 ::error title=x::injected`" in finding
    assert summary.startswith(PULSE)


# ---------------------------------------------------------------- the images


def git(repo: Path, *args: str) -> None:
    subprocess.run(
        ["git", "-c", "user.name=acme", "-c", "user.email=acme@example.com", *args],
        cwd=repo,
        check=True,
        capture_output=True,
    )


def listed_images(repo: Path, tag: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, str(SCRIPT), "images"],
        cwd=repo,
        env={"PATH": os.environ["PATH"], "TAG": tag},
        capture_output=True,
        text=True,
        check=False,
    )


def test_the_third_party_images_are_the_released_compose_yamls(tmp_path):
    released = {
        "services": {
            "api": {"build": "."},
            "redis": {"image": "redis:7@sha256:" + "a" * 64},
            "postgres": {"image": "postgres:16@sha256:" + "b" * 64},
            "flaky": {"image": "flaky:1", "profiles": ["demo"]},
        }
    }
    after = {
        "services": {
            **released["services"],
            "postgres": {"image": "postgres:16@sha256:" + "c" * 64},
            "proxy": {"image": "caddy:2@sha256:" + "d" * 64, "profiles": ["proxy"]},
        }
    }
    compose = tmp_path / "compose.yaml"
    git(tmp_path, "init", "--quiet")
    compose.write_text(yaml.safe_dump(released, sort_keys=False))
    git(tmp_path, "add", "compose.yaml")
    git(tmp_path, "commit", "--quiet", "--message", "v1")
    git(tmp_path, "tag", "v0.3.0")
    compose.write_text(yaml.safe_dump(after, sort_keys=False))
    git(tmp_path, "commit", "--quiet", "--all", "--message", "after")

    result = listed_images(tmp_path, "v0.3.0")

    assert result.returncode == 0, result.stderr
    assert result.stdout.splitlines() == [
        "redis:7@sha256:" + "a" * 64,
        "postgres:16@sha256:" + "b" * 64,
    ]
    assert listed_images(tmp_path, "v9.9.9").returncode != 0


# ---------------------------------------------------------------- the issues


class FakeGh:
    """gh as the report job calls it: argument lists in, the open issues out."""

    def __init__(self, open_issues: list[dict[str, Any]] | None = None) -> None:
        self.open_issues = open_issues or []
        self.calls: list[list[str]] = []
        self.bodies: list[str] = []
        self.fail: str | None = None

    def __call__(self, args: list[str]) -> subprocess.CompletedProcess[str]:
        self.calls.append(args)
        if "--body-file" in args:
            self.bodies.append(Path(args[args.index("--body-file") + 1]).read_text())
        if self.fail and " ".join(args[:2]) == self.fail:
            return subprocess.CompletedProcess(args, 1, "", "HTTP 403")
        out = json.dumps(self.open_issues) if args[:2] == ["issue", "list"] else ""
        return subprocess.CompletedProcess(args, 0, out, "")

    def commands(self) -> list[str]:
        return [" ".join(call[:2]) for call in self.calls]


def classified(image: str, pull: str, scan: str, report: str | None) -> dict[str, Any]:
    result: dict[str, Any] = SCAN["classify"](image, pull, scan, report)
    return result


def findings_in(image: str = PULSE, n: int = 1) -> dict[str, Any]:
    matches = [match(vulnerability=f"CVE-2026-{i:04d}") for i in range(n)]
    return classified(image, "success", "failure", grype(*matches))


def not_pulled(image: str = POSTGRES) -> dict[str, Any]:
    return classified(image, "failure", "skipped", None)


def clean(image: str = POSTGRES) -> dict[str, Any]:
    return classified(image, "success", "success", grype())


def report(gh: FakeGh, tmp_path: Path, *results: dict[str, Any]) -> list[str]:
    done: list[str] = SCAN["report"](
        list(results),
        tag="v0.3.0",
        run_url=RUN_URL,
        day="2026-12-21",
        gh=gh,
        workdir=tmp_path,
    )
    return done


def test_a_clean_run_calls_nothing(tmp_path):
    gh = FakeGh()

    assert report(gh, tmp_path, clean(), clean(PULSE)) == []
    assert gh.calls == []


def test_findings_with_no_open_issue_open_one(tmp_path):
    gh = FakeGh()

    done = report(gh, tmp_path, findings_in(), clean())

    assert gh.commands() == ["label create", "issue list", "issue create"]
    assert gh.calls[1] == [
        "issue",
        "list",
        "--label",
        "image-scan",
        "--state",
        "open",
        "--json",
        "number,title",
        "--limit",
        "200",
    ]
    create = gh.calls[2]
    assert create[create.index("--title") + 1] == FINDINGS_TITLE
    assert create[create.index("--label") + 1] == "image-scan"
    assert done == [f"Opened: {FINDINGS_TITLE}"]


def test_findings_with_the_issue_open_comment_on_it(tmp_path):
    gh = FakeGh([{"number": 7, "title": FINDINGS_TITLE}])

    done = report(gh, tmp_path, findings_in())

    assert gh.commands() == ["label create", "issue list", "issue comment"]
    assert gh.calls[2][:3] == ["issue", "comment", "7"]
    assert done == [f"Commented on #7: {FINDINGS_TITLE}"]


def test_two_open_with_the_title_the_oldest_gets_the_comment_and_the_run_says_so(
    tmp_path,
):
    gh = FakeGh(
        [
            {"number": 12, "title": INCOMPLETE_TITLE},
            {"number": 9, "title": INCOMPLETE_TITLE},
        ]
    )

    done = report(gh, tmp_path, not_pulled())

    assert gh.calls[2][:3] == ["issue", "comment", "9"]
    assert done == [
        f"Commented on #9: {INCOMPLETE_TITLE}",
        "Also open with the same title, left alone: #12",
    ]


def test_only_the_exact_title_matches(tmp_path):
    gh = FakeGh(
        [
            {"number": 3, "title": FINDINGS_TITLE + " (old)"},
            {"number": 4, "title": INCOMPLETE_TITLE},
        ]
    )

    report(gh, tmp_path, findings_in())

    assert gh.commands() == ["label create", "issue list", "issue create"]


def test_findings_and_a_failed_pull_go_to_two_issues_never_mixed(tmp_path):
    gh = FakeGh([{"number": 4, "title": INCOMPLETE_TITLE}])

    report(gh, tmp_path, findings_in(), not_pulled(), clean("redis:7"))

    assert gh.commands() == [
        "label create",
        "issue list",
        "issue create",
        "issue comment",
    ]
    findings, incomplete = gh.bodies
    assert PULSE in findings and POSTGRES not in findings
    assert POSTGRES in incomplete and PULSE not in incomplete
    assert "redis:7" not in findings + incomplete


def test_it_never_closes_or_edits_an_issue(tmp_path):
    gh = FakeGh([{"number": 1, "title": FINDINGS_TITLE}])

    report(gh, tmp_path, findings_in(), not_pulled())

    assert {call[1] for call in gh.calls} <= {"create", "list", "comment"}


def test_a_gh_failure_fails_the_report(tmp_path):
    gh = FakeGh()
    gh.fail = "issue create"

    with pytest.raises(SCAN["Refused"], match="gh issue create failed: HTTP 403"):
        report(gh, tmp_path, findings_in())


# ---------------------------------------------------------------- what an issue says


def test_a_findings_issue_names_the_run_the_release_and_each_finding(tmp_path):
    gh = FakeGh()

    report(gh, tmp_path, findings_in())

    (text,) = gh.bodies
    assert f"- Run: {RUN_URL}" in text
    assert "- Release scanned: `v0.3.0`" in text
    assert f"### `{PULSE}`: fixable High or Critical vulnerabilities" in text
    assert (
        "| `CVE-2026-0000` | `High` | `libssl3t64` | `3.5.9-1` | `3.5.10-1` | `deb` "
        "| `https://security-tracker.debian.org/tracker/CVE-2026-0000` |"
    ) in text
    assert "/var/lib/dpkg/status" not in text
    assert "2026-12-21" in text


def test_an_incomplete_issue_says_which_step_failed(tmp_path):
    gh = FakeGh()
    no_report = SCAN["classify"](PULSE, "success", "failure", None)

    report(gh, tmp_path, not_pulled(), no_report)

    (text,) = gh.bodies
    assert (
        f"### `{POSTGRES}`: could not be pulled, so it was not scanned"
        " (the Pull step failed)"
    ) in text
    assert (
        f"### `{PULSE}`: was not scanned to the end"
        " (Grype failed and left no readable report)"
    ) in text
    assert "not known to be clean" in text


def test_a_value_from_an_image_cannot_mention_link_or_break_the_table(tmp_path):
    gh = FakeGh()
    hostile = match(package="evil`|@alice\n# heading\u202e<img src=x>")
    result = SCAN["classify"](PULSE, "success", "failure", grype(hostile))

    report(gh, tmp_path, result)

    (text,) = gh.bodies
    (row,) = [line for line in text.splitlines() if line.startswith("| `CVE")]
    cells = row.split(" | ")
    assert len(cells) == 7
    assert cells[2] == "`evil@alice # heading <img src=x>`"
    assert "\n# heading" not in text


def test_fifty_rows_per_image_then_the_count_left(tmp_path):
    gh = FakeGh()

    report(gh, tmp_path, findings_in(n=60))

    (text,) = gh.bodies
    assert sum(line.startswith("| `CVE") for line in text.splitlines()) == 50
    assert "And 10 more: see the run." in text


def test_a_body_is_cut_at_60000_characters_between_two_lines(tmp_path):
    gh = FakeGh()
    package = "@alice/" + "p" * 15
    images = [
        classified(
            f"registry.example.com/image-{i}:v1",
            "success",
            "failure",
            grype(
                *(match(package=package, vulnerability=f"CVE-{n}") for n in range(50))
            ),
        )
        for i in range(12)
    ]

    report(gh, tmp_path, *images)

    (text,) = gh.bodies
    assert len(text) <= 60_000
    assert text.endswith("\n\n(Cut here: see the run for the rest.)\n")
    kept = text.removesuffix("\n\n(Cut here: see the run for the rest.)\n")
    last = kept.splitlines()[-1]
    assert last.startswith("| `CVE-") and last.endswith("` |")
    # An unclosed code span would leave the rest of a value as live Markdown.
    assert all(line.count("`") % 2 == 0 for line in kept.splitlines())


@pytest.mark.parametrize(
    ("listed", "images", "results", "kinds"),
    [
        ("failure", [], [], ["could_not_list"]),
        ("success", [], [], ["could_not_list"]),
        ("success", [PULSE, POSTGRES], ["clean"], ["clean", "could_not_scan"]),
    ],
)
def test_an_image_without_a_result_is_never_counted_clean(
    listed, images, results, kinds
):
    found = [clean(PULSE)] if results else []

    collected = SCAN["collected"](listed == "success", images, found)

    assert [r["class"] for r in collected] == kinds


def test_the_report_job_reads_every_result_and_calls_gh_with_argument_lists(tmp_path):
    results = tmp_path / "results"
    for index, written in enumerate([findings_in(), clean()]):
        (results / f"scan-result-{index}").mkdir(parents=True)
        (results / f"scan-result-{index}" / "scan-result.json").write_text(
            json.dumps(written)
        )
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    log = tmp_path / "gh-calls"
    (bin_dir / "gh").write_text(
        f"""#!/usr/bin/env python3
import json, sys
with open({str(log)!r}, "a") as f:
    f.write(json.dumps(sys.argv[1:]) + "\\n")
if sys.argv[1:3] == ["issue", "list"]:
    print("[]")
"""
    )
    (bin_dir / "gh").chmod(0o755)

    result = subprocess.run(
        ["python3", str(SCRIPT), "report"],
        env={
            "PATH": f"{bin_dir}:{os.environ['PATH']}",
            "LISTED": "success",
            "IMAGES": json.dumps([PULSE, POSTGRES, "redis:7"]),
            "TAG": "v0.3.0",
            "RESULTS": str(results),
            "RUN_URL": RUN_URL,
        },
        capture_output=True,
        text=True,
        check=False,
    )

    assert result.returncode == 0, result.stderr
    calls = [json.loads(line) for line in log.read_text().splitlines()]
    titles = [call[call.index("--title") + 1] for call in calls if "--title" in call]
    assert titles == [FINDINGS_TITLE, INCOMPLETE_TITLE]
    assert "Opened: Weekly image scan: could not complete" in result.stdout


# ---------------------------------------------------------------- the workflow


def test_the_scan_runs_weekly_and_on_demand_only_never_on_a_pull_request():
    scan = workflow("image-scan.yml")

    assert scan["on"] == {
        "schedule": [{"cron": "23 5 * * 1"}],
        "workflow_dispatch": {
            "inputs": {
                "report": {
                    "description": "Open or comment on the image-scan issue when the scan is not clean",
                    "type": "boolean",
                    "required": False,
                    "default": False,
                }
            }
        },
    }
    assert scan["permissions"] == {"contents": "read"}
    assert scan["concurrency"] == {"group": "image-scan", "cancel-in-progress": False}
    ci = workflow("ci.yml")
    assert not {"released-images-list", "released-images"} & set(ci["jobs"])


def test_the_weekly_scan_covers_both_release_images_and_every_third_party_one():
    jobs = workflow("image-scan.yml")["jobs"]
    steps = {step.get("id"): step for step in jobs["list"]["steps"]}
    images, release_step = steps["images"], steps["release"]

    # The third-party list is the release's compose.yaml, read from its tag.
    assert images["run"].startswith(
        'python .github/image_scan.py images > "$RUNNER_TEMP/images"\n'
    )
    assert images["env"]["TAG"] == "${{ steps.release.outputs.tag }}"
    assert jobs["list"]["steps"][0]["with"]["fetch-depth"] == 0
    # Where the release published them, by digest (.github/released_image.py).
    assert (
        'python .github/released_image.py "$TAG" pulse >> "$RUNNER_TEMP/images"\n'
        in images["run"]
    )
    assert (
        'backup=$(python .github/released_image.py "$TAG" pulse-backup)\n'
        in (images["run"])
    )
    assert "REGISTRY" not in images["env"]
    assert images["env"]["GH_TOKEN"] == "${{ github.token }}"
    assert images["env"]["GH_REPO"] == "${{ github.repository }}"
    # The release on main's head counts (released_tag.py), and once a release has
    # pulse-backup, a registry error fails instead of skipping it.
    assert release_step["run"] == 'python .github/released_tag.py >> "$GITHUB_OUTPUT"'
    assert 'docker buildx imagetools inspect "$backup" > /dev/null\n' in images["run"]
    assert "if docker buildx imagetools inspect" not in images["run"]
    assert "||" not in images["run"]
    for name in ("list", "scan"):
        assert jobs[name]["permissions"] == {"contents": "read", "packages": "read"}
    assert jobs["scan"]["needs"] == ["list"]
    assert jobs["scan"]["strategy"]["fail-fast"] is False


def test_each_image_gets_grypes_own_verdict_and_a_red_job_unless_clean():
    steps = workflow("image-scan.yml")["jobs"]["scan"]["steps"]
    by_name = {step.get("name"): step for step in steps}
    pull = by_name["Pull"]
    scan = by_name["No fixable high or critical vulnerability (grype)"]
    classify = by_name["What the scan showed"]

    assert pull["continue-on-error"] is True
    assert scan["if"] == "steps.pull.outcome == 'success'"
    assert scan["continue-on-error"] is True
    assert scan["uses"].startswith("anchore/scan-action@")
    assert scan["with"] == {
        "image": "${{ matrix.image }}",
        "config": ".grype.yaml",
        "only-fixed": True,
        "severity-cutoff": "high",
        "fail-build": True,
        "output-format": "json",
        "output-file": "${{ runner.temp }}/grype.json",
    }
    assert "continue-on-error" not in classify
    assert "if" not in classify
    assert classify["run"] == "python .github/image_scan.py classify"
    assert classify["env"]["PULL"] == "${{ steps.pull.outcome }}"
    assert classify["env"]["SCAN"] == "${{ steps.scan.outcome }}"
    assert steps.index(classify) == steps.index(scan) + 1


def test_report_runs_only_on_the_schedule_or_when_asked_and_only_after_a_failure():
    report_job = workflow("image-scan.yml")["jobs"]["report"]

    assert report_job["needs"] == ["list", "scan"]
    assert report_job["if"] == (
        "always() && (github.event_name == 'schedule' || inputs.report)"
        " && (needs.list.result != 'success' || needs.scan.result != 'success')"
    )
    assert report_job["permissions"] == {"contents": "read", "issues": "write"}
    (step,) = [s for s in report_job["steps"] if "run" in s]
    assert step["run"] == "python .github/image_scan.py report"
    assert step["env"]["GH_TOKEN"] == "${{ github.token }}"


def test_only_the_report_job_may_write_issues_and_no_checkout_keeps_a_token():
    writers = []
    for path in sorted((ROOT / ".github" / "workflows").glob("*.yml")):
        loaded = workflow(path.name)
        assert loaded.get("permissions", {}).get("issues") != "write", path.name
        for name, job in loaded["jobs"].items():
            if job.get("permissions", {}).get("issues") == "write":
                writers.append(f"{path.name}:{name}")
    assert writers == ["image-scan.yml:report"]
    for name, job in workflow("image-scan.yml")["jobs"].items():
        for step in job["steps"]:
            if step.get("uses", "").startswith("actions/checkout@"):
                assert step["with"]["persist-credentials"] is False, name
