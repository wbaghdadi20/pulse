"""check_settings_at_start: the settings checks only, errors stop, warnings do not."""

import logging
from collections.abc import Iterator

import pytest
from django.core.checks import Error, Warning, registry
from django.core.exceptions import ImproperlyConfigured

from core.startup import SETTINGS_TAG, check_settings_at_start


@pytest.fixture(autouse=True)
def public_references(settings) -> None:
    """Tests run with DEBUG false, where an installation without public references
    gets a warning of its own at start; the last tests here are about it."""
    settings.PULSE_CONNECTIVITY_TARGETS = ["a.example:443"]


@pytest.fixture
def register_check() -> Iterator[object]:
    added = []

    def register(message, *tags):
        def check(app_configs, **kwargs):
            return [message]

        registry.registry.register(check, *tags)
        added.append(check)

    yield register
    for check in added:
        registry.registry.registered_checks.discard(check)


def test_valid_settings_pass_and_say_so(caplog):
    with caplog.at_level(logging.INFO, logger="core.startup"):
        check_settings_at_start()

    assert [r.getMessage() for r in caplog.records] == ["settings checked at start"]


def test_every_error_is_in_the_message(settings):
    settings.PULSE_FAIL_THRESHOLD = 11
    settings.PULSE_OK_THRESHOLD = 8

    with pytest.raises(ImproperlyConfigured) as raised:
        check_settings_at_start()

    message = str(raised.value)
    assert "(pulse.E001) PULSE_FAIL_THRESHOLD=11 must be between 1 and 10." in message
    assert "(pulse.E014) PULSE_OK_THRESHOLD=8 is more checks" in message
    assert "HINT: Set PULSE_OK_THRESHOLD to 7 or less" in message


def test_a_warning_is_logged_and_the_start_goes_on(register_check, caplog):
    register_check(Warning("a test warning", id="pulse.W999"), SETTINGS_TAG)

    with caplog.at_level(logging.INFO, logger="core.startup"):
        check_settings_at_start()

    levels = [(r.levelname, r.getMessage()) for r in caplog.records]
    assert ("WARNING", "?: (pulse.W999) a test warning") in levels
    assert ("INFO", "settings checked at start") in levels


def test_a_silenced_error_does_not_stop_the_start(settings):
    settings.PULSE_ALERT_MAX_ATTEMPTS = 0
    settings.SILENCED_SYSTEM_CHECKS = ["pulse.E002"]

    check_settings_at_start()


def test_checks_outside_the_settings_tag_are_not_run(register_check):
    """Django's model, URL and database checks stay with manage.py check."""
    register_check(Error("an untagged error", id="test.E001"))
    register_check(Error("a database error", id="test.E002"), "database")

    check_settings_at_start()


def test_warnings_are_logged_even_when_an_error_stops_the_start(
    register_check, settings, caplog
):
    register_check(Warning("a test warning", id="pulse.W999"), SETTINGS_TAG)
    settings.PULSE_FAIL_THRESHOLD = 11

    with caplog.at_level(logging.INFO, logger="core.startup"):
        with pytest.raises(ImproperlyConfigured):
            check_settings_at_start()

    assert [(r.levelname, r.getMessage()) for r in caplog.records] == [
        ("WARNING", "?: (pulse.W999) a test warning")
    ]


def test_every_check_in_system_checks_runs_at_start():
    """An untagged check there would be enforced by manage.py only."""
    checks = [
        check
        for check in registry.registry.registered_checks
        if check.__module__ == "core.system_checks"
    ]

    assert checks
    assert all(SETTINGS_TAG in check.tags for check in checks)


def test_mail_without_tls_in_production_stops_the_start(settings):
    settings.DEBUG = False
    settings.PULSE_EMAIL_HOST = "smtp.relay.test"
    settings.PULSE_EMAIL_FROM = "alerts@pulse.test"
    settings.PULSE_EMAIL_SECURITY = "none"

    with pytest.raises(ImproperlyConfigured, match=r"pulse\.E021"):
        check_settings_at_start()


def test_production_without_public_references_logs_a_warning_and_starts(
    settings, caplog
):
    settings.DEBUG = False
    settings.PULSE_CONNECTIVITY_TARGETS = []

    with caplog.at_level(logging.INFO, logger="core.startup"):
        check_settings_at_start()

    warnings = [r.getMessage() for r in caplog.records if r.levelname == "WARNING"]
    assert warnings == [
        "PULSE_CONNECTIVITY_TARGETS is empty: a connection failure is judged as the "
        "service's, even when Pulse's own network fails (README, Pulse-side network "
        "failures)."
    ]


def test_with_public_references_nothing_is_logged_about_them(settings, caplog):
    settings.DEBUG = False
    settings.PULSE_CONNECTIVITY_TARGETS = ["a.example:443"]

    with caplog.at_level(logging.WARNING, logger="core.startup"):
        check_settings_at_start()

    assert caplog.records == []
