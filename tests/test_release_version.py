"""The release workflow's check that the tag is the API version the docs show,
info.version in docs/openapi.yaml (.github/release_version.py)."""

import runpy
import subprocess
import sys
from typing import Any

import pytest
import yaml

from tests.test_project_files import ROOT

SCRIPT = ROOT / ".github" / "release_version.py"
SCHEMA = "openapi: 3.0.3\ninfo:\n  title: Pulse API\n  version: {}\npaths: {{}}\n"


def mismatch(tag: str, version: str) -> Any:
    return runpy.run_path(str(SCRIPT))["mismatch"](tag, SCHEMA.format(version))


@pytest.mark.parametrize(
    ("tag", "version"), [("v0.2.0", "0.2.0"), ("v0.2.0-rc.1", "0.2.0-rc.1")]
)
def test_a_tag_that_is_the_version_passes(tag, version):
    assert mismatch(tag, version) is None


@pytest.mark.parametrize(
    ("tag", "version"),
    [
        ("v0.3.0", "0.2.0"),
        ("v0.2.0-rc.1", "0.2.0"),
        ("v0.2.0", "0.2.0-rc.1"),
        ("0.2.0", "0.2.0"),
    ],
)
def test_a_tag_that_is_not_the_version_fails_naming_both(tag, version):
    message = mismatch(tag, version)

    assert message is not None
    assert tag in message and version in message


def test_the_committed_schema_passes_for_its_own_version():
    version = yaml.safe_load((ROOT / "docs" / "openapi.yaml").read_text())["info"][
        "version"
    ]

    passed = subprocess.run(
        [sys.executable, str(SCRIPT), f"v{version}"], capture_output=True, text=True
    )
    failed = subprocess.run(
        [sys.executable, str(SCRIPT), "v999.0.0"], capture_output=True, text=True
    )

    assert passed.returncode == 0, passed.stderr
    assert failed.returncode == 1
    assert "v999.0.0" in failed.stderr and version in failed.stderr
