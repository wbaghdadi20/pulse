"""Bounds on settings are enforced at startup, not buried in the code that uses them."""

import re
from pathlib import Path

import pytest
from django.core.checks import run_checks


def pulse_errors():
    return [e for e in run_checks() if e.id and e.id.startswith("pulse.")]


def test_defaults_pass():
    assert pulse_errors() == []


@pytest.mark.parametrize("value", [0, 11])
def test_out_of_range_fail_threshold_is_reported(settings, value):
    settings.PULSE_FAIL_THRESHOLD = value
    assert [e.id for e in pulse_errors()] == ["pulse.E001"]


@pytest.mark.parametrize("value", [-1, 0, 11])
def test_out_of_range_alert_attempts_is_reported(settings, value):
    settings.PULSE_ALERT_MAX_ATTEMPTS = value
    assert [e.id for e in pulse_errors()] == ["pulse.E002"]


@pytest.mark.parametrize("value", [1, 10])
def test_alert_attempts_bounds_are_inclusive(settings, value):
    settings.PULSE_ALERT_MAX_ATTEMPTS = value
    assert pulse_errors() == []


@pytest.mark.parametrize("value", [-1, 301])
def test_out_of_range_status_cache_seconds_is_reported(settings, value):
    settings.PULSE_STATUS_CACHE_SECONDS = value
    assert [e.id for e in pulse_errors()] == ["pulse.E003"]


@pytest.mark.parametrize("value", [0, 300])
def test_status_cache_seconds_bounds_are_inclusive(settings, value):
    settings.PULSE_STATUS_CACHE_SECONDS = value
    assert pulse_errors() == []


@pytest.mark.parametrize("value", [0, 31])
def test_out_of_range_webhook_timeout_is_reported(settings, value):
    settings.PULSE_WEBHOOK_TIMEOUT_S = value
    assert [e.id for e in pulse_errors()] == ["pulse.E004"]


def test_every_bad_setting_gets_its_own_error(settings):
    settings.PULSE_FAIL_THRESHOLD = 0
    settings.PULSE_OK_THRESHOLD = 99
    settings.PULSE_ALERT_MAX_ATTEMPTS = 0
    assert sorted(e.id for e in pulse_errors()) == [
        "pulse.E001",
        "pulse.E001",
        "pulse.E002",
    ]


@pytest.mark.parametrize("value", [59, 86_401])
def test_out_of_range_token_lifetime_is_reported(settings, value):
    settings.PULSE_JWT_TTL_SECONDS = value
    assert [e.id for e in pulse_errors()] == ["pulse.E005"]


@pytest.mark.parametrize("value", [60, 86_400])
def test_token_lifetime_bounds_are_inclusive(settings, value):
    settings.PULSE_JWT_TTL_SECONDS = value
    assert pulse_errors() == []


def test_a_short_token_secret_is_reported_without_printing_it(settings):
    settings.PULSE_JWT_SECRET = "s3cret-but-far-too-short"

    (error,) = pulse_errors()

    assert error.id == "pulse.E006"
    assert settings.PULSE_JWT_SECRET not in f"{error.msg} {error.hint}"


def test_a_token_secret_of_32_characters_is_long_enough(settings):
    settings.PULSE_JWT_SECRET = "x" * 32
    assert pulse_errors() == []


@pytest.mark.parametrize(
    "name, error_id, too_low, too_high",
    [
        ("PULSE_RATE_LIMIT_PER_MINUTE", "pulse.E007", 0, 6001),
        ("PULSE_AUTH_RATE_LIMIT_PER_MINUTE", "pulse.E008", 0, 61),
        ("PULSE_WRONG_PASSWORD_LIMIT_PER_MINUTE", "pulse.E013", 0, 61),
        ("PULSE_WRONG_KEY_LIMIT_PER_MINUTE", "pulse.E016", 0, 61),
        ("PULSE_SIGNUP_LOCK_TIMEOUT_MS", "pulse.E012", 99, 30_001),
    ],
)
def test_out_of_range_rate_limits_and_timeouts_are_reported(
    settings, name, error_id, too_low, too_high
):
    for value in (too_low, too_high):
        setattr(settings, name, value)
        assert [e.id for e in pulse_errors()] == [error_id]


@pytest.mark.parametrize("value", [-1, 6])
def test_out_of_range_proxy_count_is_reported(settings, value):
    settings.PULSE_NUM_PROXIES = value
    assert [e.id for e in pulse_errors()] == ["pulse.E009"]


@pytest.mark.parametrize("value", [-1, 63_072_001])
def test_out_of_range_hsts_seconds_is_reported(settings, value):
    settings.PULSE_HSTS_SECONDS = value
    (error,) = pulse_errors()

    assert error.id == "pulse.E015"
    assert error.msg == f"PULSE_HSTS_SECONDS={value} must be between 0 and 63072000."
    assert error.hint == (
        "Set it in .env. Seconds browsers keep to HTTPS for this host; 0 sends no HSTS."
    )


