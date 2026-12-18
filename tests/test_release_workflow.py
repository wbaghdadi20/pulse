"""The release builds each image once, tests those bytes, then only tags them (docs/adr/0053)."""

from pathlib import Path
from typing import Any

import yaml

from tests.test_supply_chain import IMAGE_TAG_DIGEST

ROOT = Path(__file__).resolve().parent.parent


def workflow(name: str) -> Any:
    # YAML 1.1 reads the key `on` as True.
    loaded = yaml.safe_load((ROOT / ".github" / "workflows" / name).read_text())
    loaded["on"] = loaded.pop(True)
    return loaded


def release() -> Any:
    return workflow("release.yml")


def ci() -> Any:
    return workflow("ci.yml")


def needs(job: dict[str, Any]) -> set[str]:
    value = job.get("needs", [])
    return {value} if isinstance(value, str) else set(value)


def steps_using(job: dict[str, Any], action: str) -> list[dict[str, Any]]:
    return [
        step
        for step in job.get("steps", [])
        if step.get("uses", "").startswith(f"{action}@")
    ]


def test_the_release_checks_the_tag_then_builds_then_tests_then_promotes():
    jobs = release()["jobs"]

    assert set(jobs) == {"version", "build", "ci", "promote", "notes"}
    assert needs(jobs["version"]) == set()
    assert needs(jobs["build"]) == {"version"}
    assert needs(jobs["ci"]) == {"build"}
    assert needs(jobs["promote"]) == {"version", "build", "ci"}


def test_the_release_page_is_published_only_after_promote_and_only_for_a_tag():
    job = release()["jobs"]["notes"]

    assert needs(job) == {"version", "build", "promote"}
    assert job["if"] == "startsWith(github.ref, 'refs/tags/v')"


def test_only_notes_can_write_the_repository_and_its_checkout_keeps_no_token():
    jobs = release()["jobs"]
    writers = {
        name
        for name, job in jobs.items()
        if job.get("permissions", {}).get("contents") == "write"
    }
    (checkout,) = steps_using(jobs["notes"], "actions/checkout")

    assert writers == {"notes"}
    assert jobs["notes"]["permissions"] == {"contents": "write"}
    assert checkout["with"]["persist-credentials"] is False


def test_notes_publishes_the_tested_digests_handed_through_env_only():
    (publish,) = [step for step in release()["jobs"]["notes"]["steps"] if "run" in step]

    assert publish["run"] == "python .github/release_notes.py publish"
    assert publish["env"] == {
        "GH_TOKEN": "${{ github.token }}",
        "GH_REPO": "${{ github.repository }}",
        "TAG": "${{ github.ref_name }}",
        "PULSE": "${{ needs.build.outputs.pulse }}",
        "BACKUP": "${{ needs.build.outputs.backup }}",
    }
    assert "continue-on-error" not in publish


def test_ci_runs_on_the_digests_the_build_pushed():
    job = release()["jobs"]["ci"]

    assert job["uses"] == "./.github/workflows/ci.yml"
    assert job["with"] == {
        "image": "${{ needs.build.outputs.pulse }}",
        "backup_image": "${{ needs.build.outputs.backup }}",
    }


def test_only_build_and_promote_can_write_packages():
    workflow_ = release()
    writers = {
        name
        for name, job in workflow_["jobs"].items()
        if job.get("permissions", {}).get("packages") == "write"
    }

    assert workflow_["permissions"] == {"contents": "read"}
    assert writers == {"build", "promote"}
    assert workflow_["jobs"]["ci"]["permissions"] == {
        "contents": "read",
        "packages": "read",
    }
    assert workflow_["jobs"]["version"].get("permissions") is None


def test_the_build_pushes_both_images_by_digest_with_an_sbom_and_provenance():
    job = release()["jobs"]["build"]
    builds = {
        step["with"]["context"]: step
        for step in steps_using(job, "docker/build-push-action")
    }

    assert set(builds) == {".", "backup"}
    for context, step in builds.items():
        settings = step["with"]
        assert settings["sbom"] is True, context
        assert settings["provenance"] == "mode=max", context
        assert "tags" not in settings, f"{context}: a tag is promote's, after ci"
        assert settings.get("push") in (None, False), (
            f"{context}: pushed by `outputs` only"
        )
        outputs = settings["outputs"].split(",")
        assert outputs[0] == "type=image", context
        assert {"push-by-digest=true", "name-canonical=true", "push=true"} <= set(
            outputs
        ), context
    for output in ("pulse", "backup"):
        assert "@${{ steps." in job["outputs"][output], (
            f"{output}: a reference by digest"
        )


