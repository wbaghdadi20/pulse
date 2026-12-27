"""A fallback being decided (docs/adr/0070) while its incident ends, its monitor or its
destinations change, or others decide it too, on real connections; and a worker killed
at any of its statements. The rows are committed for the other connections to see them:
`committed` empties acme's tables afterwards."""

import threading
from datetime import timedelta
from typing import Any

import pytest
from django.db import connection, transaction

from monitors import incident_rules, routes
from monitors import services as monitor_services
from monitors.models import AlertRoute, Incident, Monitor
from notifications import deliveries, fallback, services, sweep, tasks
from notifications.errors import OpenIncidents
from notifications.models import (
    AttemptOutcome,
    Delivery,
    DeliveryAttempt,
    DeliveryStatus,
    Destination,
    Notification,
    Reason,
)
from notifications.strategies import Outcome
from tests.conftest import (
    create_destination,
    create_monitor,
    create_route,
    create_team,
)
from tests.monitors.test_soft_delete_races import Scene, scene  # noqa: F401
from tests.notifications import conftest as delivering
from tests.notifications import test_delivery_races as races
from tests.teams.test_team_delete_race import while_the_first_holds

receiver = delivering.receiver
actor = races.actor
inside = races.inside


@pytest.fixture
def backup(committed) -> Destination:
    destination = create_destination(
        "backup", "https://backup.example/hook", routed=False
    )
    create_route(destination, is_fallback=True)
    return destination


@pytest.fixture
def general(committed) -> Destination:
    return create_destination("general", "https://general.example/hook")


@pytest.fixture
def failed(general, backup, published) -> Notification:
    """An open incident's opening, refused for good by the only destination it had;
    its worker died before it decided."""
    return refused(incident_rules.open_incident_for(create_monitor(None)))


def refused(incident: Incident) -> Notification:
    opening = Notification.objects.get(ordering_key=f"incident:{incident.pk}")
    opening.deliveries.update(
        status=DeliveryStatus.FAILED,
        reason=Reason.RECEIVER_REFUSED,
        attempts=1,
        cycle_attempts=1,
    )
    return opening


def incident_of(opening: Notification) -> Incident:
    return Incident.objects.get(alerts__notification=opening)


def told(opening: Notification) -> list[tuple[str, bool]]:
    rows = Delivery.objects.filter(notification=opening).order_by("pk")
    return list(rows.values_list("destination__name", "fallback"))


BOTH = [("general", False), ("backup", True)]


# --- its incident ends ----------------------------------------------------------------


def test_a_recovery_waits_for_the_decision_then_tells_the_fallback_too(
    committed, failed
):
    incident = incident_of(failed)

    while_the_first_holds(
        lambda: fallback.decide(failed.pk),
        inside(committed, lambda: incident_rules.resolve_incident(incident)),
    )

    assert told(failed) == BOTH
    ending = Notification.objects.get(closes=True)
    assert told(ending) == BOTH


@pytest.mark.parametrize("decision_first", [True, False])
def test_an_organization_restored_during_the_decision_sends_nothing(
    committed, failed, backup, decision_first
):
    """The decision's own deliveries are among those the restore ends."""

    def decide() -> None:
        fallback.decide(failed.pk)

    def restore() -> None:
        with transaction.atomic():
            deliveries.skip_left_by_deletion()

    first, second = (decide, restore) if decision_first else (restore, decide)
    while_the_first_holds(first, inside(committed, second))

    made = failed.deliveries.filter(fallback=True).values_list("status", "reason")
    ended = [(DeliveryStatus.SKIPPED, Reason.ORGANIZATION_WAS_DELETED)]
    assert list(made) == (ended if decision_first else [])


def test_a_recovery_first_leaves_nothing_to_decide_and_is_not_waited_for(
    committed, failed
):
    incident = incident_of(failed)

    decided = while_the_first_holds(
        lambda: incident_rules.resolve_incident(incident),
        inside(committed, lambda: fallback.decide(failed.pk)),
        second_waits=False,
    )

    assert decided is False
    assert fallback.sweep() == 0
    assert told(failed) == [("general", False)]
    assert told(Notification.objects.get(closes=True)) == [("general", False)]


