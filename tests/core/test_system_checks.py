"""Bounds on settings are enforced at startup, not buried in the code that uses them."""

import re
from pathlib import Path

import pytest
from cryptography.fernet import Fernet
from django.conf import settings as django_settings
from django.core.checks import Info, Warning, run_checks

from core.system_checks import MIN_DAILY_ROLLUP_DAYS
from monitors.retention import HOURS_KEPT


def pulse_errors():
    return [e for e in run_checks() if e.id and e.id.startswith("pulse.")]


def test_defaults_pass():
    assert pulse_errors() == []


@pytest.mark.parametrize("value", [0, 11])
def test_out_of_range_fail_threshold_is_reported(settings, value):
    settings.PULSE_FAIL_THRESHOLD = value
    assert [e.id for e in pulse_errors()] == ["pulse.E001"]


@pytest.mark.parametrize("value", [-1, 301])
def test_out_of_range_status_cache_seconds_is_reported(settings, value):
    settings.PULSE_STATUS_CACHE_SECONDS = value
    assert [e.id for e in pulse_errors()] == ["pulse.E003"]


@pytest.mark.parametrize("value", [0, 300])
def test_status_cache_seconds_bounds_are_inclusive(settings, value):
    settings.PULSE_STATUS_CACHE_SECONDS = value
    assert pulse_errors() == []


@pytest.mark.parametrize(
    ("name", "instead", "id"),
    [
        ("PULSE_WEBHOOK_TIMEOUT_S", "PULSE_DELIVERY_TIMEOUT_S", "pulse.W002"),
        ("PULSE_ALERT_MAX_ATTEMPTS", "PULSE_DELIVERY_RETRY_MINUTES", "pulse.W003"),
    ],
)
def test_a_retired_alert_setting_still_set_is_a_warning(settings, name, instead, id):
    settings.PULSE_RETIRED_SETTINGS = [name]

    [warning] = pulse_errors()

    assert isinstance(warning, Warning)
    assert warning.id == id
    assert warning.msg == f"{name} is no longer read; set {instead}."


def test_the_single_alert_url_still_set_is_an_info_naming_destinations(settings):
    """An upgrade that kept it, as the note says, and made no destination yet. Not a
    warning: the note asks to keep it, and deploy-check fails on warnings."""
    settings.PULSE_RETIRED_SETTINGS = ["PULSE_WEBHOOK_URL"]

    [info] = pulse_errors()

    assert isinstance(info, Info)
    assert info.id == "pulse.I001"
    assert info.msg == (
        "PULSE_WEBHOOK_URL is no longer read: alerts go to each organization's "
        "destinations."
    )
    assert info.hint is not None
    assert "destinations" in info.hint and "rollback" in info.hint


