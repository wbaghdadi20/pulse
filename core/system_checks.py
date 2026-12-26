"""Startup validation of Pulse settings, through Django's system check framework.

Checks run on `manage.py check`, `migrate` and `runserver`, and when the API, the
worker or beat starts (core/startup.py), so a bad value fails fast with an error
id instead of surfacing later as a monitor that never opens an incident, or an
alert that is retried for hours.
"""

import base64
import binascii
from collections.abc import Sequence
from typing import Any, NamedTuple
from urllib.parse import urlsplit

import httpx
from django.apps import AppConfig
from django.conf import settings
from django.core.checks import CheckMessage, Error, Info, Warning, register

from core import ssrf
from core.mail import sender_address
from core.startup import SETTINGS_TAG
from monitors.models import MAX_INTERVAL_S

# Route 53 and ALB cap their equivalents at 10; above that, detection time is
# better expressed by lengthening interval_s than by piling up checks.
MAX_THRESHOLD = 10
# An attempt's steps each wait this long at most; a receiver slower than that is
# down, and the task's hard limit (2T + 5 s) stays under a minute and a quarter.
MAX_DELIVERY_TIMEOUT_S = 30
# Five minutes covers a receiver's restart; six hours is past any page's use.
MIN_DELIVERY_RETRY_MINUTES = 5
MAX_DELIVERY_RETRY_MINUTES = 360
# A week: what a receiver is asked to keep webhook-ids for, at the least.
MAX_DELIVERY_MAX_AGE_HOURS = 168
# A status page that can be five minutes behind an outage has stopped being one.
MAX_STATUS_CACHE_SECONDS = 300
# A quarter: a deletion nobody noticed by then is meant.
MAX_GRACE_DAYS = 90
# A month for links to a purged organization to stop being followed; ten years is
# past any of them.
MIN_SLUG_REUSE_DAYS = 30
MAX_SLUG_REUSE_DAYS = 3650
# A token cannot be taken back, so its lifetime is how long a stolen one works.
MIN_JWT_TTL_SECONDS = 60
MAX_JWT_TTL_SECONDS = 86_400
# HS256 needs a key at least as long as its 256-bit output (RFC 7518, section 3.2).
MIN_JWT_SECRET_LENGTH = 32
MIN_METRICS_TOKEN_LENGTH = 32
# Each API process holds a Postgres connection while it answers: half of Postgres'
# default of 100, the rest for the workers and a second api container.
MAX_WEB_CONCURRENCY = 50
# As for the API: each worker process holds a Postgres connection during its task.
MAX_WORKER_CONCURRENCY = 50
# 100 requests a second from one client is no longer a limit.
MAX_RATE_LIMIT_PER_MINUTE = 6000
# One password guess a second: above that the limit has stopped slowing guessing down.
MAX_AUTH_RATE_LIMIT_PER_MINUTE = 60
MAX_WRONG_MFA_CODES_PER_HOUR = 60
# Each trusted proxy is one more X-Forwarded-For entry believed; none is the safe default.
MAX_NUM_PROXIES = 5
# /ready asks two dependencies in turn, and a monitor waits 30 s at most for the answer.
MAX_DEPENDENCY_TIMEOUT_S = 10
# Hourly sums are a twelfth of the rows or less; a year of raw checks is no retention.
MAX_RAW_CHECK_DAYS = 365
# Below this, a day could be deleted before the hourly rows it was summed from
# (retention.HOURS_KEPT, 91 days); a test holds the two together.
MIN_DAILY_ROLLUP_DAYS = 92
MAX_DAILY_ROLLUP_DAYS = 3660
# Below half, a monitor that missed every other hour would not be flagged.
MIN_LOW_COVERAGE_PERCENT = 50
# A signup waiting longer than gunicorn's 30 s worker timeout is killed anyway.
MIN_SIGNUP_LOCK_TIMEOUT_MS = 100
MAX_SIGNUP_LOCK_TIMEOUT_MS = 30_000
# Two years: the most the browsers' HSTS preload list asks for.
MAX_HSTS_SECONDS = 63_072_000
# PULSE_RAW_CHECK_DAYS in seconds, to compare with threshold x MAX_INTERVAL_S.
DAY_S = 86_400
MAX_PORT = 65_535
EMAIL_SECURITY = ("starttls", "tls", "none")
# Above that the installation lock every message takes becomes the bottleneck.
MAX_EMAILS_PER_MINUTE = 10_000
# Time to get the mail and open it; at most two hours, how long a mailed link can be
# used.
MIN_RESET_LINK_MINUTES = 5
MAX_RESET_LINK_MINUTES = 120
MAX_RESETS_PER_EMAIL_PER_HOUR = 20
# The development and demo mail catcher's service name in compose.yaml.
DEVELOPMENT_CATCHER = "mailpit"
SIGNUP_MODES = ("closed", "open")


