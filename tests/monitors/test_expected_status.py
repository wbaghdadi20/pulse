"""A monitor expects status classes and codes, and an answer passes when its code is
listed or its class is (docs/adr/0037): judging, the API's validation and default,
what the database refuses, and the schema. The migration of existing monitors:
test_expected_status_migration.py."""

from typing import Any

import pytest
from django.db import IntegrityError, connection, transaction
from django.urls import reverse

from core.db import violated_constraint
from core.openapi import PulseSchemaGenerator
from monitors import services
from monitors.models import Alert, CheckOutcome, Incident, Monitor
from monitors.verdict import Observation, Verdict, judge
from tests.conftest import MONITOR_PAYLOAD, create_monitor

UP = Verdict(CheckOutcome.UP, None)
WRONG_STATUS = Verdict(CheckOutcome.DOWN, "wrong_status")
ANY_2XX = {"classes": ["2xx"], "codes": []}


def expecting(classes: list[str], codes: list[int], **fields: Any) -> Monitor:
    return Monitor(
        name="t",
        url="http://target:8000/",
        timeout_s=5,
        interval_s=10,
        expected_status_classes=classes,
        expected_status_codes=codes,
        **fields,
    )


def answer(status_code: int, **fields: Any) -> Observation:
    return Observation(status_code=status_code, latency_ms=80, **fields)


# --- judging -----------------------------------------------------------------------


@pytest.mark.parametrize(
    ("classes", "codes", "status_code", "verdict"),
    [
        (["2xx"], [], 200, UP),
        (["2xx"], [], 204, UP),
        (["2xx"], [], 299, UP),
        (["2xx"], [], 301, WRONG_STATUS),
        ([], [200, 301], 301, UP),
        ([], [200, 301], 302, WRONG_STATUS),
        ([], [200, 301], 204, WRONG_STATUS),
        (["2xx"], [404], 404, UP),
        (["2xx"], [404], 410, WRONG_STATUS),
        (["2xx", "3xx"], [], 503, WRONG_STATUS),
        (["2xx", "3xx"], [], 302, UP),
        (["5xx"], [], 522, UP),
        ([], [418], 418, UP),
        (["2xx", "3xx", "4xx", "5xx"], [], 599, UP),
        (["2xx"], [200], 103, WRONG_STATUS),
    ],
)
def test_an_answer_passes_when_its_code_or_its_class_is_expected(
    classes, codes, status_code, verdict
):
    assert judge(answer(status_code), expecting(classes, codes), None) == verdict


@pytest.mark.parametrize(
    ("held", "verdict"),
    [(True, UP), (False, Verdict(CheckOutcome.DOWN, "assertion_failed"))],
)
def test_with_assertions_the_body_decides_whatever_is_expected(held, verdict):
    monitor = expecting(["2xx"], [], assertions={"database": "ok"})

    assert judge(answer(500, assertions_held=held), monitor, None) == verdict


@pytest.mark.django_db
def test_three_503s_in_a_row_with_2xx_expected_open_an_availability_incident(
    fake_check, settings
):
    settings.PULSE_FAIL_THRESHOLD = 3
    monitor = create_monitor()
    fake_check(status_code=503)

    results = [services.check_monitor(monitor) for _ in range(3)]

    assert [r["error_type"] for r in results] == ["wrong_status"] * 3
    incident = Incident.objects.get(monitor=monitor)
    assert (incident.kind, incident.resolved_at) == ("availability", None)
    assert Alert.objects.filter(incident=incident, kind="opened").exists()


# --- the API -----------------------------------------------------------------------


def create(api, **fields: Any):
    return api.post(
        reverse("monitor-list"), {**MONITOR_PAYLOAD, **fields}, format="json"
    )


def change(api, monitor: Monitor, **fields: Any):
    return api.patch(
        reverse("monitor-detail", args=[monitor.pk]), fields, format="json"
    )


def stored(monitor: Monitor) -> dict[str, list[Any]]:
    monitor.refresh_from_db()
    return {
        "classes": monitor.expected_status_classes,
        "codes": monitor.expected_status_codes,
    }


@pytest.mark.django_db
def test_a_new_monitor_expects_any_2xx(api):
    response = create(api)

    assert response.status_code == 201
    assert response.json()["expected_status"] == ANY_2XX
    assert stored(Monitor.objects.get()) == ANY_2XX