def test_every_bad_setting_gets_its_own_error(settings):
    settings.PULSE_FAIL_THRESHOLD = 0
    settings.PULSE_OK_THRESHOLD = 99
    settings.PULSE_STATUS_CACHE_SECONDS = -1
    assert sorted(e.id for e in pulse_errors()) == [
        "pulse.E001",
        "pulse.E001",
        "pulse.E003",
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
        ("PULSE_WRONG_MFA_CODE_LIMIT_PER_HOUR", "pulse.E038", 0, 61),
        ("PULSE_SIGNUP_LOCK_TIMEOUT_MS", "pulse.E012", 99, 30_001),
        ("PULSE_PASSWORD_RESET_LINK_MINUTES", "pulse.E032", 4, 121),
        ("PULSE_PASSWORD_RESET_PER_EMAIL_PER_HOUR", "pulse.E032", 0, 21),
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


@pytest.mark.parametrize("value", [-1, 0, 51])
def test_out_of_range_api_processes_are_reported(settings, value):
    settings.WEB_CONCURRENCY = value
    assert [e.id for e in pulse_errors()] == ["pulse.E046"]


@pytest.mark.parametrize("value", [-1, 0, 51])
def test_out_of_range_worker_processes_are_reported(settings, value):
    settings.PULSE_WORKER_CONCURRENCY = value
    assert [e.id for e in pulse_errors()] == ["pulse.E047"]


@pytest.mark.parametrize("value", [-1, 0, 51])
def test_an_organization_s_checks_out_of_range_are_reported(settings, value):
    settings.PULSE_CHECKS_PER_ORGANIZATION = value
    assert [e.id for e in pulse_errors()] == ["pulse.E048"]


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


# --- Outgoing mail ---


@pytest.fixture
def mail_on(settings):
    """Mail on, with the production template's values."""
    settings.DEBUG = False
    settings.PULSE_EMAIL_HOST = "smtp.relay.test"
    settings.PULSE_EMAIL_PORT = 587
    settings.PULSE_EMAIL_SECURITY = "starttls"
    settings.PULSE_EMAIL_USER = "pulse"
    settings.PULSE_EMAIL_PASSWORD = "relay-password"
    settings.PULSE_EMAIL_FROM = "Pulse <alerts@pulse.test>"
    settings.PULSE_EMAIL_MAX_PER_MINUTE = 60
    settings.PULSE_PUBLIC_URL = "https://pulse.example.com"
    return settings


def pulse_messages():
    return [m for m in run_checks() if m.id and m.id.startswith("pulse.")]


def test_mail_on_with_the_production_values_passes(mail_on):
    assert pulse_messages() == []


@pytest.mark.parametrize("value", [0, 65_536])
def test_a_mail_port_out_of_range_is_reported(mail_on, value):
    mail_on.PULSE_EMAIL_PORT = value
    assert [e.id for e in pulse_errors()] == ["pulse.E017"]


@pytest.mark.parametrize("value", [1, 65_535])
def test_mail_port_bounds_are_inclusive(mail_on, value):
    mail_on.PULSE_EMAIL_PORT = value
    assert pulse_errors() == []


@pytest.mark.parametrize("value", ["STARTTLS", "ssl", "", "starttls "])
def test_an_unknown_mail_security_is_reported(mail_on, value):
    mail_on.PULSE_EMAIL_SECURITY = value
    (error,) = pulse_errors()

    assert error.id == "pulse.E018"
    assert "starttls, tls or none" in error.msg


@pytest.mark.parametrize("value", ["starttls", "tls"])
def test_each_tls_mail_security_passes(mail_on, value):
    mail_on.PULSE_EMAIL_SECURITY = value
    assert pulse_errors() == []


@pytest.mark.parametrize(
    "value",
    [
        "",
        "not-an-address",
        "Pulse <alerts@pulse.test>\nBcc: y@z.test",
        "alerts@pulse.test\r",
        "alerts@pulse.test, other@pulse.test",
        "Pulse <alerts@>",
        "alerts@pulse.test\u2028",
    ],
)
def test_a_sender_that_is_not_one_address_is_reported(mail_on, value):
    mail_on.PULSE_EMAIL_FROM = value
    (error,) = pulse_errors()

    assert error.id == "pulse.E019"
    assert error.hint and "PULSE_EMAIL_FROM" in error.hint


@pytest.mark.parametrize("value", ["alerts@pulse.test", "Pulse <alerts@pulse.test>"])
def test_a_sender_with_or_without_a_name_passes(mail_on, value):
    mail_on.PULSE_EMAIL_FROM = value
    assert pulse_errors() == []


def test_with_mail_off_the_sender_may_be_empty(mail_on):
    mail_on.PULSE_EMAIL_HOST = ""
    mail_on.PULSE_EMAIL_FROM = ""
    assert pulse_errors() == []


def test_a_password_without_tls_is_reported(mail_on):
    mail_on.DEBUG = True
    mail_on.PULSE_EMAIL_SECURITY = "none"
    (error,) = pulse_errors()

    assert error.id == "pulse.E020"
    assert "in clear" in error.msg


def test_mail_without_tls_outside_development_is_reported(mail_on):
    mail_on.PULSE_EMAIL_SECURITY = "none"
    mail_on.PULSE_EMAIL_PASSWORD = ""

    assert [e.id for e in pulse_errors()] == ["pulse.E021"]


def test_mail_without_tls_in_development_passes(mail_on):
    mail_on.DEBUG = True
    mail_on.PULSE_EMAIL_HOST = "mailpit"
    mail_on.PULSE_EMAIL_PORT = 1025
    mail_on.PULSE_EMAIL_SECURITY = "none"
    mail_on.PULSE_EMAIL_USER = ""
    mail_on.PULSE_EMAIL_PASSWORD = ""

    assert pulse_messages() == []


@pytest.mark.parametrize("name", ["PULSE_EMAIL_USER", "PULSE_EMAIL_PASSWORD"])
def test_a_relay_login_smtp_cannot_send_is_reported(mail_on, name):
    setattr(mail_on, name, "relay-pässword")
    (error,) = pulse_errors()

    assert error.id == "pulse.E023"
    assert name in error.msg
    assert "pässword" not in error.msg + (error.hint or "")


@pytest.mark.parametrize("value", [0, 10_001])
def test_a_mail_limit_out_of_range_is_reported(mail_on, value):
    mail_on.PULSE_EMAIL_MAX_PER_MINUTE = value
    assert [e.id for e in pulse_errors()] == ["pulse.E022"]


@pytest.mark.parametrize("value", [1, 10_000])
def test_mail_limit_bounds_are_inclusive(mail_on, value):
    mail_on.PULSE_EMAIL_MAX_PER_MINUTE = value
    assert pulse_errors() == []


def test_production_mail_to_the_development_catcher_is_a_warning(mail_on):
    mail_on.PULSE_EMAIL_HOST = "mailpit"
    (warning,) = pulse_messages()

    assert warning.id == "pulse.W001"
    assert isinstance(warning, Warning)
    assert "development catcher" in warning.msg


def test_development_mail_to_the_catcher_is_no_warning(mail_on):
    mail_on.DEBUG = True
    mail_on.PULSE_EMAIL_HOST = "mailpit"
    assert pulse_messages() == []


def test_the_purge_off_outside_development_is_a_warning(mail_on):
    mail_on.PULSE_PURGE_ENABLED = False
    (warning,) = pulse_messages()

    assert warning.id == "pulse.W004"
    assert isinstance(warning, Warning)
    assert "PULSE_PURGE_ENABLED=false" in warning.msg


@pytest.mark.parametrize(("debug", "enabled"), [(True, False), (False, True)])
def test_the_purge_on_or_off_in_development_is_no_warning(mail_on, debug, enabled):
    mail_on.DEBUG = debug
    mail_on.PULSE_PURGE_ENABLED = enabled
    assert pulse_messages() == []


@pytest.mark.parametrize(
    "value",
    [
        "",
        "pulse.example.com",
        "ftp://pulse.example.com",
        "https://",
        "https://pulse.example.com/pulse",
        "https://pulse.example.com?a=1",
        "https://pulse.example.com#top",
        "https://user@pulse.example.com",
        "https://pulse.example.com:99999",
    ],
)
def test_mail_on_without_a_public_url_people_can_open_is_reported(mail_on, value):
    mail_on.PULSE_PUBLIC_URL = value
    (error,) = pulse_errors()

    assert error.id == "pulse.E031"
    assert error.hint and "PULSE_PUBLIC_URL" in error.hint


def test_a_plain_http_public_url_is_reported_outside_development(mail_on):
    mail_on.PULSE_PUBLIC_URL = "http://pulse.example.com"
    (error,) = pulse_errors()

    assert error.id == "pulse.E031"
    assert "https" in error.msg


@pytest.mark.parametrize(
    "value", ["http://localhost:8000", "http://127.0.0.1:8000/", "https://pulse.test"]
)
def test_in_development_a_plain_http_public_url_passes(mail_on, value):
    mail_on.DEBUG = True
    mail_on.PULSE_PUBLIC_URL = value
    assert pulse_errors() == []


@pytest.mark.parametrize(
    "value", ["https://pulse.example.com", "https://pulse.example.com:8443/"]
)
def test_a_public_url_with_or_without_a_port_or_a_final_slash_passes(mail_on, value):
    mail_on.PULSE_PUBLIC_URL = value
    assert pulse_errors() == []


def test_with_mail_off_the_public_url_may_be_anything(mail_on):
    mail_on.PULSE_EMAIL_HOST = ""
    mail_on.PULSE_PUBLIC_URL = "ftp://nowhere"

    assert pulse_errors() == []


# --- The secrets key ---

FERNET_KEY = Fernet.generate_key().decode()
OTHER_FERNET_KEY = Fernet.generate_key().decode()


@pytest.mark.parametrize(
    "value",
    ["", "not-a-key", "x" * 44, "ZGV2ZWxvcG1lbnQtb25seS1ub3QtYS1zZWNyZXQtMD"],
    ids=["blank", "not base64", "44 characters, not base64", "too short"],
)
def test_a_secrets_key_that_is_not_a_fernet_key_is_refused_without_printing_it(
    settings, value
):
    settings.PULSE_SECRETS_KEY = value

    (error,) = pulse_errors()

    assert error.id == "pulse.E026"
    if value:
        assert value not in f"{error.msg} {error.hint}"


@pytest.mark.parametrize("value", ["x", "not-a-key"])
def test_a_previous_secrets_key_that_is_not_a_fernet_key_is_refused(settings, value):
    settings.PULSE_SECRETS_KEY_PREVIOUS = value

    (error,) = pulse_errors()

    assert error.id == "pulse.E027"
    assert value not in f"{error.msg} {error.hint}"


PLACEHOLDERS = [
    "ZGV2ZWxvcG1lbnQtb25seS1ub3QtYS1zZWNyZXQtMDE=",
    "Y2ktb25seS1ub3QtYS1zZWNyZXQta2V5LTAxMjM0NTY=",
    "c3RhcnQtY2hlY2tzLXRlc3Qtbm90LWEtc2VjcmV0LTA=",
    "bG9hZHRlc3Qtb25seS1ub3QtYS1zZWNyZXQtMDEyMzQ=",
]


@pytest.mark.parametrize("name", ["PULSE_SECRETS_KEY", "PULSE_SECRETS_KEY_PREVIOUS"])
@pytest.mark.parametrize("placeholder", PLACEHOLDERS)
def test_a_published_placeholder_key_is_refused_outside_development(
    settings, name, placeholder
):
    settings.DEBUG = False
    setattr(settings, name, placeholder)

    (error,) = pulse_errors()

    assert error.id == "pulse.E033"
    assert name in error.msg
    assert placeholder not in f"{error.msg} {error.hint}"


@pytest.mark.parametrize("name", ["PULSE_SECRETS_KEY", "PULSE_SECRETS_KEY_PREVIOUS"])
def test_a_published_placeholder_key_passes_in_development(settings, name):
    settings.DEBUG = True
    setattr(settings, name, PLACEHOLDERS[0])

    assert pulse_errors() == []


NOT_CANONICAL = {
    "trailing whitespace": lambda key: key + " ",
    "a CRLF": lambda key: key + "\r\n",
    "an inner space": lambda key: key[:20] + " " + key[20:],
    "an inner dot": lambda key: key[:20] + "." + key[20:],
}
CODES = {"PULSE_SECRETS_KEY": "pulse.E026", "PULSE_SECRETS_KEY_PREVIOUS": "pulse.E027"}


@pytest.mark.parametrize("name", list(CODES))
@pytest.mark.parametrize(
    "change", list(NOT_CANONICAL.values()), ids=list(NOT_CANONICAL)
)
def test_a_key_fernet_would_open_but_not_as_written_is_refused(settings, name, change):
    """Fernet's decoder drops what is outside its alphabet: such a value opens the
    same secrets as the key, yet compares as another."""
    setattr(settings, name, change(FERNET_KEY))

    (error,) = pulse_errors()

    assert error.id == CODES[name]


@pytest.mark.parametrize("name", list(CODES))
@pytest.mark.parametrize(
    "change", list(NOT_CANONICAL.values()), ids=list(NOT_CANONICAL)
)
def test_a_placeholder_written_another_way_is_still_a_placeholder(
    settings, name, change
):
    settings.DEBUG = False
    setattr(settings, name, change(PLACEHOLDERS[0]))

    assert {e.id for e in pulse_errors()} == {CODES[name], "pulse.E033"}


def test_the_hints_give_a_command_that_needs_only_python3(settings):
    settings.PULSE_SECRETS_KEY = "not-a-key"

    (error,) = pulse_errors()

    assert 'python3 -c "import base64, secrets;' in error.hint
    assert "cryptography" not in error.hint


def test_two_fernet_keys_pass(settings):
    settings.PULSE_SECRETS_KEY = FERNET_KEY
    settings.PULSE_SECRETS_KEY_PREVIOUS = OTHER_FERNET_KEY

    assert pulse_errors() == []


@pytest.mark.parametrize("value", [0, 91])
def test_out_of_range_grace_days_is_reported(settings, value):
    settings.PULSE_GRACE_DAYS = value
    assert [e.id for e in pulse_errors()] == ["pulse.E034"]


@pytest.mark.parametrize("value", [1, 90])
def test_grace_days_bounds_are_inclusive(settings, value):
    settings.PULSE_GRACE_DAYS = value
    assert pulse_errors() == []


@pytest.mark.parametrize("value", [29, 3651])
def test_out_of_range_slug_reuse_days_is_reported(settings, value):
    settings.PULSE_SLUG_REUSE_DAYS = value
    assert [e.id for e in pulse_errors()] == ["pulse.E043"]


@pytest.mark.parametrize("value", [30, 3650])
def test_slug_reuse_days_bounds_are_inclusive(settings, value):
    settings.PULSE_SLUG_REUSE_DAYS = value
    assert pulse_errors() == []


@pytest.mark.parametrize("value", [91, 3661])
def test_out_of_range_daily_rollup_days_is_reported(settings, value):
    settings.PULSE_DAILY_ROLLUP_DAYS = value
    assert [e.id for e in pulse_errors()] == ["pulse.E037"]


@pytest.mark.parametrize("value", [92, 3660])
def test_daily_rollup_days_bounds_are_inclusive(settings, value):
    settings.PULSE_DAILY_ROLLUP_DAYS = value
    assert pulse_errors() == []


def test_daily_figures_are_kept_400_days_unless_set():
    assert django_settings.PULSE_DAILY_ROLLUP_DAYS == 400


def test_daily_figures_outlive_the_hourly_rows_they_are_summed_from():
    assert MIN_DAILY_ROLLUP_DAYS > HOURS_KEPT.days


@pytest.mark.parametrize("value", [49, 101])
def test_out_of_range_low_coverage_percent_is_reported(settings, value):
    settings.PULSE_LOW_COVERAGE_PERCENT = value
    assert [e.id for e in pulse_errors()] == ["pulse.E040"]


@pytest.mark.parametrize("value", [50, 100])
def test_low_coverage_percent_bounds_are_inclusive(settings, value):
    settings.PULSE_LOW_COVERAGE_PERCENT = value
    assert pulse_errors() == []


# The registration mode (docs/adr/0049).


def test_a_signup_mode_other_than_closed_or_open_is_refused(settings):
    settings.PULSE_SIGNUP = "maybe"

    (error,) = pulse_errors()

    assert error.id == "pulse.E024"
    assert "PULSE_SIGNUP='maybe'" in error.msg


@pytest.mark.parametrize(
    ("mode", "debug"), [("open", True), ("open", False), ("closed", False)]
)
def test_either_mode_is_the_operators_choice(settings, mode, debug):
    settings.DEBUG = debug
    settings.PULSE_SIGNUP = mode

    assert pulse_errors() == []


# --- Destinations ---


@pytest.mark.parametrize(
    "value",
    [
        "https://hooks.slack.com/services",
        "ftp://hooks.slack.com/services/",
        "hooks.slack.com/services/",
        "",
        "https://xn--99999999999.example/",
    ],
    ids=["no final slash", "not http", "no scheme", "blank", "malformed IDN"],
)
def test_a_slack_base_that_is_not_an_http_url_ending_with_a_slash_is_refused(
    settings, value
):
    settings.PULSE_SLACK_WEBHOOK_BASE = value

    (error,) = pulse_errors()

    assert error.id == "pulse.E035"


# --- deliveries (docs/adr/0054) ---------------------------------------------------


@pytest.mark.parametrize(
    ("name", "value", "error"),
    [
        ("PULSE_DELIVERY_TIMEOUT_S", 0, "pulse.E028"),
        ("PULSE_DELIVERY_TIMEOUT_S", 31, "pulse.E028"),
        ("PULSE_DELIVERY_RETRY_MINUTES", 4, "pulse.E029"),
        ("PULSE_DELIVERY_RETRY_MINUTES", 361, "pulse.E029"),
        ("PULSE_DELIVERY_MAX_AGE_HOURS", 0, "pulse.E030"),
        ("PULSE_DELIVERY_MAX_AGE_HOURS", 169, "pulse.E030"),
    ],
)
def test_out_of_range_delivery_settings_are_reported(settings, name, value, error):
    setattr(settings, name, value)
    assert [e.id for e in pulse_errors()] == [error]


@pytest.mark.parametrize(
    ("name", "value"),
    [
        ("PULSE_DELIVERY_TIMEOUT_S", 1),
        ("PULSE_DELIVERY_TIMEOUT_S", 30),
        ("PULSE_DELIVERY_RETRY_MINUTES", 5),
        ("PULSE_DELIVERY_MAX_AGE_HOURS", 168),
    ],
)
def test_delivery_setting_bounds_are_inclusive(settings, name, value):
    setattr(settings, name, value)
    assert pulse_errors() == []


def test_a_retry_window_longer_than_the_age_limit_is_reported(settings):
    settings.PULSE_DELIVERY_RETRY_MINUTES = 120
    settings.PULSE_DELIVERY_MAX_AGE_HOURS = 1

    (error,) = pulse_errors()

    assert error.id == "pulse.E036"
    assert "PULSE_DELIVERY_RETRY_MINUTES" in error.msg


def test_a_retry_window_as_long_as_the_age_limit_passes(settings):
    settings.PULSE_DELIVERY_RETRY_MINUTES = 60
    settings.PULSE_DELIVERY_MAX_AGE_HOURS = 1
    assert pulse_errors() == []


# --- the metrics token (docs/adr/0058) -----------------------------------------


def test_a_short_metrics_token_is_reported_without_printing_it(settings):
    settings.PULSE_METRICS_TOKEN = "m" * 31

    (error,) = pulse_errors()

    assert error.id == "pulse.E041"
    assert settings.PULSE_METRICS_TOKEN not in f"{error.msg} {error.hint}"


@pytest.mark.parametrize("token", ["", "m" * 32])
def test_a_metrics_token_blank_or_of_32_characters_is_accepted(settings, token):
    settings.PULSE_METRICS_TOKEN = token
    assert pulse_errors() == []