@register(SETTINGS_TAG)
def check_destination_settings(
    app_configs: Sequence[AppConfig] | None, **kwargs: Any
) -> list[Error]:
    errors: list[Error] = []
    base = settings.PULSE_SLACK_WEBHOOK_BASE
    try:
        url = ssrf.parsed(base)
    except httpx.InvalidURL:
        url = None
    if (
        url is None
        or url.scheme not in ("http", "https")
        or not url.host
        or not base.endswith("/")
    ):
        errors.append(
            Error(
                "PULSE_SLACK_WEBHOOK_BASE must be an http or https URL ending with /.",
                hint="Set it in .env; by default https://hooks.slack.com/services/.",
                id="pulse.E035",
            )
        )
    return errors


@register(SETTINGS_TAG)
def check_bounded_settings(
    app_configs: Sequence[AppConfig] | None, **kwargs: Any
) -> list[Error]:
    errors: list[Error] = []
    for name in ("PULSE_FAIL_THRESHOLD", "PULSE_OK_THRESHOLD"):
        errors += _in_range(
            name,
            1,
            MAX_THRESHOLD,
            id="pulse.E001",
            hint="Set it in .env; to detect slower, raise the monitor's interval_s instead.",
        )
    errors += _delivery_errors()
    errors += _in_range(
        "PULSE_STATUS_CACHE_SECONDS",
        0,
        MAX_STATUS_CACHE_SECONDS,
        id="pulse.E003",
        hint="Set it in .env. 0 turns the status page cache off.",
    )
    errors += _in_range(
        "PULSE_GRACE_DAYS",
        1,
        MAX_GRACE_DAYS,
        id="pulse.E034",
        hint="Set it in .env. Changing it keeps the date stored on what was "
        "already deleted.",
    )
    errors += _in_range(
        "PULSE_SLUG_REUSE_DAYS",
        MIN_SLUG_REUSE_DAYS,
        MAX_SLUG_REUSE_DAYS,
        id="pulse.E043",
        hint="Set it in .env. Changing it keeps the hold already given to a purged "
        "organization's slug.",
    )
    errors += _in_range(
        "PULSE_JWT_TTL_SECONDS",
        MIN_JWT_TTL_SECONDS,
        MAX_JWT_TTL_SECONDS,
        id="pulse.E005",
        hint="Set it in .env. An access token works until it expires or its "
        "session ends.",
    )
    if len(settings.PULSE_JWT_SECRET) < MIN_JWT_SECRET_LENGTH:
        errors.append(
            Error(
                f"PULSE_JWT_SECRET must be at least {MIN_JWT_SECRET_LENGTH} characters.",
                hint='Generate one: python -c "import secrets; print(secrets.token_urlsafe(48))"',
                id="pulse.E006",
            )
        )
    token = settings.PULSE_METRICS_TOKEN
    if token and len(token) < MIN_METRICS_TOKEN_LENGTH:
        errors.append(
            Error(
                f"PULSE_METRICS_TOKEN must be blank or at least "
                f"{MIN_METRICS_TOKEN_LENGTH} characters.",
                hint='Generate one: python -c "import secrets; print(secrets.token_urlsafe(48))"',
                id="pulse.E041",
            )
        )
    errors += _in_range(
        "PULSE_RATE_LIMIT_PER_MINUTE",
        1,
        MAX_RATE_LIMIT_PER_MINUTE,
        id="pulse.E007",
        hint="Set it in .env. Requests per minute from one client address.",
    )
    errors += _in_range(
        "PULSE_AUTH_RATE_LIMIT_PER_MINUTE",
        1,
        MAX_AUTH_RATE_LIMIT_PER_MINUTE,
        id="pulse.E008",
        hint="Set it in .env. It is what slows down password guessing on /login.",
    )
    errors += _in_range(
        "PULSE_WRONG_PASSWORD_LIMIT_PER_MINUTE",
        1,
        MAX_AUTH_RATE_LIMIT_PER_MINUTE,
        id="pulse.E013",
        hint="Set it in .env. Wrong passwords a minute for one email on /login, "
        "and for one session on /reauth; over it, they wait for the next minute.",
    )
    errors += _in_range(
        "PULSE_WRONG_MFA_CODE_LIMIT_PER_HOUR",
        1,
        MAX_WRONG_MFA_CODES_PER_HOUR,
        id="pulse.E038",
        hint="Set it in .env. Wrong second-factor codes an hour for one account; "
        "over it, even the right code waits for the next hour.",
    )
    errors += _in_range(
        "PULSE_WRONG_KEY_LIMIT_PER_MINUTE",
        1,
        MAX_AUTH_RATE_LIMIT_PER_MINUTE,
        id="pulse.E016",
        hint="Set it in .env. Well-formed API keys that are no usable key, a minute "
        "from one address; over it, its keys wait for the next minute.",
    )
    errors += _in_range(
        "WEB_CONCURRENCY",
        1,
        MAX_WEB_CONCURRENCY,
        id="pulse.E046",
        hint="Set it in .env. The API's processes; each needs about 200 MiB of "
        "PULSE_API_MEMORY.",
    )
    errors += _in_range(
        "PULSE_WORKER_CONCURRENCY",
        1,
        MAX_WORKER_CONCURRENCY,
        id="pulse.E047",
        hint="Set it in .env. The worker's processes; each needs about 75 MiB of "
        "PULSE_WORKER_MEMORY.",
    )
    errors += _in_range(
        "PULSE_CHECKS_PER_ORGANIZATION",
        1,
        MAX_WORKER_CONCURRENCY,
        id="pulse.E048",
        hint="Set it in .env. The checks one organization runs at once while others "
        "are active; more than half of PULSE_WORKER_CONCURRENCY counts as half.",
    )
    errors += _in_range(
        "PULSE_NUM_PROXIES",
        0,
        MAX_NUM_PROXIES,
        id="pulse.E009",
        hint="Set it in .env. Count only proxies you run: each is trusted to report the client's address.",
    )
    errors += _in_range(
        "PULSE_DEPENDENCY_TIMEOUT_S",
        1,
        MAX_DEPENDENCY_TIMEOUT_S,
        id="pulse.E010",
        hint="Set it in .env. Seconds to wait for Postgres or Redis before calling it unreachable.",
    )
    errors += _in_range(
        "PULSE_RAW_CHECK_DAYS",
        1,
        MAX_RAW_CHECK_DAYS,
        id="pulse.E011",
        hint="Set it in .env. Days a check is kept before only its hour's sums remain.",
    )
    errors += _in_range(
        "PULSE_DAILY_ROLLUP_DAYS",
        MIN_DAILY_ROLLUP_DAYS,
        MAX_DAILY_ROLLUP_DAYS,
        id="pulse.E037",
        hint="Set it in .env. Days each monitor's daily figures are kept; the "
        "reliability report reads no period older.",
    )
    errors += _in_range(
        "PULSE_LOW_COVERAGE_PERCENT",
        MIN_LOW_COVERAGE_PERCENT,
        100,
        id="pulse.E040",
        hint="Set it in .env. The reliability report flags coverage below this "
        "percent.",
    )
    errors += _in_range(
        "PULSE_SIGNUP_LOCK_TIMEOUT_MS",
        MIN_SIGNUP_LOCK_TIMEOUT_MS,
        MAX_SIGNUP_LOCK_TIMEOUT_MS,
        id="pulse.E012",
        hint="Set it in .env. A signup waiting longer for a lock answers 503.",
    )
    errors += _in_range(
        "PULSE_HSTS_SECONDS",
        0,
        MAX_HSTS_SECONDS,
        id="pulse.E015",
        hint="Set it in .env. Seconds browsers keep to HTTPS for this host; 0 sends no HSTS.",
    )
    for name, low, high, meaning in (
        (
            "PULSE_PASSWORD_RESET_LINK_MINUTES",
            MIN_RESET_LINK_MINUTES,
            MAX_RESET_LINK_MINUTES,
            "Minutes a mailed password reset link works.",
        ),
        (
            "PULSE_PASSWORD_RESET_PER_EMAIL_PER_HOUR",
            1,
            MAX_RESETS_PER_EMAIL_PER_HOUR,
            "Reset mails an hour one email can ask for; each one replaces the last link.",
        ),
    ):
        errors += _in_range(
            name, low, high, id="pulse.E032", hint=f"Set it in .env. {meaning}"
        )
    errors += _fits_raw_checks("PULSE_FAIL_THRESHOLD", never="open an incident")
    errors += _fits_raw_checks("PULSE_OK_THRESHOLD", never="resolve its incident")
    return errors