def test_promote_tags_the_tested_digests_never_a_tag_with_the_semver_rule():
    job = release()["jobs"]["promote"]
    run = "\n".join(step.get("run", "") for step in job["steps"])
    env = {
        key: value
        for step in job["steps"]
        for key, value in step.get("env", {}).items()
    }
    metadata = steps_using(job, "docker/metadata-action")

    assert "docker buildx imagetools create" in run
    assert {
        "${{ needs.build.outputs.pulse }}",
        "${{ needs.build.outputs.backup }}",
    } <= set(env.values())
    assert steps_using(job, "docker/build-push-action") == []
    # The rule that leaves `latest` where it is on a pre-release such as v0.3.0-rc.1.
    assert len(metadata) == 2
    for step in metadata:
        assert step["with"]["tags"] == "type=semver,pattern=v{{version}}"
    assert "GITHUB_STEP_SUMMARY" in run
    assert "docker buildx imagetools inspect" in run
    assert 'test "$digest" = "${reference#*@}"' in run


def test_promote_runs_only_for_a_pushed_tag():
    workflow_ = release()
    (check,) = [
        step
        for step in workflow_["jobs"]["version"]["steps"]
        if "release_version.py" in step.get("run", "")
    ]

    assert workflow_["on"]["push"] == {"tags": ["v*.*.*"]}
    assert "workflow_dispatch" in workflow_["on"]
    assert workflow_["jobs"]["promote"]["if"] == "github.event_name == 'push'"
    assert check["if"] == "github.event_name == 'push'"
    for name in ("version", "ci"):
        assert "if" not in workflow_["jobs"][name], f"{name} runs on a rehearsal too"


def test_a_rehearsal_builds_only_from_main():
    """A rehearsal started on another branch pushes nothing."""
    assert release()["jobs"]["build"]["if"] == (
        "github.event_name == 'push' || github.ref == 'refs/heads/main'"
    )


def test_a_tag_on_a_commit_outside_main_builds_nothing():
    """A tag publishes the commit it names: only a commit main has may be published."""
    version = release()["jobs"]["version"]
    (checkout,) = steps_using(version, "actions/checkout")
    (check,) = [
        step
        for step in version["steps"]
        if "merge-base --is-ancestor" in step.get("run", "")
    ]

    assert checkout["with"]["fetch-depth"] == 0
    assert check["if"] == "github.event_name == 'push'"
    assert "git fetch --no-tags origin main" in check["run"]
    assert 'git merge-base --is-ancestor "$GITHUB_SHA" FETCH_HEAD' in check["run"]
    assert "continue-on-error" not in check
    assert needs(release()["jobs"]["build"]) == {"version"}


def test_two_releases_never_promote_at_once():
    assert release()["concurrency"] == {
        "group": "release",
        "cancel-in-progress": False,
    }


def test_a_releases_ci_never_waits_in_mains_queue():
    assert ci()["concurrency"] == {
        "group": "ci-${{ github.ref }}${{ inputs.image && '-candidates' || '' }}",
        "cancel-in-progress": "${{ github.event_name == 'pull_request' }}",
    }


def test_ci_can_be_handed_the_images_to_test():
    inputs = ci()["on"]["workflow_call"]["inputs"]

    assert set(inputs) == {"image", "backup_image"}
    for name, value in inputs.items():
        assert value == {
            "type": "string",
            "required": False,
            "default": "",
            "description": value["description"],
        }, name


# Each job's step that makes the image the later steps use, and the input it pulls instead.
IMAGE_STEPS = [
    ("ci", "Image builds (docker build), or the release's (docker pull)", "image"),
    ("backup", "Build, or the release's image (docker pull)", "backup_image"),
    (
        "compat",
        "Release drill (the last release on this schema, then a rollback)",
        "image",
    ),
]


def step_named(job: str, name: str) -> dict[str, Any]:
    steps: list[dict[str, Any]] = ci()["jobs"][job]["steps"]
    (step,) = [step for step in steps if step.get("name") == name]
    return step


def test_each_job_pulls_the_given_image_by_digest_instead_of_building():
    for job, name, given in IMAGE_STEPS:
        step = step_named(job, name)

        assert step["env"]["IMAGE"] == f"${{{{ inputs.{given} }}}}", job
        assert 'docker pull "$IMAGE"' in step["run"], job
        assert "*@sha256:*" in step["run"], f"{job}: a tag could be moved meanwhile"
        if job != "compat":
            assert "if" not in step, f"{job}: the image is always made"


