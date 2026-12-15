"""A monitor that alerted through the real path (an incident, its alert, the
notification and its delivery to a destination), deleted and purged: nothing of
its name or URL is left in the delivery tables (docs/adr/0059)."""

import pytest
from django.db import connection
from psycopg import sql

from monitors import alerting, purge, services
from monitors.models import Alert, Incident
from notifications.models import Delivery, DeliveryStatus
from orgs.policy import Actor, SecondFactor
from orgs.purge import Purged
from tests.conftest import create_monitor, default_owner, membership_of
from tests.monitors.test_purge import days_stored, deleted
from tests.notifications import conftest as deliveries
from tests.notifications.conftest import START, due, webhook

pytestmark = pytest.mark.django_db

clock = deliveries.clock
receiver = deliveries.receiver
send = deliveries.send

NAME = "erp-login"
URL = "https://erp.acme.test/login"
TABLES = ("notifications", "deliveries", "delivery_attempts")


def texts_of_delivery_tables() -> str:
    with connection.cursor() as cursor:
        found = []
        for table in TABLES:
            cursor.execute(
                sql.SQL("SELECT coalesce(json_agg(t)::text, '') FROM {} t").format(
                    sql.Identifier(table)
                )
            )
            found.append(cursor.fetchone()[0])
    return "\n".join(found)


def test_a_monitor_that_alerted_leaves_no_name_or_url_after_its_purge(
    acme, receiver, send, clock
):
    monitor = create_monitor(name=NAME, url=URL)
    webhook("general", "hooks.acme.test")
    incident = Incident.objects.create(
        monitor=monitor, cause="timeout", opened_at=START
    )
    assert alerting.queue_alert(incident, Alert.Kind.OPENED) is not None
    send(Delivery.objects.get())
    owner = membership_of(default_owner())
    services.delete_monitor(Actor.of(owner, SecondFactor.PROVEN), monitor)
    closing = Delivery.objects.get(sequence=2)
    due(closing, clock)
    send(closing)
    assert {d.status for d in Delivery.objects.all()} == {DeliveryStatus.SENT}
    assert NAME in texts_of_delivery_tables()

    days_stored()
    deleted(monitor)
    outcome = purge.purge(monitor.pk)

    assert isinstance(outcome, Purged)
    assert outcome.counts["notifications"] == 2
    assert outcome.counts["deliveries"] == 2
    text = texts_of_delivery_tables()
    assert NAME not in text and "erp.acme.test" not in text