@register(SETTINGS_TAG)
def check_outgoing_mail(
    app_configs: Sequence[AppConfig] | None, **kwargs: Any
) -> list[CheckMessage]:
    messages: list[CheckMessage] = []
    messages += _in_range(
        "PULSE_EMAIL_PORT",
        1,
        MAX_PORT,
        id="pulse.E017",
        hint="Set it in .env: usually 587 with starttls, 465 with tls.",
    )
    security = settings.PULSE_EMAIL_SECURITY
    if security not in EMAIL_SECURITY:
        messages.append(
            Error(
                f"PULSE_EMAIL_SECURITY={security!r} must be starttls, tls or none.",
                hint="Set it in .env: starttls or tls, as the relay says; none only "
                "for the development catcher.",
                id="pulse.E018",
            )
        )
    if settings.PULSE_EMAIL_HOST and sender_address(settings.PULSE_EMAIL_FROM) is None:
        messages.append(
            Error(
                "PULSE_EMAIL_FROM must be one address, such as alerts@example.com or "
                "Pulse <alerts@example.com>, when PULSE_EMAIL_HOST is set.",
                hint="Set PULSE_EMAIL_FROM in .env to an address of a domain the "
                "relay may send for, or leave PULSE_EMAIL_HOST blank to turn mail off.",
                id="pulse.E019",
            )
        )
    if security == "none" and settings.PULSE_EMAIL_PASSWORD:
        messages.append(
            Error(
                "PULSE_EMAIL_SECURITY=none with PULSE_EMAIL_PASSWORD set: the password "
                "would cross the network in clear.",
                hint="Set PULSE_EMAIL_SECURITY to starttls or tls.",
                id="pulse.E020",
            )
        )
    if security == "none" and not settings.DEBUG:
        messages.append(
            Error(
                "PULSE_EMAIL_SECURITY=none outside development: mail would cross the "
                "network in clear.",
                hint="Set PULSE_EMAIL_SECURITY to starttls or tls.",
                id="pulse.E021",
            )
        )
    for name in ("PULSE_EMAIL_USER", "PULSE_EMAIL_PASSWORD"):
        if not getattr(settings, name).isascii():
            messages.append(
                Error(
                    f"{name} holds a character that is not ASCII: smtplib sends the "
                    "relay login in ASCII only, so Pulse could never log in.",
                    hint=f"Set {name} in .env to the relay's login in ASCII "
                    "characters; most relays let you choose or generate one.",
                    id="pulse.E023",
                )
            )
    messages += _in_range(
        "PULSE_EMAIL_MAX_PER_MINUTE",
        1,
        MAX_EMAILS_PER_MINUTE,
        id="pulse.E022",
        hint="Set it in .env. Messages a minute from the whole installation; above "
        "it, a message waits for the next free slot.",
    )
    if settings.PULSE_EMAIL_HOST:
        messages += _public_url_problems(settings.PULSE_PUBLIC_URL)
    if not settings.DEBUG and settings.PULSE_EMAIL_HOST == DEVELOPMENT_CATCHER:
        messages.append(
            Warning(
                f"PULSE_EMAIL_HOST={DEVELOPMENT_CATCHER} outside development: "
                "production mail would go to the development catcher.",
                hint="Set PULSE_EMAIL_HOST in .env to the relay's host name.",
                id="pulse.W001",
            )
        )
    return messages


