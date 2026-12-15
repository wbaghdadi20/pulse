"""A check that fails to connect while every reference of its scope fails too
judges nothing: `invalid` (docs/adr/0057). The probe runs for real on
httpx.MockTransport; the references' connections are the `paths` fake and their
names the `dns` fake."""

import logging
import ssl
from collections.abc import Callable
from datetime import timedelta

import httpx
import pytest
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from core import outbound
from monitors import services
from monitors.models import Check, Incident, Monitor

pytestmark = pytest.mark.django_db

TARGET = "93.184.216.34"
PRIVATE_TARGET = "10.0.0.5"
PUBLIC_REFERENCES = {"ref-a.example": "1.1.1.1", "ref-b.example": "8.8.4.4"}
PRIVATE_REFERENCES = {"gw.lan": "10.9.0.1"}

Handler = Callable[[httpx.Request], httpx.Response]


def refused(request: httpx.Request) -> httpx.Response:
    raise httpx.ConnectError("refused", request=request) from ConnectionRefusedError()


class Service:
    """What the monitored service does: `handler` answers or raises."""

    def __init__(self) -> None:
        self.handler: Handler = refused

    def client(self) -> httpx.Client:
        return httpx.Client(
            transport=httpx.MockTransport(lambda request: self.handler(request)),
            trust_env=False,
        )


@pytest.fixture(autouse=True)
def thresholds(settings):
    settings.PULSE_FAIL_THRESHOLD = 3
    settings.PULSE_OK_THRESHOLD = 2


@pytest.fixture
def service(monkeypatch, dns) -> Service:
    fake = Service()
    monkeypatch.setattr(outbound, "client", fake.client)
    dns["target"] = [TARGET]
    return fake


@pytest.fixture
def references(settings, dns) -> None:
    for host, address in {**PUBLIC_REFERENCES, **PRIVATE_REFERENCES}.items():
        dns[host] = [address]
    settings.PULSE_CONNECTIVITY_TARGETS = [f"{host}:443" for host in PUBLIC_REFERENCES]
    settings.PULSE_PRIVATE_CONNECTIVITY_TARGETS = [
        f"{host}:22" for host in PRIVATE_REFERENCES
    ]


def check(monitor: Monitor, times: int = 1) -> list[services.CheckResult]:
    return [services.check_monitor(monitor) for _ in range(times)]


def outcomes(monitor: Monitor) -> list[tuple[str, str | None]]:
    return list(
        Check.objects.filter(monitor=monitor)
        .order_by("checked_at", "id")
        .values_list("outcome", "error_type")
    )


def open_incidents(monitor: Monitor) -> int:
    return Incident.objects.filter(monitor=monitor, resolved_at__isnull=True).count()


def last_checked(monitor: Monitor):
    return Monitor.objects.get(pk=monitor.pk).last_checked_at


# --- the public scope -----------------------------------------------------------------


def test_refused_while_every_public_reference_fails_is_invalid(
    monitor, service, references, paths
):
    paths.down = set(PUBLIC_REFERENCES.values())

    results = check(monitor, 4)

    assert outcomes(monitor) == [("invalid", "connection_refused")] * 4
    assert results[-1] == {
        "outcome": "invalid",
        "ok": False,
        "status_code": None,
        "latency_ms": results[-1]["latency_ms"],
        "error_type": "connection_refused",
    }
    assert open_incidents(monitor) == 0
    assert last_checked(monitor) is None
    assert services.get_uptime(monitor, 7)["checks"] == 0


def test_with_one_reference_answering_it_is_down_as_before(
    monitor, service, references, paths
):
    paths.down = {"1.1.1.1"}

    check(monitor, 3)

    assert outcomes(monitor) == [("down", "connection_refused")] * 3
    assert open_incidents(monitor) == 1
    assert last_checked(monitor) is not None


def no_syn_ack(request: httpx.Request) -> httpx.Response:
    raise httpx.ConnectTimeout("timed out", request=request)


def reset(request: httpx.Request) -> httpx.Response:
    raise httpx.ConnectError("reset", request=request)


@pytest.mark.parametrize(
    ("handler", "error"), [(no_syn_ack, "timeout"), (reset, "error")]
)
def test_every_connection_level_cause_can_be_invalid(
    monitor, service, references, paths, handler, error
):
    service.handler = handler
    paths.down = {"*"}

    check(monitor)

    assert outcomes(monitor) == [("invalid", error)]


# --- scopes ---------------------------------------------------------------------------


def test_a_private_target_is_judged_by_the_private_references(
    monitor, service, references, paths, settings, dns
):
    dns["target"] = [PRIVATE_TARGET]
    settings.PULSE_ALLOWED_PRIVATE_HOSTS = ["target"]
    paths.down = set(PRIVATE_REFERENCES.values())

    check(monitor)

    assert outcomes(monitor) == [("invalid", "connection_refused")]
    assert ("1.1.1.1", 443) not in paths.opened


def test_a_public_target_is_not_excused_by_failing_private_references(
    monitor, service, references, paths
):
    paths.down = set(PRIVATE_REFERENCES.values())

    check(monitor)

    assert outcomes(monitor) == [("down", "connection_refused")]
    assert ("10.9.0.1", 22) not in paths.opened


def test_a_name_that_never_resolved_is_judged_public(
    monitor, service, references, paths, dns
):
    dns["target"] = []
    paths.down = {"*"}

    check(monitor)

    assert outcomes(monitor) == [("invalid", "dns")]
    assert {address for address, _ in paths.opened} == set(PUBLIC_REFERENCES.values())


