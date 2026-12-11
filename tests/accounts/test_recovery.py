"""A login with a recovery proof: during a flood of wrong passwords on the email, the
person the operator verified gets in with the proof and their password, while every
ordinary login for the email keeps answering 429. The proof skips the per-email count
only, works once, for 15 minutes, for at most 3 passwords; any proof that is not live
for the email makes an ordinary login."""

import logging
import re
from collections.abc import Callable
from datetime import timedelta
from typing import Any

import pytest
from django.core.cache import caches
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from accounts import recovery, services
from accounts.models import RecoveryProof, User
from tests.conftest import TenantClient

pytestmark = pytest.mark.django_db

EMAIL = "bob@acme.example"
PASSWORD = "a long passphrase only Bob knows"
# 30 s into a clock minute.
MINUTE = 1_800_000_000 - 1_800_000_000 % 60
T = MINUTE + 30
THROTTLED = {"detail": "Request was throttled. Expected available in 30 seconds."}
REFUSED = {"detail": "Invalid email or password."}


@pytest.fixture
def bob() -> User:
    return User.objects.create_user(EMAIL, PASSWORD)


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> Callable[[float], None]:
    """Pins the per-email limit's clock at T; call it to move it."""

    def at(moment: float) -> None:
        monkeypatch.setattr(services, "attempts_clock", lambda: moment)

    at(T)
    return at


def proof_for(email: str = EMAIL, now: Any = None) -> str:
    return recovery.issue(email, "Ops Carol", "carol", now=now).proof


ABSENT = object()


def log_in(password: str, n: int, proof: Any = ABSENT, email: str = EMAIL):
    """A login from address 198.51.100.<n>: each n is a client of its own, with its
    own per-address limit of 5 a minute."""
    body = {"email": email, "password": password}
    if proof is not ABSENT:
        body["recovery_proof"] = proof
    client = TenantClient(REMOTE_ADDR=f"198.51.100.{n}")
    return client.post("/login", body, format="json")


def flood(first: int = 1) -> None:
    """10 wrong passwords for the email this minute, 5 from each of two addresses."""
    codes = [log_in(f"guess {i}", n=first + i % 2).status_code for i in range(10)]
    assert set(codes) <= {401, 429}


def email_count(email: str = EMAIL) -> Any:
    key = services._email_key(email)
    return caches["ratelimit"].get(f"rl:{key}:{T // 60}")


def actions_of(user: User) -> list[str]:
    return list(services.activity(user.pk).values_list("action", flat=True))


def proof_row(proof: str) -> RecoveryProof:
    return RecoveryProof.objects.get(proof_hash=recovery._hash(proof))


# ---- The person gets in; nothing else does ----------------------------------------


def test_during_a_flood_a_proof_and_the_right_password_get_in_while_ordinary_logins_wait(
    bob, clock
):
    proof = proof_for()
    flood()
    assert log_in(PASSWORD, n=50).status_code == 429
    count = email_count()

    response = log_in(PASSWORD, n=60, proof=proof)

    assert response.status_code == 200
    assert response.headers["Cache-Control"] == "no-store"
    assert set(response.json()) == {
        "access_token",
        "token_type",
        "expires_in",
        "refresh_token",
        "refresh_expires_in",
    }
    assert email_count() == count
    after = log_in(PASSWORD, n=70)
    assert after.status_code == 429
    assert after.json() == THROTTLED
    assert bob.sessions.count() == 1


def test_the_login_is_a_password_login(bob, clock):
    proof = proof_for()
    flood()

    token = log_in(PASSWORD, n=60, proof=proof).json()["access_token"]

    client = TenantClient()
    client.credentials(HTTP_AUTHORIZATION=f"Bearer {token}")
    # Ending every session needs a password typed in the last 5 minutes.
    assert client.post("/logout/all").status_code == 204


def test_clearing_the_counter_alone_does_not_get_in_during_a_flood(bob, clock):
    flood()
    caches["ratelimit"].clear()

    flood(first=3)

    assert log_in(PASSWORD, n=50).status_code == 429