def _public_url_problems(value: str) -> list[CheckMessage]:
    problem = _public_url_problem(value)
    if problem is None:
        return []
    return [
        Error(
            f"PULSE_PUBLIC_URL={value!r} {problem}",
            hint="Set PULSE_PUBLIC_URL in .env to the address people open Pulse at, "
            "such as https://pulse.example.com: the links Pulse mails start with it.",
            id="pulse.E031",
        )
    ]


def _public_url_problem(value: str) -> str | None:
    try:
        url = urlsplit(value)
        port_ok = url.port is None or 1 <= url.port <= MAX_PORT
    except ValueError:
        port_ok = False
    if not (
        port_ok
        and url.scheme in ("http", "https")
        and url.hostname
        and "@" not in url.netloc
        and url.path in ("", "/")
        and not (url.query or url.fragment or value.endswith(("?", "#")))
    ):
        return (
            "must be an http(s) address with a host and nothing after it, when "
            "PULSE_EMAIL_HOST is set."
        )
    if url.scheme != "https" and not settings.DEBUG:
        return (
            "must start with https:// outside development: the links Pulse mails "
            "carry a token."
        )
    return None


# Every PULSE_SECRETS_KEY value Pulse's repository has published: development's,
# CI's, the start checks' and the load test's.
PLACEHOLDER_SECRETS_KEYS = frozenset(
    {
        "ZGV2ZWxvcG1lbnQtb25seS1ub3QtYS1zZWNyZXQtMDE=",
        "Y2ktb25seS1ub3QtYS1zZWNyZXQta2V5LTAxMjM0NTY=",
        "c3RhcnQtY2hlY2tzLXRlc3Qtbm90LWEtc2VjcmV0LTA=",
        "bG9hZHRlc3Qtb25seS1ub3QtYS1zZWNyZXQtMDEyMzQ=",
    }
)
_PLACEHOLDER_BYTES = frozenset(
    base64.urlsafe_b64decode(key) for key in PLACEHOLDER_SECRETS_KEYS
)