def test_a_monitor_deleted_meanwhile_skips_the_fallback_not_sent_yet(
    scene: Scene,  # noqa: F811
    backup,
):
    opening = refused(incident_rules.open_incident_for(scene.monitor))

    while_the_first_holds(
        lambda: fallback.decide(opening.pk), scene.in_org(scene.delete)
    )

    made = Delivery.objects.get(notification=opening, fallback=True)
    assert (made.status, made.reason) == ("skipped", Reason.MONITOR_DELETED)
    assert told(Notification.objects.get(closes=True)) == [("on-call", False)]


# --- several decide -------------------------------------------------------------------


def test_a_second_decider_neither_waits_nor_decides(committed, failed):
    second = while_the_first_holds(
        lambda: fallback.decide(failed.pk),
        inside(committed, lambda: fallback.decide(failed.pk)),
        second_waits=False,
    )

    assert second is False
    assert fallback.decide(failed.pk) is False
    assert told(failed) == BOTH


def test_two_sweeps_and_a_worker_at_once_make_one_set(committed, failed):
    delivery = failed.deliveries.get()
    together = threading.Barrier(3)
    raised: list[Exception] = []

    def run(work) -> None:
        try:
            together.wait(timeout=10)
            inside(committed, work)()
        except Exception as exc:
            raised.append(exc)
        finally:
            connection.close()

    threads = [
        threading.Thread(target=run, args=(work,))
        for work in (
            fallback.sweep,
            fallback.sweep,
            lambda: fallback.after_unsent(delivery.pk),
        )
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=30)

    assert raised == []
    assert told(failed) == BOTH


def test_two_last_deliveries_failing_at_once_leave_one_decision(
    committed, general, backup, published
):
    """Each worker commits its result, then asks: the later of the two sees both."""
    create_destination("other", "https://other.example/hook")
    incident = incident_rules.open_incident_for(create_monitor(None))
    opening = Notification.objects.get(ordering_key=f"incident:{incident.pk}")
    refusal = Outcome(
        AttemptOutcome.REJECTED,
        final=True,
        reason=Reason.RECEIVER_REFUSED,
        status_code=410,
        error="410",
    )
    claims = []
    for delivery in opening.deliveries.order_by("pk"):
        claimed = deliveries.claim(committed, delivery.pk)
        assert isinstance(claimed, deliveries.Claimed)
        claims.append(claimed)

    def first_fails() -> None:
        deliveries.record(claims[0], refusal, 5)

    def second_fails_and_asks() -> None:
        deliveries.record(claims[1], refusal, 5)
        fallback.after_unsent(claims[1].delivery.pk)

    while_the_first_holds(
        first_fails, inside(committed, second_fails_and_asks), second_waits=False
    )
    assert opening.deliveries.filter(fallback=True).count() == 0
    fallback.after_unsent(claims[0].delivery.pk)

    assert told(opening) == [("general", False), ("other", False), ("backup", True)]


def test_a_sweep_passes_over_an_incident_that_is_held(committed, failed):
    """One organization's held row would otherwise hold every organization's sweep."""
    other = refused(incident_rules.open_incident_for(create_monitor(None, name="b")))
    incident = incident_of(failed)

    decided = while_the_first_holds(
        lambda: Incident.objects.select_for_update().get(pk=incident.pk),
        inside(committed, fallback.sweep),
        second_waits=False,
    )

    assert decided == 1
    assert (told(failed), told(other)) == ([("general", False)], BOTH)
    assert fallback.sweep() == 1
    assert told(failed) == BOTH


# --- a destination changes ---------------------------------------------------------------


