"""make recovery-proof: the operator's command prints a proof once, stores its hash,
ends the earlier one, writes recovery_issued and a WARNING naming who issued it, and
refuses an account nobody can log in to."""

import getpass
import hashlib
import logging
from datetime import UTC, timedelta
from io import StringIO
from typing import Any

import pytest
from django.core.management import call_command
from django.core.management.base import CommandError

from accounts.models import AccountEvent, RecoveryProof, User

pytestmark = pytest.mark.django_db

EMAIL = "bob@acme.example"


@pytest.fixture
def bob() -> User:
    return User.objects.create_user(EMAIL, "a long passphrase only Bob knows")


def issue(email: str = EMAIL, *extra: str) -> str:
    out = StringIO()
    call_command(
        "issue_recovery_proof",
        email,
        "--operator",
        "Ops Carol",
        "--ran-by",
        "carol",
        *extra,
        stdout=out,
    )
    return out.getvalue()


def printed_proof(output: str) -> str:
    return output.splitlines()[1]


def recovery_records(caplog: pytest.LogCaptureFixture) -> list[Any]:
    """The log records of accounts.recovery, with their extra fields."""
    return [r for r in caplog.records if r.name == "accounts.recovery"]


def test_the_proof_is_printed_once_and_only_its_hash_is_stored(bob):
    output = issue()

    proof = printed_proof(output)
    row = RecoveryProof.objects.get(user=bob)
    until = row.expires_at.astimezone(UTC)
    assert output == (
        f"Recovery proof for {EMAIL}, valid until {until:%Y-%m-%d %H:%M} UTC, "
        f"for one login and at most 3 passwords:\n{proof}\n"
    )
    assert len(proof) == 43
    assert output.count(proof) == 1
    assert row.proof_hash == hashlib.sha256(proof.encode()).hexdigest()
    assert row.expires_at == row.created_at + timedelta(minutes=15)
    assert (row.issued_by, row.ran_by) == ("Ops Carol", "carol")
    assert row.attempts == 0
    assert row.used_at is None and row.ended_at is None


def test_another_case_of_the_email_is_the_same_account(bob):
    output = issue(" Bob@ACME.example")

    assert output.startswith(f"Recovery proof for {EMAIL},")
    assert RecoveryProof.objects.filter(user=bob).count() == 1


def test_it_writes_recovery_issued_and_a_warning_naming_who_issued_it(bob, caplog):
    caplog.set_level(logging.DEBUG)

    proof = printed_proof(issue())

    event = AccountEvent.objects.get(user=bob)
    assert event.action == "recovery_issued"
    assert event.address is None
    (line,) = recovery_records(caplog)
    row = RecoveryProof.objects.get(user=bob)
    assert line.levelname == "WARNING"
    assert line.getMessage() == "recovery proof issued"
    assert (line.operator, line.ran_by, line.user_id, line.proof_id) == (
        "Ops Carol",
        "carol",
        bob.pk,
        row.pk,
    )
    assert line.expires_at == row.expires_at.isoformat()
    for record in caplog.records:
        text = f"{record.getMessage()} {vars(record)}"
        assert proof not in text
        assert EMAIL not in text


def test_a_second_proof_ends_the_first(bob):
    first = printed_proof(issue())

    second = printed_proof(issue())

    assert first != second
    old, new = RecoveryProof.objects.filter(user=bob).order_by("pk")
    assert old.ended_at is not None
    assert new.ended_at is None and new.used_at is None
    assert new.proof_hash == hashlib.sha256(second.encode()).hexdigest()


@pytest.mark.parametrize("email", ["nobody@acme.example", "nopassword@acme.example"])
def test_an_account_nobody_can_log_in_to_is_refused_in_the_same_words(
    bob, caplog, email
):
    User.objects.create_user("nopassword@acme.example", None)
    caplog.set_level(logging.DEBUG)

    with pytest.raises(CommandError) as refused:
        issue(email)

    assert str(refused.value) == "No account that can log in has this email."
    assert not RecoveryProof.objects.exists()
    assert not AccountEvent.objects.exists()
    assert not recovery_records(caplog)


OFF_ONE_LINE = ["", "   ", "c" * 101, "Ops\nCarol", "a\x00b"]


@pytest.mark.parametrize("option", ["--operator", "--ran-by"])
@pytest.mark.parametrize("value", OFF_ONE_LINE)
def test_a_name_off_one_line_or_too_long_is_refused(bob, option, value):
    names = {"--operator": "Ops Carol", "--ran-by": "carol", option: value}

    with pytest.raises(CommandError) as refused:
        call_command(
            "issue_recovery_proof",
            EMAIL,
            *[part for pair in names.items() for part in pair],
            stdout=StringIO(),
        )

    assert str(refused.value) == f"{option}: 1 to 100 characters, on one line."
    assert not RecoveryProof.objects.exists()
    assert not AccountEvent.objects.exists()


def test_ran_by_is_this_process_user_unless_given(bob, caplog):
    caplog.set_level(logging.WARNING)

    call_command(
        "issue_recovery_proof", EMAIL, "--operator", "Ops Carol", stdout=StringIO()
    )

    (line,) = recovery_records(caplog)
    assert line.ran_by == getpass.getuser()
    assert RecoveryProof.objects.get(user=bob).ran_by == getpass.getuser()


def test_end_ends_the_live_proof_and_logs_it(bob, caplog):
    issue()
    caplog.clear()

    output = issue(EMAIL, "--end")

    assert output == "Recovery proofs ended: 1\n"
    assert RecoveryProof.objects.get(user=bob).ended_at is not None
    (line,) = recovery_records(caplog)
    assert line.levelname == "WARNING"
    assert line.getMessage() == "recovery proof ended"
    assert (line.operator, line.ran_by, line.user_id, line.ended) == (
        "Ops Carol",
        "carol",
        bob.pk,
        1,
    )
    assert list(AccountEvent.objects.values_list("action", flat=True)) == [
        "recovery_issued"
    ]


def test_end_run_twice_ends_nothing_the_second_time(bob):
    issue()
    issue(EMAIL, "--end")
    ended_at = RecoveryProof.objects.get(user=bob).ended_at

    assert issue(EMAIL, "--end") == "Recovery proofs ended: 0\n"
    assert RecoveryProof.objects.get(user=bob).ended_at == ended_at


def test_end_refuses_an_unknown_account_as_issue_does(bob):
    with pytest.raises(CommandError) as refused:
        issue("nobody@acme.example", "--end")

    assert str(refused.value) == "No account that can log in has this email."