def test_a_new_password_alone_does_not_get_in_during_a_flood(bob, clock):
    flood()
    bob.set_password("a new passphrase only Bob knows")
    bob.save()

    flood(first=3)

    assert log_in("a new passphrase only Bob knows", n=50).status_code == 429


def test_the_proof_works_once(bob, clock):
    proof = proof_for()
    flood()
    assert log_in(PASSWORD, n=60, proof=proof).status_code == 200

    again = log_in(PASSWORD, n=61, proof=proof)

    assert again.status_code == 429
    assert again.json() == THROTTLED
    assert actions_of(bob).count("recovery_login") == 1


def test_three_wrong_passwords_use_the_proof_up(bob, clock):
    proof = proof_for()
    flood()

    codes = [log_in(f"wrong {i}", n=60 + i, proof=proof).status_code for i in range(3)]

    assert codes == [401, 401, 401]
    assert proof_row(proof).attempts == 3
    assert actions_of(bob)[:3] == ["login_failed"] * 3
    assert log_in(PASSWORD, n=63, proof=proof).status_code == 429


def test_a_wrong_then_the_right_password_gets_in(bob, clock):
    proof = proof_for()
    flood()

    first = log_in("wrong", n=60, proof=proof)
    second = log_in(PASSWORD, n=61, proof=proof)

    assert (first.status_code, first.json()) == (401, REFUSED)
    assert second.status_code == 200
    row = proof_row(proof)
    assert row.attempts == 2
    assert row.used_at is not None


def test_without_a_flood_the_proof_works_the_same(bob, clock):
    proof = proof_for()

    assert log_in(PASSWORD, n=60, proof=proof).status_code == 200
    assert proof_row(proof).used_at is not None
    assert actions_of(bob)[:2] == ["recovery_login", "login"]


def test_a_newer_proof_works_and_the_one_it_ended_does_not(bob, clock):
    first = proof_for()
    second = proof_for()
    flood()

    assert log_in(PASSWORD, n=60, proof=first).status_code == 429
    assert log_in(PASSWORD, n=61, proof=second).status_code == 200


def test_another_case_of_the_email_works(bob, clock):
    proof = proof_for()
    flood()

    assert (
        log_in(PASSWORD, n=60, proof=proof, email="BOB@Acme.example").status_code == 200
    )


def test_a_proof_claimed_for_one_person_is_never_spent_on_anothers_login(
    bob, clock, monkeypatch
):
    """The email names another account between the claim and the password check
    (nothing changes an email today): the login is an ordinary one."""
    carol = User.objects.create_user("carol@acme.example", "carol's own passphrase")
    proof = proof_for()
    flood()
    real_claim = recovery.claim_attempt

    def claim_then_swap_emails(*args: Any) -> recovery.Claim | None:
        claim = real_claim(*args)
        User.objects.filter(pk=bob.pk).update(email="bob-before@acme.example")
        User.objects.filter(pk=carol.pk).update(email=EMAIL)
        return claim

    monkeypatch.setattr(recovery, "claim_attempt", claim_then_swap_emails)

    response = log_in("carol's own passphrase", n=60, proof=proof)

    assert (response.status_code, response.json()) == (429, THROTTLED)
    assert proof_row(proof).used_at is None
    assert not carol.sessions.exists()


def test_the_limit_per_address_still_holds(bob, clock, one_clock_minute):
    proof = proof_for()
    for i in range(5):
        log_in(f"wrong {i}", n=60)

    response = log_in(PASSWORD, n=60, proof=proof)

    assert response.status_code == 429
    assert proof_row(proof).attempts == 0


@pytest.mark.parametrize("value", ["p" * 129, "", None])
def test_a_proof_blank_null_or_too_long_is_400_and_claims_nothing(bob, clock, value):
    proof = proof_for()

    response = log_in(PASSWORD, n=60, proof=value)

    assert response.status_code == 400
    assert set(response.json()) == {"recovery_proof"}
    assert proof_row(proof).attempts == 0


# ---- A proof that is not live makes an ordinary login ------------------------------


