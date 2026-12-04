import pytest
from django.db.models import Q
from rest_framework.test import APIClient

from core.db import PercentileCont
from monitors.models import Check
from tests.conftest import create_monitor


def test_health_is_public_and_ok():
    response = APIClient().get("/health")
    assert response.status_code == 200
    assert response.json() == {"status": "ok"}


def test_health_rejects_other_methods():
    assert APIClient().post("/health").status_code == 405


@pytest.mark.parametrize("fraction", [-0.1, 1.5])
def test_percentile_fraction_must_be_between_0_and_1(fraction):
    with pytest.raises(ValueError):
        PercentileCont("latency_ms", fraction)


@pytest.mark.django_db
def test_a_percentile_with_a_filter_takes_only_the_rows_it_keeps():
    monitor = create_monitor()
    for outcome, latency_ms in [("up", 10), ("up", 20), ("down", 5000)]:
        Check.objects.create(monitor=monitor, outcome=outcome, latency_ms=latency_ms)

    p95 = Check.objects.aggregate(
        up=PercentileCont("latency_ms", 1.0, filter=Q(outcome="up"))
    )

    assert p95 == {"up": 20.0}
