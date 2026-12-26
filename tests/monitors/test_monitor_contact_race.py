"""Two changes of one monitor's contact at once, on two connections. Each locks the
monitor's row first, so the second waits and then reads the contact the first
wrote: the previous contact it logs is the one it replaced. The rows are committed
for the other connection to see them, so there is no test transaction: the
fixtures clean up."""

import logging
from collections.abc import Iterator
from dataclasses import dataclass

import pytest

from accounts.models import User
from monitors import services
from monitors.models import Monitor
from orgs.models import Membership
from orgs.policy import Actor, SecondFactor
from tests.conftest import (
    client_for,
    contact_problems,
    create_monitor,
    delete_with_events,
    membership_of,
)
from tests.teams.test_team_delete_race import while_the_first_holds

EMAILS = {
    "owner": "race-owner@example.com",
    "dan": "race-dan@example.com",
    "carol": "race-carol@example.com",
}


@dataclass(frozen=True)
class People:
    owner: Membership
    dan: Membership
    carol: Membership
    monitor: Monitor


@pytest.fixture
def at_once(committed) -> Iterator[People]:
    users = {name: User.objects.create_user(email) for name, email in EMAILS.items()}
    try:
        owner = membership_of(users["owner"], role=Membership.Role.OWNER)
        yield People(
            owner,
            membership_of(users["dan"], role=Membership.Role.MEMBER),
            membership_of(users["carol"], role=Membership.Role.MEMBER),
            create_monitor(owner, name="erp-login"),
        )
        assert contact_problems() == []
    finally:
        Monitor.objects.all().delete()
        Membership.objects.filter(user__in=users.values()).delete()
        for user in users.values():
            delete_with_events(user)


def test_the_second_change_replaces_the_first_and_logs_it_as_previous(at_once, caplog):
    caplog.set_level(logging.INFO, logger="monitors.services")
    owner, monitor = at_once.owner, at_once.monitor
    assert owner.user

    def first() -> None:
        services.set_contact(
            Actor.of(owner, SecondFactor.PROVEN), monitor, contact_id=at_once.dan.pk
        )

    def second():
        return client_for(owner.user).put(
            f"/monitors/{monitor.pk}/contact/",
            {"contact_id": at_once.carol.pk},
            format="json",
        )

    assert while_the_first_holds(first, second).status_code == 200

    changes = [
        (r.previous_contact_id, r.contact_id)
        for r in caplog.records
        if r.name == "monitors.services"
    ]
    assert changes == [(owner.pk, at_once.dan.pk), (at_once.dan.pk, at_once.carol.pk)]
    assert Monitor.objects.get(pk=monitor.pk).contact_id == at_once.carol.pk
