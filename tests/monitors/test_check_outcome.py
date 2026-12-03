"""A check is saved with its outcome, judged once; the database holds the rules for
writers that skip the service."""

import pytest
from django.db import IntegrityError, transaction

from core.db import violated_constraint
from monitors import services
from monitors.models import Check

pytestmark = pytest.mark.django_db


def saved(monitor) -> tuple[str, int | None, str | None]:
    check = Check.objects.get(monitor=monitor)
    return check.outcome, check.status_code, check.error_type


def test_a_code_from_600_to_999_is_saved_as_it_came_and_down(monitor, fake_check):
    fake_check(status_code=999)

    result = services.check_monitor(monitor)

    assert (result["outcome"], result["ok"]) == ("down", False)
    assert saved(monitor) == ("down", 999, "wrong_status")


def test_an_answer_after_timeout_s_is_saved_as_a_timeout_with_its_code(
    monitor, fake_check
):
    fake_check(status_code=200, latency_ms=monitor.timeout_s * 1000 + 1)

    services.check_monitor(monitor)

    assert saved(monitor) == ("down", 200, "timeout")


def test_an_expected_answer_is_saved_up(monitor, fake_check):
    fake_check(status_code=200)

    assert services.check_monitor(monitor)["ok"] is True
    assert saved(monitor) == ("up", 200, None)


def refused(monitor, **fields) -> str | None:
    values = {"outcome": "up", "status_code": 200, "latency_ms": 1, **fields}
    with pytest.raises(IntegrityError) as caught, transaction.atomic():
        Check.objects.create(monitor=monitor, **values)
    return violated_constraint(caught.value)


@pytest.mark.parametrize("outcome", ["ok", "unknown", ""])
def test_the_database_refuses_an_outcome_it_does_not_know(monitor, outcome):
    assert refused(monitor, outcome=outcome) == "ck_check_outcome"


@pytest.mark.parametrize("status_code", [0, 99, 1000, 32_000])
def test_the_database_refuses_a_code_no_answer_can_carry(monitor, status_code):
    assert refused(monitor, status_code=status_code) == "ck_check_status_code"


@pytest.mark.parametrize("status_code", [None, 100, 599, 600, 999])
def test_the_database_keeps_any_code_an_answer_can_carry(monitor, status_code):
    Check.objects.create(
        monitor=monitor, outcome="down", status_code=status_code, latency_ms=1
    )

    assert Check.objects.get(monitor=monitor).status_code == status_code