@register(SETTINGS_TAG)
def check_secrets_keys(
    app_configs: Sequence[AppConfig] | None, **kwargs: Any
) -> list[CheckMessage]:
    """The value is never printed: it is the key to every secret kept."""
    generate = (
        'python3 -c "import base64, secrets; '
        'print(base64.urlsafe_b64encode(secrets.token_bytes(32)).decode())"'
    )
    messages: list[CheckMessage] = []
    if not _is_fernet_key(settings.PULSE_SECRETS_KEY):
        messages.append(
            Error(
                "PULSE_SECRETS_KEY is not a Fernet key (32 bytes in URL-safe base64: "
                "44 characters, nothing around or between them).",
                hint=f"Set the key the stored secrets were sealed with, kept apart "
                f"from the dumps; a new installation generates one: {generate}",
                id="pulse.E026",
            )
        )
    previous = settings.PULSE_SECRETS_KEY_PREVIOUS
    if previous and not _is_fernet_key(previous):
        messages.append(
            Error(
                "PULSE_SECRETS_KEY_PREVIOUS is set and is not a Fernet key (44 "
                "characters, nothing around or between them).",
                hint="Set it to the key PULSE_SECRETS_KEY held before the change, or "
                "leave it blank once make reencrypt-secrets reports none remaining.",
                id="pulse.E027",
            )
        )
    if not settings.DEBUG:
        for name in ("PULSE_SECRETS_KEY", "PULSE_SECRETS_KEY_PREVIOUS"):
            if _decoded(getattr(settings, name)) in _PLACEHOLDER_BYTES:
                messages.append(
                    Error(
                        f"{name} is a placeholder key published in Pulse's "
                        "repository: anyone can open what it seals.",
                        hint=f"Outside development, generate a key of your own: "
                        f"{generate}",
                        id="pulse.E033",
                    )
                )
    return messages


