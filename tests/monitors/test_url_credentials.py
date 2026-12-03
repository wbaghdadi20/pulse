"""No user name or password in a monitor's URL: every member of the organization can
read it (docs/adr/0036)."""

import pytest
from django.core.exceptions import ValidationError
from django.urls import reverse

from core.openapi import PulseSchemaGenerator
from monitors.models import Monitor
from monitors.validators import validate_http_url
from tests.conftest import MONITOR_PAYLOAD, create_monitor

pytestmark = pytest.mark.django_db

REFUSED = (
    "A URL must not hold a user name or password: every member of the "
    "organization can read it."
)

WITH_CREDENTIALS = [
    "https://deploy:s3cret@erp.example.com/health",
    "https://deploy@erp.example.com/health",
    "https://:s3cret@erp.example.com/health",
    "https://de%70loy:s3%40cret@erp.example.com/health",
    "http://deploy:s3cret@[2001:db8::1]:8080/health",
    "http://@erp.example.com/health",
]
WITHOUT_CREDENTIALS = [
    "https://erp.example.com/health?ref=pulse",
    "https://erp.example.com/health?notify=ops@erp.example.com",
    "https://erp.example.com/@health",
    "https://erp.example.com/health#@top",
    "https://erp.example.com/health%40",
    "http://[2001:db8::1]:8080/health",
]


# --- the validator ---------------------------------------------------------------


@pytest.mark.parametrize("url", WITH_CREDENTIALS)
def test_a_user_name_or_password_before_the_host_is_refused(url):
    with pytest.raises(ValidationError) as refused:
        validate_http_url(url)

    assert refused.value.messages == [REFUSED]


@pytest.mark.parametrize("url", WITHOUT_CREDENTIALS)
def test_an_at_sign_after_the_host_is_no_credential(url):
    validate_http_url(url)


# --- the API ---------------------------------------------------------------------


@pytest.mark.parametrize("url", WITH_CREDENTIALS[:3])
def test_creating_a_monitor_with_credentials_in_its_url_is_a_400_on_url(api, url):
    response = api.post(
        reverse("monitor-list"), {**MONITOR_PAYLOAD, "url": url}, format="json"
    )

    assert response.status_code == 400
    assert response.json() == {"url": [REFUSED]}
    assert not Monitor.objects.exists()


def test_changing_a_url_to_one_with_credentials_is_a_400_and_keeps_the_old(api):
    monitor = create_monitor(url="https://erp.example.com/health")

    response = api.patch(
        reverse("monitor-detail", args=[monitor.pk]),
        {"url": "https://deploy:s3cret@erp.example.com/health"},
        format="json",
    )

    assert response.status_code == 400
    assert response.json() == {"url": [REFUSED]}
    monitor.refresh_from_db()
    assert monitor.url == "https://erp.example.com/health"


def test_the_url_documents_who_reads_it_and_what_it_must_not_hold():
    schema = PulseSchemaGenerator().get_schema(public=True)
    components = schema["components"]["schemas"]

    for component in ("Monitor", "MonitorRequest", "PatchedMonitorRequest"):
        described = components[component]["properties"]["url"]["description"]
        assert "Every member of the organization can read it" in described, component
        assert "token" in described, component
        assert "user name or password" in described, component