def test_a_name_that_stops_resolving_keeps_its_last_scope(
    monitor, service, references, paths, settings, dns
):
    dns["target"] = [PRIVATE_TARGET]
    settings.PULSE_ALLOWED_PRIVATE_HOSTS = ["target"]
    service.handler = lambda request: httpx.Response(200)
    check(monitor)
    dns["target"] = []
    paths.down = set(PRIVATE_REFERENCES.values())

    check(Monitor.objects.get(pk=monitor.pk))

    assert outcomes(monitor)[-1] == ("invalid", "dns")
    assert {address for address, _ in paths.opened} == {"10.9.0.1"}


# --- never invalid --------------------------------------------------------------------


def tls_failure(request: httpx.Request) -> httpx.Response:
    raise httpx.ConnectError("handshake", request=request) from ssl.SSLError(
        1, "certificate has expired"
    )


@pytest.mark.parametrize(
    ("handler", "expected"),
    [
        (lambda request: httpx.Response(500), ("down", "wrong_status")),
        (tls_failure, ("down", "tls")),
    ],
)
def test_an_answer_or_a_tls_failure_is_down_whatever_the_references_say(
    monitor, service, references, paths, handler, expected
):
    service.handler = handler
    paths.down = {"*"}

    check(monitor)

    assert outcomes(monitor) == [expected]
    assert paths.opened == [], "no probe: the service answered"


def accepts_then_hangs(request: httpx.Request) -> httpx.Response:
    raise httpx.ReadTimeout("no headers", request=request)


def test_a_service_that_accepts_then_hangs_is_down_whatever_the_references_say(
    monitor, service, references, paths
):
    service.handler = accepts_then_hangs
    paths.down = {"*"}

    check(monitor)

    assert outcomes(monitor) == [("down", "timeout")]
    assert paths.opened == [], "connected: Pulse's path works"


def test_a_failed_assertion_is_down_whatever_the_references_say(
    monitor, service, references, paths
):
    Monitor.objects.filter(pk=monitor.pk).update(assertions={"status": "ok"})
    service.handler = lambda request: httpx.Response(200, json={"status": "down"})
    paths.down = {"*"}

    check(Monitor.objects.get(pk=monitor.pk))

    assert outcomes(monitor) == [("down", "assertion_failed")]


def test_a_blocked_address_is_down_whatever_the_references_say(
    monitor, service, references, paths, dns
):
    dns["target"] = ["10.0.0.1"]
    paths.down = {"*"}

    check(monitor)

    assert outcomes(monitor) == [("down", "blocked")]
    assert paths.opened == []


def test_without_references_a_connection_failure_is_down_as_before(
    monitor, service, paths, dns
):
    check(monitor, 3)

    assert outcomes(monitor) == [("down", "connection_refused")] * 3
    assert open_incidents(monitor) == 1
    assert (paths.opened, dns.lookups) == ([], ["target"] * 3)


# --- cost -----------------------------------------------------------------------------


def test_ten_failed_checks_probe_the_scope_once(monitor, service, references, paths):
    paths.down = {"*"}

    check(monitor, 10)

    assert sorted(paths.opened) == [("1.1.1.1", 443), ("8.8.4.4", 443)]


# --- incidents and state --------------------------------------------------------------


def test_an_open_incident_with_only_invalid_checks_stays_open_and_stale(
    api, monitor, service, references, paths
):
    service.handler = lambda request: httpx.Response(503)
    check(monitor, 3)
    assert open_incidents(monitor) == 1
    service.handler = refused
    ten_minutes_ago = timezone.now() - timedelta(minutes=10)
    Monitor.objects.filter(pk=monitor.pk).update(last_checked_at=ten_minutes_ago)
    paths.down = {"*"}

    check(Monitor.objects.get(pk=monitor.pk), 10)

    assert open_incidents(monitor) == 1
    assert last_checked(monitor) == ten_minutes_ago
    shown = api.get(f"/monitors/{monitor.pk}/").json()
    assert (shown["state"], shown["stale"]) == ("down", True)
    assert shown["latest_check"]["outcome"] == "invalid"


def test_check_now_answers_an_invalid_check(api, monitor, service, references, paths):
    paths.down = {"*"}

    answer = api.post(f"/monitors/{monitor.pk}/check/")

    assert answer.status_code == 200
    body = answer.json()
    assert (body["outcome"], body["ok"], body["error_type"]) == (
        "invalid",
        False,
        "connection_refused",
    )


# --- the last address -----------------------------------------------------------------


def test_the_last_address_is_written_only_when_it_changes(monitor, service, dns):
    service.handler = lambda request: httpx.Response(200)

    with CaptureQueriesContext(connection) as queries:
        check(monitor)
        check(Monitor.objects.get(pk=monitor.pk))
    dns["target"] = ["2606:4700:4700::1111"]
    check(Monitor.objects.get(pk=monitor.pk))

    writes = [
        q for q in queries if '"last_address"' in q["sql"] and "UPDATE" in q["sql"]
    ]
    assert len(writes) == 1
    assert Monitor.objects.get(pk=monitor.pk).last_address == "2606:4700:4700::1111"


# --- the log --------------------------------------------------------------------------


def test_the_log_line_names_the_cause_and_scope_never_the_url_or_address(
    monitor, service, references, paths, caplog
):
    paths.down = {"*"}

    with caplog.at_level(logging.INFO, logger="monitors.services"):
        check(monitor)

    (line,) = [r.getMessage() for r in caplog.records if "invalid" in r.getMessage()]
    assert line == (
        f"monitor {monitor.pk}: invalid, cause=pulse_network scope=public "
        "error=connection_refused"
    )
    logged = " ".join(record.getMessage() for record in caplog.records)
    assert TARGET not in logged
    assert "target:8000" not in logged