@pytest.mark.parametrize("decision_first", [True, False])
@pytest.mark.parametrize(
    ("change", "reason"),
    [
        ("off", Reason.DESTINATION_INACTIVE),
        ("deleted", Reason.DESTINATION_DELETED),
    ],
)
def test_a_fallback_destination_gone_meanwhile_is_skipped_never_sent(
    committed, failed, backup, actor, receiver, decision_first, change, reason
):
    def leave() -> None:
        if change == "off":
            services.change_destination(
                actor, backup.pk, {"status": "inactive"}, recent_password=True
            )
        else:
            services.delete_destination(actor, backup.pk, confirm=True)

    def decide() -> None:
        assert fallback.decide(failed.pk)

    first, second = (decide, leave) if decision_first else (leave, decide)
    while_the_first_holds(first, inside(committed, second), second_waits=False)

    made = Delivery.objects.get(notification=failed, fallback=True)
    tasks.send_delivery(made.pk)
    made.refresh_from_db()
    assert (made.status, made.reason) == ("skipped", reason)
    assert receiver.requests == []


@pytest.mark.parametrize("opening_first", [True, False])
def test_a_primary_switched_off_as_the_incident_opens_leaves_one_set_told(
    committed, general, backup, actor, receiver, published, opening_first
):
    monitor = create_monitor(None)

    def open_one() -> None:
        incident_rules.open_incident_for(monitor)

    def switch_off() -> None:
        services.change_destination(
            actor, general.pk, {"status": "inactive"}, recent_password=True
        )

    first, second = (open_one, switch_off) if opening_first else (switch_off, open_one)
    while_the_first_holds(first, inside(committed, second), second_waits=False)

    opening = Notification.objects.get(closes=False)
    for delivery in list(opening.deliveries.all()):
        tasks.send_delivery(delivery.pk)
    fallback.sweep()
    assert told(opening) == BOTH
    primary = opening.deliveries.get(destination=general)
    assert (primary.status, primary.reason) == ("skipped", Reason.DESTINATION_INACTIVE)
    assert receiver.to("general.example") == []


@pytest.mark.parametrize("decision_first", [True, False])
@pytest.mark.parametrize(
    "change",
    [{"enabled": False}, {"incident_kind": "latency"}, {"is_fallback": False}, None],
    ids=["disabled", "narrowed", "no longer a fallback", "deleted"],
)
def test_a_backup_route_changed_during_the_decision_neither_waits_nor_undoes_it(
    committed, failed, backup, actor, decision_first, change
):
    """What has not committed is not read: the decision came first."""
    route = AlertRoute.objects.get(destination=backup)

    def change_it() -> None:
        if change is None:
            routes.delete_route(actor, route.pk)
        else:
            routes.change_route(actor, route.pk, change)

    def decide() -> None:
        assert fallback.decide(failed.pk)

    first, second = (decide, change_it) if decision_first else (change_it, decide)
    while_the_first_holds(first, inside(committed, second), second_waits=False)

    assert told(failed) == BOTH


@pytest.mark.parametrize("decision_first", [True, False])
def test_a_move_and_a_decision_at_once_do_not_wait_for_each_other(
    committed, general, actor, published, decision_first
):
    web, erp = create_team("Web"), create_team("ERP")
    for team in (web, erp):
        host = f"https://{team.name.lower()}.example/hook"
        create_route(
            create_destination(team.name, host, routed=False),
            is_fallback=True,
            team=team,
        )
    monitor = create_monitor(None, team=web)
    failed = refused(incident_rules.open_incident_for(monitor))

    def move() -> None:
        moved = Monitor.objects.get(pk=monitor.pk)
        monitor_services.move_monitor(actor, moved, erp.pk)

    def decide() -> None:
        assert fallback.decide(failed.pk)

    first, second = (decide, move) if decision_first else (move, decide)
    while_the_first_holds(first, inside(committed, second), second_waits=False)

    assert Monitor.objects.get(pk=monitor.pk).team == erp
    assert told(failed) == [("general", False), ("Web", True)]


def test_a_new_address_asks_while_a_fallback_to_it_is_being_decided(
    committed, failed, backup, actor
):
    """Chosen, then told: at no moment does the address change unasked."""

    def new_address(confirm: bool = False) -> Any:
        try:
            services.change_destination(
                actor,
                backup.pk,
                {"url": "https://elsewhere.example/hook"},
                recent_password=True,
                confirm=confirm,
            )
        except OpenIncidents as refused:
            return refused.count
        return "changed"

    assert new_address() == 1
    asked = while_the_first_holds(
        lambda: fallback.decide(failed.pk),
        inside(committed, new_address),
        second_waits=False,
    )
    assert (asked, new_address()) == (1, 1)
    assert new_address(confirm=True) == "changed"


