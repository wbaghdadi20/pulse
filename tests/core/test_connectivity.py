"""core.connectivity: the references of a scope, probed by name with a TCP
connection that sends nothing, the answer kept 30 s per process. No real network:
the autouse `dns` fixture answers the lookups, `paths` stands in for the
connections (tests/conftest.py)."""

import logging
import time

import pytest

from core import connectivity, ssrf
from core.connectivity import Reference, Scope

PUBLIC_A, PUBLIC_B = "93.184.216.34", "1.1.1.1"


@pytest.fixture
def two_public(settings, dns) -> None:
    dns["ref-a.example"] = [PUBLIC_A]
    dns["ref-b.example"] = ["8.8.4.4"]
    settings.PULSE_CONNECTIVITY_TARGETS = ["ref-a.example:443", "ref-b.example:53"]


# --- the values -----------------------------------------------------------------------


@pytest.mark.parametrize(
    ("value", "reference"),
    [
        ("one.example:443", Reference("one.example", 443)),
        (" 192.0.2.1:53 ", Reference("192.0.2.1", 53)),
        ("[2001:db8::1]:443", Reference("2001:db8::1", 443)),
        ("x:65535", Reference("x", 65535)),
    ],
)
def test_a_reference_is_host_and_port(value, reference):
    assert connectivity.parse(value) == reference


@pytest.mark.parametrize(
    "value",
    [
        "one.example",
        "one.example:",
        ":443",
        "one.example:0",
        "one.example:65536",
        "one.example:https",
        "2001:db8::1:443",
        "[not-v6]:443",
        "a b:443",
        "[]:443",
    ],
)
def test_anything_else_is_refused(value):
    with pytest.raises(ValueError):
        connectivity.parse(value)


def test_a_reference_reads_back_as_it_is_written():
    assert str(Reference("2001:db8::1", 443)) == "[2001:db8::1]:443"
    assert str(Reference("one.example", 53)) == "one.example:53"


@pytest.mark.parametrize(
    ("address", "scope"),
    [
        (None, Scope.PUBLIC),
        (PUBLIC_A, Scope.PUBLIC),
        ("2606:4700:4700::1111", Scope.PUBLIC),
        ("10.0.0.5", Scope.PRIVATE),
        ("172.18.0.3", Scope.PRIVATE),
        ("127.0.0.1", Scope.PRIVATE),
        ("fd00::5", Scope.PRIVATE),
    ],
)
def test_a_scope_is_the_class_of_the_address(address, scope):
    assert connectivity.scope_of(address) is scope


# --- probing --------------------------------------------------------------------------


def test_a_scope_without_references_is_reachable_without_a_probe(paths, dns):
    assert connectivity.reachable(Scope.PUBLIC) is True
    assert connectivity.reachable(Scope.PRIVATE) is True
    assert (paths.opened, dns.lookups) == ([], [])


def test_one_reference_answering_is_enough(two_public, paths):
    paths.down = {PUBLIC_A}

    assert connectivity.reachable(Scope.PUBLIC) is True


def test_every_reference_failing_is_unreachable(two_public, paths):
    paths.down = {"*"}

    assert connectivity.reachable(Scope.PUBLIC) is False
    assert sorted(paths.opened) == [("8.8.4.4", 53), (PUBLIC_A, 443)]


def test_a_reference_that_does_not_resolve_fails(two_public, paths, dns):
    dns["ref-a.example"] = []
    dns["ref-b.example"] = []

    assert connectivity.reachable(Scope.PUBLIC) is False
    assert paths.opened == []


def test_only_the_first_address_is_tried(settings, dns, paths):
    dns["ref.example"] = [PUBLIC_A, PUBLIC_B]
    settings.PULSE_CONNECTIVITY_TARGETS = ["ref.example:443"]

    connectivity.reachable(Scope.PUBLIC)

    assert paths.opened == [(PUBLIC_A, 443)]


@pytest.mark.parametrize("first", [True, False])
def test_either_answer_is_kept_30_seconds(two_public, paths, first):
    paths.down = set() if first else {"*"}
    assert connectivity.reachable(Scope.PUBLIC, now=1000.0) is first
    paths.down = {"*"} if first else set()

    assert connectivity.reachable(Scope.PUBLIC, now=1029.9) is first
    assert connectivity.reachable(Scope.PUBLIC, now=1030.0) is not first


def test_scopes_are_kept_apart(settings, dns, paths):
    dns["inside.lan"] = ["10.1.2.3"]
    settings.PULSE_PRIVATE_CONNECTIVITY_TARGETS = ["inside.lan:22"]
    settings.PULSE_CONNECTIVITY_TARGETS = [f"{PUBLIC_A}:443"]
    paths.down = {"10.1.2.3"}

    assert connectivity.reachable(Scope.PRIVATE, now=0.0) is False
    assert connectivity.reachable(Scope.PUBLIC, now=0.0) is True


def test_ten_failures_in_30_seconds_probe_once(two_public, paths):
    paths.down = {"*"}

    for n in range(10):
        connectivity.reachable(Scope.PUBLIC, now=500.0 + n * 3)

    assert len(paths.opened) == 2  # the two references, once