@pytest.mark.django_db
@pytest.mark.parametrize(
    "expected_status",
    [
        {"classes": [], "codes": [200, 301]},
        {"classes": ["2xx"], "codes": [301]},
        {"classes": ["2xx"], "codes": [204]},
        {"classes": ["2xx", "3xx", "4xx", "5xx"], "codes": []},
        {"classes": [], "codes": [299, 522]},
        {"classes": [], "codes": list(range(580, 600))},
    ],
)
def test_any_mix_of_classes_and_codes_is_stored_and_answered(api, expected_status):
    response = create(api, expected_status=expected_status)

    assert response.status_code == 201
    assert response.json()["expected_status"] == expected_status
    assert stored(Monitor.objects.get()) == expected_status


@pytest.mark.django_db
def test_repeats_are_removed_and_both_lists_sorted(api):
    response = create(
        api,
        expected_status={"classes": ["5xx", "2xx", "5xx"], "codes": [522, 299, 522]},
    )

    expected = {"classes": ["2xx", "5xx"], "codes": [299, 522]}
    assert response.json()["expected_status"] == expected
    assert stored(Monitor.objects.get()) == expected


REFUSED = [
    pytest.param(
        {"classes": ["6xx"], "codes": []},
        {"classes": {"0": ['"6xx" is not a valid choice.']}},
        id="6xx",
    ),
    pytest.param(
        {"classes": ["2xx", "1xx"], "codes": []},
        {"classes": {"1": ['"1xx" is not a valid choice.']}},
        id="1xx",
    ),
    pytest.param(
        {"classes": ["200"], "codes": []},
        {"classes": {"0": ['"200" is not a valid choice.']}},
        id="a code as a class",
    ),
    pytest.param(
        {"classes": [], "codes": [99]},
        {"codes": {"0": ["Ensure this value is greater than or equal to 200."]}},
        id="99",
    ),
    pytest.param(
        {"classes": ["2xx"], "codes": [301, 102]},
        {"codes": {"1": ["Ensure this value is greater than or equal to 200."]}},
        id="102",
    ),
    pytest.param(
        {"classes": [], "codes": [600]},
        {"codes": {"0": ["Ensure this value is less than or equal to 599."]}},
        id="600",
    ),
    pytest.param(
        {"classes": [], "codes": list(range(200, 221))},
        {"codes": ["Ensure this field has no more than 20 elements."]},
        id="21 codes",
    ),
    pytest.param(
        {"classes": [], "codes": []},
        {"non_field_errors": ["Expect at least one class or code."]},
        id="nothing",
    ),
    pytest.param(
        {"classes": ["2xx"]},
        {"codes": ["This field is required."]},
        id="no codes",
    ),
    pytest.param(
        {"codes": [200]},
        {"classes": ["This field is required."]},
        id="no classes",
    ),
    pytest.param(
        200,
        {"non_field_errors": ["Invalid data. Expected a dictionary, but got int."]},
        id="one code, as before",
    ),
    pytest.param(None, ["This field may not be null."], id="null"),
]


@pytest.mark.django_db
@pytest.mark.parametrize(("expected_status", "errors"), REFUSED)
def test_a_refused_expectation_is_a_400_naming_the_field_and_the_position(
    api, expected_status, errors
):
    response = create(api, expected_status=expected_status)

    assert response.status_code == 400
    assert response.json() == {"expected_status": errors}
    assert not Monitor.objects.exists()


@pytest.mark.django_db
@pytest.mark.parametrize(("expected_status", "errors"), REFUSED)
def test_a_change_to_a_refused_expectation_is_a_400_and_keeps_the_pair(
    api, monitor, expected_status, errors
):
    response = change(api, monitor, expected_status=expected_status)

    assert response.status_code == 400
    assert response.json() == {"expected_status": errors}
    assert stored(monitor) == ANY_2XX


@pytest.mark.django_db
def test_a_change_replaces_the_pair(api):
    monitor = create_monitor(
        expected_status_classes=["2xx"], expected_status_codes=[404]
    )

    response = change(api, monitor, expected_status={"classes": [], "codes": [301]})

    assert response.status_code == 200
    assert response.json()["expected_status"] == {"classes": [], "codes": [301]}
    assert stored(monitor) == {"classes": [], "codes": [301]}