@pytest.mark.parametrize("value", [0, 63_072_000])
def test_hsts_seconds_bounds_are_inclusive(settings, value):
    settings.PULSE_HSTS_SECONDS = value
    assert pulse_errors() == []


@pytest.mark.parametrize("value", [0, 11])
def test_out_of_range_dependency_timeout_is_reported(settings, value):
    settings.PULSE_DEPENDENCY_TIMEOUT_S = value
    assert [e.id for e in pulse_errors()] == ["pulse.E010"]


@pytest.mark.parametrize("value", [0, 366])
def test_out_of_range_raw_check_days_is_reported(settings, value):
    settings.PULSE_RAW_CHECK_DAYS = value
    assert [e.id for e in pulse_errors()] == ["pulse.E011"]


@pytest.mark.parametrize("value", [1, 365])
def test_raw_check_days_bounds_are_inclusive(settings, value):
    settings.PULSE_RAW_CHECK_DAYS = value
    # Thresholds of one: at one day kept, the default 3 and 2 do not fit (E014).
    settings.PULSE_FAIL_THRESHOLD = settings.PULSE_OK_THRESHOLD = 1
    assert pulse_errors() == []


# --- thresholds that fit the raw checks kept ---------------------------------------
# A threshold counts raw checks, and at the longest interval_s (a day) only
# PULSE_RAW_CHECK_DAYS of them are kept (docs/adr/0004, amended 2026-11-25).

THRESHOLDS = ["PULSE_FAIL_THRESHOLD", "PULSE_OK_THRESHOLD"]


@pytest.mark.parametrize("name", THRESHOLDS)
def test_a_threshold_above_the_days_kept_is_refused_naming_it(settings, name):
    settings.PULSE_RAW_CHECK_DAYS = 7
    setattr(settings, name, 8)

    (error,) = pulse_errors()

    assert error.id == "pulse.E014"
    assert error.msg.startswith(f"{name}=8 ")
    assert "86400" in error.msg
    assert "PULSE_RAW_CHECK_DAYS=7" in error.msg
    assert (
        error.hint == f"Set {name} to 7 or less, or PULSE_RAW_CHECK_DAYS to 8 or more."
    )


def test_the_message_says_what_each_threshold_would_never_do(settings):
    settings.PULSE_RAW_CHECK_DAYS = 7
    settings.PULSE_FAIL_THRESHOLD = 9
    settings.PULSE_OK_THRESHOLD = 10

    fail, ok = pulse_errors()

    assert (fail.id, ok.id) == ("pulse.E014", "pulse.E014")
    assert fail.msg.startswith("PULSE_FAIL_THRESHOLD=9 ")
    assert "never open an incident" in fail.msg
    assert ok.msg.startswith("PULSE_OK_THRESHOLD=10 ")
    assert "never resolve" in ok.msg


@pytest.mark.parametrize("name", THRESHOLDS)
def test_a_threshold_equal_to_the_days_kept_is_accepted(settings, name):
    settings.PULSE_RAW_CHECK_DAYS = 7
    setattr(settings, name, 7)
    assert pulse_errors() == []


@pytest.mark.parametrize("days, highest", [(1, 1), (8, 8), (10, 10), (365, 10)])
def test_keeping_more_days_lifts_the_bound(settings, days, highest):
    settings.PULSE_RAW_CHECK_DAYS = days
    for name in THRESHOLDS:
        setattr(settings, name, highest)
    assert pulse_errors() == []


def test_with_one_day_kept_only_a_threshold_of_one_fits(settings):
    settings.PULSE_RAW_CHECK_DAYS = 1
    settings.PULSE_OK_THRESHOLD = 1
    settings.PULSE_FAIL_THRESHOLD = 2

    (error,) = pulse_errors()

    assert error.id == "pulse.E014"
    assert error.hint == (
        "Set PULSE_FAIL_THRESHOLD to 1 or less, or PULSE_RAW_CHECK_DAYS to 2 or more."
    )


def test_a_bad_value_gets_its_range_error_only(settings):
    """11 is above the cap and 0 keeps nothing: one error each says so already."""
    settings.PULSE_FAIL_THRESHOLD = 11
    assert [e.id for e in pulse_errors()] == ["pulse.E001"]

    settings.PULSE_FAIL_THRESHOLD = 3
    settings.PULSE_RAW_CHECK_DAYS = 0
    assert [e.id for e in pulse_errors()] == ["pulse.E011"]


def test_every_check_has_an_id_of_its_own():
    """Two changes can each take the next free id and merge without a conflict."""
    source = (Path(__file__).parents[2] / "core" / "system_checks.py").read_text()
    ids = re.findall(r'id="(pulse\.E\d+)"', source)

    assert ids
    assert len(ids) == len(set(ids)), sorted(i for i in ids if ids.count(i) > 1)