def test_a_hundred_failures_in_a_minute_probe_twice_at_most(two_public, paths):
    paths.down = {"*"}

    for n in range(100):
        connectivity.reachable(Scope.PUBLIC, now=500.0 + n * 0.6)

    assert len(paths.opened) == 2 * 2


def test_hanging_references_give_up_within_the_bound(settings, dns, monkeypatch):
    monkeypatch.setattr(connectivity, "RESOLVE_TIMEOUT_S", 0.2)
    monkeypatch.setattr(connectivity, "PROBE_MAX_S", 0.4)
    settings.PULSE_CONNECTIVITY_TARGETS = ["a.example:1", "b.example:1", "c.example:1"]

    def hangs(host: str, port: int) -> list[str]:
        time.sleep(2)
        return [PUBLIC_A]

    monkeypatch.setattr(ssrf, "resolve", hangs)
    started = time.monotonic()

    assert connectivity.reachable(Scope.PUBLIC) is False
    assert time.monotonic() - started < 1


# --- no new access --------------------------------------------------------------------


def test_a_public_reference_on_a_private_address_is_ignored(
    settings, dns, paths, caplog
):
    dns["wrong.example"] = [PUBLIC_A, "10.0.0.1"]
    settings.PULSE_CONNECTIVITY_TARGETS = ["wrong.example:443"]

    with caplog.at_level(logging.WARNING, logger="core.connectivity"):
        assert connectivity.reachable(Scope.PUBLIC, now=0.0) is True
        assert connectivity.reachable(Scope.PUBLIC, now=100.0) is True

    assert paths.opened == [], "never connected to"
    (record,) = caplog.records
    assert record.getMessage() == (
        "connectivity: public reference wrong.example:443 ignored: its addresses "
        "are not all global"
    )


@pytest.mark.parametrize(
    "addresses",
    [
        ["93.184.216.34"],
        ["10.0.0.1", "169.254.169.254"],
        ["fe80::1"],
        ["100.100.100.200"],
        ["fd00:ec2::254"],
        ["64:ff9b::a9fe:a9fe"],
        ["64:ff9b::a00:1"],
        ["64:ff9b:1::a00:1"],
        ["::ffff:169.254.169.254"],
        ["::ffff:100.100.100.200"],
        ["2002:a9fe:a9fe::1"],
        ["2001:0:4136:e378:8000:63bf:56fe:5601"],
        ["::a9fe:a9fe"],
        ["::ffff:0:a9fe:a9fe"],
    ],
)
def test_a_private_reference_off_the_private_network_is_ignored(
    settings, dns, paths, addresses
):
    dns["inside.lan"] = addresses
    settings.PULSE_PRIVATE_CONNECTIVITY_TARGETS = ["inside.lan:22"]

    assert connectivity.reachable(Scope.PRIVATE) is True
    assert paths.opened == []


@pytest.mark.parametrize(
    "address",
    [
        "10.0.0.1",
        "172.18.0.3",
        "192.168.1.1",
        "100.64.0.1",
        "fd00::5",
        "::ffff:10.0.0.1",
    ],
)
def test_a_private_reference_on_a_private_address_is_probed(
    settings, dns, paths, address
):
    dns["inside.lan"] = [address]
    settings.PULSE_PRIVATE_CONNECTIVITY_TARGETS = ["inside.lan:22"]

    connectivity.reachable(Scope.PRIVATE)

    assert paths.opened == [(address, 22)]


def test_an_ignored_reference_does_not_excuse_a_failing_one(settings, dns, paths):
    dns["wrong.example"] = ["10.0.0.1"]
    settings.PULSE_CONNECTIVITY_TARGETS = ["wrong.example:443", f"{PUBLIC_A}:443"]
    paths.down = {"*"}

    assert connectivity.reachable(Scope.PUBLIC) is False


def test_a_value_the_settings_check_refuses_is_no_reference(settings, paths):
    settings.PULSE_CONNECTIVITY_TARGETS = ["no-port.example"]

    assert connectivity.references(Scope.PUBLIC) == []
    assert connectivity.reachable(Scope.PUBLIC) is True


# --- logs -----------------------------------------------------------------------------


def test_a_change_of_answer_is_logged_once_each_way(two_public, paths, caplog):
    paths.down = {"*"}
    with caplog.at_level(logging.WARNING, logger="core.connectivity"):
        connectivity.reachable(Scope.PUBLIC, now=0.0)
        connectivity.reachable(Scope.PUBLIC, now=40.0)
        paths.down = set()
        connectivity.reachable(Scope.PUBLIC, now=80.0)
        connectivity.reachable(Scope.PUBLIC, now=120.0)

    assert [record.getMessage() for record in caplog.records] == [
        "connectivity: public references unreachable",
        "connectivity: public references reachable again",
    ]


@pytest.mark.parametrize(
    ("debug", "targets", "warned"),
    [(False, [], True), (True, [], False), (False, ["one.example:443"], False)],
)
def test_production_without_public_references_is_warned_about(
    settings, debug, targets, warned
):
    settings.DEBUG = debug
    settings.PULSE_CONNECTIVITY_TARGETS = targets

    assert (connectivity.missing_references_warning() is not None) is warned
