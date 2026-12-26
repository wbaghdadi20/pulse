"""The secrets scan's rule for API keys (.gitleaks.toml), and the gitleaks version
pre-commit and CI run, which have to agree."""

import base64
import re
import tomllib
from typing import Any

import pytest
import yaml
from cryptography.fernet import Fernet

from apikeys import keys
from apikeys.openapi import EXAMPLE_KEY
from core import system_checks
from tests.conftest import token_for
from tests.test_project_files import ROOT, load


def config() -> Any:
    return tomllib.loads((ROOT / ".gitleaks.toml").read_text())


def rule() -> re.Pattern[str]:
    (pulse,) = [r for r in config()["rules"] if r["id"] == "pulse-api-key"]
    assert pulse["keywords"] == ["pulse_key_"]
    return re.compile(pulse["regex"])


def test_the_rule_finds_a_generated_key_in_a_line_of_code():
    key = keys.generate()

    found = rule().search(f'API_KEY = "{key}"')
    assert found is not None
    assert found[0] == key


def test_the_rule_finds_no_shorter_key():
    assert rule().search(keys.generate()[:-1]) is None


@pytest.mark.django_db
def test_the_rule_finds_no_access_token(user):
    assert rule().search(token_for(user)) is None


def allowlists() -> dict[str, Any]:
    return {a["description"]: a for a in config()["allowlists"]}


PLACEHOLDER_SECRETS_KEYS = [
    "ZGV2ZWxvcG1lbnQtb25seS1ub3QtYS1zZWNyZXQtMDE=",
    "Y2ktb25seS1ub3QtYS1zZWNyZXQta2V5LTAxMjM0NTY=",
    "c3RhcnQtY2hlY2tzLXRlc3Qtbm90LWEtc2VjcmV0LTA=",
    "bG9hZHRlc3Qtb25seS1ub3QtYS1zZWNyZXQtMDEyMzQ=",
]


def test_only_the_example_key_the_empty_template_secret_and_the_placeholder_secrets_keys_are_allowed():
    allowed = allowlists()
    example = allowed.pop("The documented example key")
    template = allowed.pop("The empty PULSE_JWT_SECRET= of the production template")
    placeholders = allowed.pop("The placeholder PULSE_SECRETS_KEY values")

    assert allowed == {}
    assert example == {
        "description": "The documented example key",
        "regexes": [f"^{EXAMPLE_KEY}$"],
    }
    assert keys.is_well_formed(EXAMPLE_KEY)
    assert template == {
        "description": "The empty PULSE_JWT_SECRET= of the production template",
        "condition": "AND",
        "paths": [r"^\.env\.production\.example$"],
        "regexTarget": "match",
        "regexes": [r"^PULSE_JWT_SECRET=\nPULSE_JWT_TTL_SECONDS=\d+\s?$"],
    }
    assert placeholders == {
        "description": "The placeholder PULSE_SECRETS_KEY values",
        "regexes": [f"^{key}$" for key in PLACEHOLDER_SECRETS_KEYS],
    }


def test_the_placeholder_secrets_keys_are_the_refused_ones_and_allow_no_other_key():
    assert set(PLACEHOLDER_SECRETS_KEYS) == system_checks.PLACEHOLDER_SECRETS_KEYS
    for key in PLACEHOLDER_SECRETS_KEYS:
        assert b"not-a-secret" in base64.urlsafe_b64decode(key)
    regexes = allowlists()["The placeholder PULSE_SECRETS_KEY values"]["regexes"]

    fresh = Fernet.generate_key().decode()
    assert not any(re.search(regex, fresh) for regex in regexes)


def test_the_template_allowance_takes_only_the_empty_secret_and_its_next_line():
    """generic-api-key's match runs from the empty secret into the next line, so
    the allowance names that line too: any other next line is still found."""
    (pair,) = allowlists()["The empty PULSE_JWT_SECRET= of the production template"][
        "regexes"
    ]

    assert re.search(pair, "PULSE_JWT_SECRET=\nPULSE_JWT_TTL_SECONDS=900")
    assert re.search(pair, "PULSE_JWT_SECRET=\nPULSE_JWT_TTL_SECONDS=900\n")
    assert not re.search(pair, "PULSE_JWT_SECRET=" + "x" * 43 + "\n")
    assert not re.search(pair, "OTHER_SECRET=\nPULSE_JWT_TTL_SECONDS=900")
    assert not re.search(pair, f"PULSE_JWT_SECRET=\nPULSE_API_KEY={keys.generate()}")
    assert not re.search(pair, "PULSE_JWT_SECRET=\nPULSE_JWT_TTL_SECONDS=900x1")


def test_ci_scans_with_the_gitleaks_version_the_pre_commit_hook_runs():
    (hook,) = [
        repo
        for repo in load(".pre-commit-config.yaml")["repos"]
        if repo["repo"] == "https://github.com/gitleaks/gitleaks"
    ]
    ci = yaml.safe_load((ROOT / ".github/workflows/ci.yml").read_text())
    (step,) = [
        s
        for s in ci["jobs"]["checks"]["steps"]
        if s.get("name") == "Secrets (gitleaks)"
    ]

    assert hook["rev"] == f"v{step['env']['GITLEAKS_VERSION']}"
    assert ci["jobs"]["checks"]["steps"][0]["with"]["fetch-depth"] == 0
