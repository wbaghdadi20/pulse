"""DJANGO_SECRET_KEY keys the per-email wrong-password count, the password-reset
count and a login's password mark: rotating it logs no one out, restarts the counts
and ends the logins waiting for their code (SECURITY.md, Rotating
DJANGO_SECRET_KEY)."""

import re
import tomllib
from pathlib import Path

import pytest
from django.conf import settings as django_settings

from accounts.models import User
from tests.accounts.conftest import PASSWORD
from tests.accounts.test_guessing_limit import log_in, wrong_logins
from tests.conftest import TenantClient, enrol, totp

ROOT = Path(__file__).resolve().parent.parent.parent
ROTATED = "rotated-test-key-not-a-secret"


@pytest.mark.django_db
@pytest.mark.usefixtures("bob", "clock")
def test_tokens_issued_before_a_new_secret_key_still_work(settings):
    issued = log_in("bob@example.com", PASSWORD).json()

    settings.SECRET_KEY = ROTATED
    client = TenantClient()
    client.credentials(HTTP_AUTHORIZATION=f"Bearer {issued['access_token']}")

    assert client.get("/me/sessions").status_code == 200
    refreshed = TenantClient().post(
        "/token/refresh", {"refresh_token": issued["refresh_token"]}, format="json"
    )
    assert refreshed.status_code == 200


@pytest.mark.django_db
@pytest.mark.usefixtures("bob", "clock")
def test_a_new_secret_key_restarts_the_wrong_password_count(settings):
    assert wrong_logins("bob@example.com", 11) == [401] * 10 + [429]

    settings.SECRET_KEY = ROTATED

    assert wrong_logins("bob@example.com", 1, first=20) == [401]


@pytest.mark.django_db
def test_a_new_secret_key_ends_the_logins_waiting_for_their_code(settings):
    carol = User.objects.create_user("carol@example.com", PASSWORD)
    enrol(carol)
    client = TenantClient()
    started = client.post(
        "/login", {"email": carol.email, "password": PASSWORD}, format="json"
    ).json()

    settings.SECRET_KEY = ROTATED
    response = client.post(
        "/login/mfa", {"challenge": started["challenge"], "code": totp()}, format="json"
    )

    assert (response.status_code, response.json()["code"]) == (
        401,
        "mfa_challenge_expired",
    )


# What would make a rotation log people out or break what was handed out.
SIGNS_WITH_THE_KEY = re.compile(
    r"\bsalted_hmac\b|django\.core\.signing|\bsigning\.|\bSECRET_KEY\b|PasswordResetTokenGenerator"
)


def test_the_secret_key_has_only_the_use_security_md_describes():
    packages = tomllib.loads((ROOT / "pyproject.toml").read_text())["tool"]["mypy"][
        "files"
    ]
    sources = [
        path
        for package in packages
        if package != "tests"
        for path in (
            (ROOT / package).rglob("*.py")
            if (ROOT / package).is_dir()
            else [ROOT / package]
        )
        if "migrations" not in path.parts
    ]
    uses = {
        f"{path.relative_to(ROOT)}: {line.strip()}"
        for path in sources
        for line in path.read_text().splitlines()
        if SIGNS_WITH_THE_KEY.search(line.replace("DJANGO_SECRET_KEY", ""))
    }
    known = {
        "accounts/services.py: from django.utils.crypto import salted_hmac",
        "accounts/services.py: digest = salted_hmac(",
        "accounts/password_reset.py: from django.utils.crypto import salted_hmac",
        "accounts/password_reset.py: digest = salted_hmac(",
        "accounts/challenge.py: from django.utils.crypto import salted_hmac",
        "accounts/challenge.py: return salted_hmac(",
        'config/settings.py: SECRET_KEY = env_str("DJANGO_SECRET_KEY")',
    }
    apps = {
        "django.contrib.sessions",
        "django.contrib.messages",
        "django.contrib.admin",
    }

    message = "DJANGO_SECRET_KEY has a new use: update SECURITY.md, Rotating DJANGO_SECRET_KEY, and this test"
    assert uses == known, message
    assert not apps & set(django_settings.INSTALLED_APPS), message