def _is_fernet_key(value: str) -> bool:
    """32 bytes, written exactly as base64 writes them. Fernet's own decoder drops
    what is outside the alphabet, so a key with a space, a dot or a newline in it
    would open the same secrets while comparing as another value."""
    raw = _decoded(value)
    return (
        raw is not None
        and len(raw) == 32
        and base64.urlsafe_b64encode(raw).decode() == value
    )


def _decoded(value: str) -> bytes | None:
    try:
        return base64.urlsafe_b64decode(value)
    except binascii.Error, ValueError:
        return None


class Retired(NamedTuple):
    level: type[Warning] | type[Info]
    message: str
    hint: str
    id: str


RETIRED_SETTINGS = {
    "PULSE_WEBHOOK_TIMEOUT_S": Retired(
        Warning,
        "PULSE_WEBHOOK_TIMEOUT_S is no longer read; set PULSE_DELIVERY_TIMEOUT_S.",
        "Remove PULSE_WEBHOOK_TIMEOUT_S from .env (docs/adr/0054).",
        "pulse.W002",
    ),
    "PULSE_ALERT_MAX_ATTEMPTS": Retired(
        Warning,
        "PULSE_ALERT_MAX_ATTEMPTS is no longer read; set PULSE_DELIVERY_RETRY_MINUTES.",
        "Remove PULSE_ALERT_MAX_ATTEMPTS from .env (docs/adr/0054).",
        "pulse.W003",
    ),
    # Kept on purpose until the next release, so it must not fail deploy-check.
    "PULSE_WEBHOOK_URL": Retired(
        Info,
        "PULSE_WEBHOOK_URL is no longer read: alerts go to each organization's "
        "destinations.",
        "An organization with no destination is not alerted: its owner or an admin "
        "creates them (README, Alert destinations). Keep the line until the next "
        "release, so a rollback starts (docs/adr/0054).",
        "pulse.I001",
    ),
}


@register(SETTINGS_TAG)
def check_retired_settings(
    app_configs: Sequence[AppConfig] | None, **kwargs: Any
) -> list[CheckMessage]:
    return [
        retired.level(retired.message, hint=retired.hint, id=retired.id)
        for retired in (
            RETIRED_SETTINGS[name] for name in settings.PULSE_RETIRED_SETTINGS
        )
    ]