@pytest.mark.django_db
def test_a_change_without_it_keeps_the_pair(api):
    monitor = create_monitor(expected_status_classes=[], expected_status_codes=[301])

    response = change(api, monitor, interval_s=60)

    assert response.status_code == 200
    assert response.json()["expected_status"] == {"classes": [], "codes": [301]}
    assert stored(monitor) == {"classes": [], "codes": [301]}


# --- the database --------------------------------------------------------------------


@pytest.mark.django_db
@pytest.mark.parametrize(
    ("classes", "codes", "constraint"),
    [
        (["1xx"], [], "ck_monitor_status_classes_valid"),
        (["6xx"], [], "ck_monitor_status_classes_valid"),
        (["2xx"], [102], "ck_monitor_status_codes_valid"),
        ([], [199], "ck_monitor_status_codes_valid"),
        ([], [600], "ck_monitor_status_codes_valid"),
        ([], list(range(200, 221)), "ck_monitor_status_codes_valid"),
        ([], [], "ck_monitor_expects_a_status"),
    ],
)
def test_the_database_refuses_what_the_api_refuses(monitor, classes, codes, constraint):
    with pytest.raises(IntegrityError) as refused, transaction.atomic():
        Monitor.objects.filter(pk=monitor.pk).update(
            expected_status_classes=classes, expected_status_codes=codes
        )

    assert violated_constraint(refused.value) == constraint


@pytest.mark.django_db
@pytest.mark.parametrize(
    ("column", "value", "constraint"),
    [
        ("expected_status_classes", "{{2xx}}", "ck_monitor_status_classes_valid"),
        ("expected_status_classes", "{NULL}", "ck_monitor_status_classes_valid"),
        (
            "expected_status_codes",
            "{{200,201},{202,203}}",
            "ck_monitor_status_codes_valid",
        ),
        ("expected_status_codes", "{NULL}", "ck_monitor_status_codes_valid"),
    ],
)
def test_the_database_refuses_nested_lists_and_empty_elements(
    monitor, column, value, constraint
):
    """Only SQL can write them: the ORM refuses them first."""
    with pytest.raises(IntegrityError) as refused, transaction.atomic():
        with connection.cursor() as cursor:
            cursor.execute(
                f"UPDATE monitors SET {column} = '{value}' WHERE id = %s", [monitor.pk]
            )

    assert violated_constraint(refused.value) == constraint


@pytest.mark.django_db
@pytest.mark.parametrize(
    ("classes", "codes"),
    [(["2xx", "3xx", "4xx", "5xx"], []), ([], [200, 599]), ([], list(range(200, 220)))],
)
def test_the_database_takes_the_edges_of_the_range(monitor, classes, codes):
    Monitor.objects.filter(pk=monitor.pk).update(
        expected_status_classes=classes, expected_status_codes=codes
    )

    assert stored(monitor) == {"classes": classes, "codes": codes}


# --- the schema ----------------------------------------------------------------------


@pytest.mark.django_db
def test_the_schema_shows_the_classes_as_an_enum_and_the_codes_as_a_range():
    components = PulseSchemaGenerator().get_schema(public=True)["components"]["schemas"]

    assert components["StatusClassEnum"]["enum"] == ["2xx", "3xx", "4xx", "5xx"]
    for name in ("ExpectedStatus", "ExpectedStatusRequest"):
        fields = components[name]["properties"]
        assert fields["classes"]["items"] == {
            "$ref": "#/components/schemas/StatusClassEnum"
        }, name
        assert fields["classes"]["maxItems"] == 4, name
        assert fields["codes"]["items"] == {
            "type": "integer",
            "minimum": 200,
            "maximum": 599,
        }, name
        assert fields["codes"]["maxItems"] == 20, name
        assert sorted(components[name]["required"]) == ["classes", "codes"], name
    for name in ("Monitor", "MonitorRequest", "PatchedMonitorRequest"):
        described = components[name]["properties"]["expected_status"]["description"]
        assert "Any code from 200 to 599, registered or not" in described, name
        assert "1xx is never a final answer" in described, name
        assert "Ignored when `assertions` is set" in described, name