@pytest.mark.parametrize("decision_first", [True, False])
def test_a_success_at_the_moment_of_the_decision_leaves_both_told_once(
    committed, general, backup, published, decision_first
):
    """Nobody can take back either: the second says it is a fallback."""
    incident = incident_rules.open_incident_for(create_monitor(None))
    opening = Notification.objects.get(ordering_key=f"incident:{incident.pk}")
    claimed = deliveries.claim(committed, opening.deliveries.get().pk)
    assert isinstance(claimed, deliveries.Claimed)
    DeliveryAttempt.objects.update(
        started_at=claimed.now - fallback.FALLBACK_AFTER - timedelta(seconds=1)
    )

    def succeed() -> None:
        deliveries.record(claimed, Outcome(AttemptOutcome.SENT, status_code=200), 5)

    def decide() -> None:
        assert fallback.decide(opening.pk)

    first, second = (decide, succeed) if decision_first else (succeed, decide)
    while_the_first_holds(first, inside(committed, second), second_waits=False)

    assert told(opening) == BOTH
    assert Delivery.objects.get(destination=general).status == DeliveryStatus.SENT
    assert fallback.sweep() == 0


# --- a worker killed ------------------------------------------------------------------------


class Killed(BaseException):
    """No handler on the way catches it."""


def killed_at(statement: int) -> Any:
    seen = iter(range(1, 1000))

    def execute(run, sql, params, many, context) -> Any:
        if next(seen) == statement:
            raise Killed
        return run(sql, params, many, context)

    return connection.execute_wrapper(execute)


def test_killed_at_any_statement_it_leaves_nothing_or_all_of_it(failed, published):
    """All of it: killed after the commit, before it published the messages."""
    published.clear()
    nothing = (None, [("general", False)])
    killed = 0
    while (failed.fallback_at, told(failed)) == nothing:
        killed += 1
        with pytest.raises(Killed), killed_at(killed):
            fallback.decide(failed.pk)
        failed.refresh_from_db()

    assert killed > 5
    assert failed.fallback_at is not None
    assert told(failed) == BOTH
    assert published == []
    assert fallback.sweep() == 0


@pytest.mark.parametrize("statement", [1, 3, 5])
def test_killed_before_the_commit_the_next_sweep_decides(failed, published, statement):
    published.clear()
    with pytest.raises(Killed), killed_at(statement):
        fallback.decide(failed.pk)

    assert fallback.sweep() == 1

    assert told(failed) == BOTH
    made = Delivery.objects.get(notification=failed, fallback=True)
    assert [m.args for m in published] == [(made.pk,)]


def test_killed_before_it_queued_them_the_sweep_queues_them(failed, published):
    assert fallback.decide(failed.pk)
    made = Delivery.objects.get(notification=failed, fallback=True)
    published.clear()  # the messages never left
    Delivery.objects.filter(pk=made.pk).update(
        next_attempt_at=made.next_attempt_at - timedelta(minutes=3)
    )

    assert sweep.sweep() == 1

    assert [m.args for m in published] == [(made.pk,)]
    assert told(failed) == BOTH


def test_a_worker_killed_while_it_sends_a_fallback_is_taken_over(
    committed, failed, receiver
):
    fallback.decide(failed.pk)
    made = Delivery.objects.get(notification=failed, fallback=True)
    assert isinstance(deliveries.claim(committed, made.pk), deliveries.Claimed)
    Delivery.objects.filter(pk=made.pk).update(
        lease_expires_at=made.created_at - timedelta(seconds=1)
    )

    tasks.send_delivery(made.pk)

    made.refresh_from_db()
    assert (made.status, made.attempts, made.fallback) == ("sent", 2, True)
    assert len(receiver.requests) == 1