@register(SETTINGS_TAG)
def check_signup(
    app_configs: Sequence[AppConfig] | None, **kwargs: Any
) -> list[CheckMessage]:
    mode = settings.PULSE_SIGNUP
    if mode in SIGNUP_MODES:
        return []
    return [
        Error(
            f"PULSE_SIGNUP={mode!r} must be closed or open.",
            hint="Set PULSE_SIGNUP in .env to closed (the default) or open.",
            id="pulse.E024",
        )
    ]


@register(SETTINGS_TAG)
def check_purge(
    app_configs: Sequence[AppConfig] | None, **kwargs: Any
) -> list[CheckMessage]:
    if settings.PULSE_PURGE_ENABLED or settings.DEBUG:
        return []
    return [
        Warning(
            "PULSE_PURGE_ENABLED=false outside development: what was deleted is "
            "kept past its grace period, and the purge only logs what it would remove.",
            hint="Set PULSE_PURGE_ENABLED=true in .env once the purge may run again "
            "(docs/adr/0059).",
            id="pulse.W004",
        )
    ]


def _fits_raw_checks(name: str, *, never: str) -> list[Error]:
    """A threshold's checks at the longest interval_s must fit in the raw checks kept.

    N checks span N - 1 intervals; asking for N leaves one interval for late checks
    and the prune's cut at the hour (docs/adr/0004, amended 2026-11-25).
    """
    threshold = getattr(settings, name)
    days = settings.PULSE_RAW_CHECK_DAYS
    if not (1 <= threshold <= MAX_THRESHOLD and 1 <= days <= MAX_RAW_CHECK_DAYS):
        return []  # E001 or E011 already says what is wrong
    needed_s = threshold * MAX_INTERVAL_S
    if needed_s <= days * DAY_S:
        return []
    needed_days = -(-needed_s // DAY_S)
    return [
        Error(
            f"{name}={threshold} is more checks than PULSE_RAW_CHECK_DAYS={days} "
            f"days safely keep for a monitor checked every {MAX_INTERVAL_S} s (the "
            f"longest interval_s): that monitor might never {never}.",
            hint=f"Set {name} to {days * DAY_S // MAX_INTERVAL_S} or less, or "
            f"PULSE_RAW_CHECK_DAYS to {needed_days} or more.",
            id="pulse.E014",
        )
    ]


def _delivery_errors() -> list[Error]:
    errors = _in_range(
        "PULSE_DELIVERY_TIMEOUT_S",
        1,
        MAX_DELIVERY_TIMEOUT_S,
        id="pulse.E028",
        hint="Set it in .env. Each step of an attempt (connect, send, read) may "
        "take this long.",
    )
    errors += _in_range(
        "PULSE_DELIVERY_RETRY_MINUTES",
        MIN_DELIVERY_RETRY_MINUTES,
        MAX_DELIVERY_RETRY_MINUTES,
        id="pulse.E029",
        hint="Set it in .env. Temporary failures are retried this long from a "
        "delivery's first attempt.",
    )
    errors += _in_range(
        "PULSE_DELIVERY_MAX_AGE_HOURS",
        1,
        MAX_DELIVERY_MAX_AGE_HOURS,
        id="pulse.E030",
        hint="Set it in .env. Nothing is sent this many hours after its event.",
    )
    window: int = settings.PULSE_DELIVERY_RETRY_MINUTES
    age: int = settings.PULSE_DELIVERY_MAX_AGE_HOURS
    if not errors and window > age * 60:
        errors.append(
            Error(
                f"PULSE_DELIVERY_RETRY_MINUTES={window} is longer than "
                f"PULSE_DELIVERY_MAX_AGE_HOURS={age} hours.",
                hint="Set it in .env. A delivery stops at its age limit, so a longer "
                "retry window is never used.",
                id="pulse.E036",
            )
        )
    return errors


def _in_range(name: str, low: int, high: int, *, id: str, hint: str) -> list[Error]:
    value = getattr(settings, name)
    if low <= value <= high:
        return []
    return [
        Error(f"{name}={value} must be between {low} and {high}.", hint=hint, id=id)
    ]