def test_the_compose_job_runs_the_release_overlay_by_digest_through_deploy_release():
    """As a host runs it (docs/adr/0053, amended 2026-12-18): every Compose command through
    deploy/release, on digests recorded as `deploy/release verify` records them."""
    job = ci()["jobs"]["compose"]
    step = step_named("compose", "Images by digest, recorded as a host records them")

    assert job["env"]["COMPOSE"] == "deploy/release compose"
    for other in job["steps"]:
        assert "docker compose" not in other.get("run", "") or other["name"] == (
            "Only through deploy/release"
        ), other["name"]
    assert step["env"] == {
        "IMAGE": "${{ inputs.image }}",
        "BACKUP_IMAGE": "${{ inputs.backup_image }}",
    }
    assert (
        'echo "PULSE_VERSION=v0.0.0-ci" >> .env'
        in step_named("compose", "A production .env from the template")["run"]
    )
    # A pull request's images: from the job's own registry, never from Docker Hub.
    (registry,) = job["services"].values()
    assert IMAGE_TAG_DIGEST.fullmatch(registry["image"])
    assert registry["ports"] == ["127.0.0.1:5000:5000"]
    assert "registry=localhost:5000" in step["run"]
    # Pulled again by digest under a tag the registry does not have, as a candidate is.
    assert (
        'docker image rm "$registry/pulse:pushed" "$registry/pulse-backup:pushed"'
        in (step["run"])
    )
    assert (
        '"$registry/pulse@sha256:"*" $registry/pulse-backup@sha256:"*) ;;'
        in step["run"]
    )
    assert (
        'printf \'v0.0.0-ci pulse %s\\nv0.0.0-ci pulse-backup %s\\n\' "$pulse" "$backup"'
        " > .release-images"
    ) in step["run"]
    bare = step_named("compose", "Only through deploy/release")["run"]
    # Compose may stop at the first image it reads, pulse's or pulse-backup's.
    assert bare.startswith(
        "if docker compose -f compose.yaml -f compose.release.yaml config --quiet"
    )
    assert "exit 1" in bare
    assert "required variable PULSE_(BACKUP_)?DIGEST is missing a value" in bare
    assert "--build" not in step_named("compose", "Starts healthy")["run"]


def test_the_jobs_that_pull_a_release_candidate_log_in_only_when_given_one():
    for job in ("ci", "backup", "compose"):
        definition = ci()["jobs"][job]
        (login,) = steps_using(definition, "docker/login-action")

        assert definition["permissions"] == {"contents": "read", "packages": "read"}
        assert login["if"] == "inputs.image || inputs.backup_image", job
    assert ci()["permissions"] == {"contents": "read"}


def test_what_production_runs_is_scanned_weekly_and_blocks_nothing():
    jobs = ci()["jobs"]
    weekly = (
        "${{ !inputs.image && (github.event_name == 'schedule'"
        " || github.event_name == 'workflow_dispatch') }}"
    )

    for name in ("released-images-list", "released-images"):
        job = jobs[name]
        assert job["if"] == weekly, name
        assert job["permissions"] == {"contents": "read", "packages": "read"}, name
    assert needs(jobs["released-images"]) == {"released-images-list"}
    for name, job in jobs.items():
        if not name.startswith("released-images"):
            assert not needs(job) & {"released-images-list", "released-images"}, name


def test_the_weekly_scan_covers_both_release_images_and_every_third_party_one():
    jobs = ci()["jobs"]
    (images,) = [
        step
        for step in jobs["released-images-list"]["steps"]
        if step.get("id") == "images"
    ]
    (scan,) = steps_using(jobs["released-images"], "anchore/scan-action")

    # The third-party list is read from compose.yaml, so a new image is scanned too.
    assert 'yaml.safe_load(open("compose.yaml"))' in images["run"]
    assert '"demo" not in service.get("profiles", [])' in images["run"]
    assert '"$REGISTRY/pulse:$TAG"' in images["run"]
    assert '"$REGISTRY/pulse-backup:$TAG"' in images["run"]
    # The release on main's head counts (released_tag.py), and once a release has
    # pulse-backup, a registry error fails instead of skipping it.
    (release_step,) = [
        step
        for step in jobs["released-images-list"]["steps"]
        if step.get("id") == "release"
    ]
    assert release_step["run"] == 'python .github/released_tag.py >> "$GITHUB_OUTPUT"'
    assert (
        'docker buildx imagetools inspect "$REGISTRY/pulse-backup:$TAG" > /dev/null\n'
        in images["run"]
    )
    assert "if docker buildx imagetools inspect" not in images["run"]
    assert "||" not in images["run"]
    assert scan["with"] == {
        "image": "${{ matrix.image }}",
        "config": ".grype.yaml",
        "only-fixed": True,
        "severity-cutoff": "high",
        "output-format": "table",
    }
    assert "if" not in scan
    assert "continue-on-error" not in scan