def unusable_proof(kind: str, bob: User) -> str:
    """A proof of this kind, set up before the flood."""
    if kind == "made up":
        return "m" * 43
    if kind == "expired":
        return proof_for(now=timezone.now() - timedelta(minutes=15, seconds=1))
    if kind == "of another email":
        User.objects.create_user("alice@acme.example", "alice's own passphrase")
        return proof_for("alice@acme.example")
    proof = proof_for()
    if kind == "used":
        assert log_in(PASSWORD, n=90, proof=proof).status_code == 200
    elif kind == "ended":
        proof_for()
    elif kind == "used up":
        for i in range(3):
            assert log_in(f"wrong {i}", n=90, proof=proof).status_code == 401
    return proof


UNUSABLE = ["made up", "expired", "of another email", "used", "ended", "used up"]


@pytest.mark.parametrize("kind", UNUSABLE)
def test_every_unusable_proof_is_an_ordinary_login(bob, clock, kind):
    """As without the field: a wrong password counts and is login_failed; at the
    limit even the right password is 429."""
    proof = unusable_proof(kind, bob)
    for i in range(9):
        log_in(f"guess {i}", n=1 + i % 2)
    events = actions_of(bob)

    wrong = log_in("wrong", n=60, proof=proof)
    right = log_in(PASSWORD, n=61, proof=proof)

    assert (wrong.status_code, wrong.json()) == (401, REFUSED)
    assert (right.status_code, right.json()) == (429, THROTTLED)
    assert right.headers["Retry-After"] == "30"
    assert email_count() == 11
    assert actions_of(bob) == ["login_failed", *events]


def statements(queries: CaptureQueriesContext) -> list[str]:
    """The statements without their values, which differ from case to case."""
    return [re.sub(r"'[^']*'|\b\d+\b", "?", q["sql"]) for q in queries]


def test_every_unusable_proof_runs_the_same_statements(bob, clock, settings):
    settings.PULSE_WRONG_PASSWORD_LIMIT_PER_MINUTE = 1000
    seen = {}
    for n, kind in enumerate(UNUSABLE, start=60):
        proof = unusable_proof(kind, bob)
        with CaptureQueriesContext(connection) as queries:
            assert log_in("wrong", n=n, proof=proof).status_code == 401
        seen[kind] = statements(queries)

    assert len({tuple(s) for s in seen.values()}) == 1, seen


def test_a_login_without_the_field_runs_no_statement_more_than_before(bob, clock):
    with CaptureQueriesContext(connection) as without:
        assert log_in(PASSWORD, n=60).status_code == 200
    with CaptureQueriesContext(connection) as made_up:
        assert log_in(PASSWORD, n=61, proof="m" * 43).status_code == 200

    assert not any("recovery_proofs" in q["sql"] for q in without)
    assert len(made_up) == len(without) + 1


# ---- What it records --------------------------------------------------------------


def test_the_activity_shows_the_recovery_login_after_its_login(bob, clock):
    flood()
    proof = proof_for()

    log_in(PASSWORD, n=60, proof=proof)

    events = list(services.activity(bob.pk)[:3])
    assert [e.action for e in events] == ["recovery_login", "login", "recovery_issued"]
    assert events[0].address == events[1].address == "198.51.100.60"
    assert events[2].address is None


def test_the_use_is_logged_without_the_proof_or_a_token(bob, clock, caplog):
    caplog.set_level(logging.DEBUG)
    proof = proof_for()
    flood()
    refused = log_in("wrong", n=60, proof=proof)
    too_long = log_in(PASSWORD, n=61, proof=proof + "x" * 100)

    issued = log_in(PASSWORD, n=62, proof=proof).json()

    (used,) = [r for r in caplog.records if r.getMessage() == "recovery proof used"]
    assert used.levelname == "INFO"
    session = bob.sessions.get()
    assert (used.user_id, used.proof_id, used.session_id) == (
        bob.pk,
        proof_row(proof).pk,
        str(session.pk),
    )
    secrets = [proof, issued["access_token"], issued["refresh_token"]]
    for record in caplog.records:
        line = f"{record.getMessage()} {vars(record)}"
        assert not any(secret in line for secret in secrets), line
    for body in (refused.content, too_long.content):
        assert proof.encode() not in body
