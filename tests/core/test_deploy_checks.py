"""Django's deployment checklist (`check --deploy`) passes on production settings."""

import importlib
import secrets
from io import StringIO

import pytest
from django.core.management import call_command
from django.core.management.base import SystemCheckError

from tests.core.test_https import HTTPS_SETTINGS


@pytest.fixture
def production(settings) -> None:
    """What .env.production.example gives, once its blanks are filled."""
    settings.DEBUG = False
    settings.SECRET_KEY = secrets.token_urlsafe(50)
    settings.ALLOWED_HOSTS = ["pulse.example.com", "localhost"]
    for name, value in HTTPS_SETTINGS.items():
        setattr(settings, name, value)
    # Tests swap every mailer for the in-memory one, which the checklist refuses.
    settings.MAILERS = importlib.import_module("config.settings").MAILERS


def deploy_check() -> str:
    """What `make deploy-check` prints; raises where it would exit 1."""
    out, err = StringIO(), StringIO()
    call_command("check", deploy=True, fail_level="WARNING", stdout=out, stderr=err)
    return out.getvalue() + err.getvalue()


def test_production_settings_pass_the_deploy_checks(production):
    deploy_check()


def test_the_kept_alert_url_is_shown_and_passes_the_deploy_checks(production, settings):
    """The upgrade to 0.3.0 keeps PULSE_WEBHOOK_URL for a rollback (README)."""
    settings.PULSE_RETIRED_SETTINGS = ["PULSE_WEBHOOK_URL"]

    printed = deploy_check()

    assert "(pulse.I001) PULSE_WEBHOOK_URL is no longer read" in printed


def test_only_the_hsts_scope_warnings_are_silenced(settings):
    """includeSubDomains and preload wait for Pulse's own host name (docs/adr/0042)."""
    assert settings.SILENCED_SYSTEM_CHECKS == ["security.W005", "security.W021"]


def test_the_deploy_checks_really_run(production, settings):
    """Without HSTS the command must fail, or the test above proves nothing."""
    settings.SECURE_HSTS_SECONDS = 0

    with pytest.raises(SystemCheckError, match=r"security\.W004"):
        deploy_check()
