"""A rotation beside another rotation, a URL change and a claim, on two real
connections: the first holds its transaction open until the second waits on the
destination's row, then commits (docs/adr/0068)."""

import threading
from datetime import datetime
from typing import Any

import pytest
from django.db import connection, transaction

from core.db import database_clock
from notifications import deliveries, services, strategies, sweep
from notifications.errors import RotationInProgress
from notifications.models import Destination
from notifications.secrets import credentials_of, signing_secrets
from notifications.services import RotationMode
from tests.conftest import create_destination
from tests.monitors.test_timeout_below_interval import wait_until_someone_waits_for_us
from tests.notifications.conftest import secret_of
from tests.notifications.test_delivery_races import actor, inside, pending
from tests.teams.test_team_delete_race import while_the_first_holds

__all__ = ["actor"]

NEW_URL = "https://hooks.example.com/T0/new456"


@pytest.fixture
def hook(committed) -> Destination:
    return create_destination()


def signed_with(hook: Destination) -> list[str]:
    """The secrets a request made now is signed with."""
    hook.refresh_from_db()
    credentials = credentials_of(hook)
    assert credentials is not None
    return signing_secrets(hook, credentials, database_clock())


def test_of_two_planned_rotations_at_once_the_second_is_refused(committed, actor, hook):
    old = secret_of(hook)
    first: list[services.Rotated] = []

    def refused() -> datetime:
        with pytest.raises(RotationInProgress) as refusal:
            services.rotate_secret(actor, hook.pk, RotationMode.PLANNED)
        return refusal.value.until

    until = while_the_first_holds(
        lambda: first.append(
            services.rotate_secret(actor, hook.pk, RotationMode.PLANNED)
        ),
        inside(committed, refused),
    )

    assert until == first[0].previous_valid_until
    assert signed_with(hook) == [first[0].secret, old]


def test_an_immediate_rotation_beside_a_planned_one_leaves_its_secret_alone(
    committed, actor, hook
):
    second = while_the_first_holds(
        lambda: services.rotate_secret(actor, hook.pk, RotationMode.PLANNED),
        inside(
            committed,
            lambda: services.rotate_secret(actor, hook.pk, RotationMode.IMMEDIATE),
        ),
    )

    assert signed_with(hook) == [second.secret]


def test_a_planned_rotation_that_waited_past_the_end_of_the_last_one_begins(
    committed, actor, hook
):
    """The end is judged once the row is held, not when the request came in."""
    begun = services.rotate_secret(actor, hook.pk, RotationMode.PLANNED)
    ended: list[Any] = []

    def rotate() -> None:
        try:
            with committed:
                ended.append(
                    services.rotate_secret(actor, hook.pk, RotationMode.PLANNED)
                )
        except Exception as exc:
            ended.append(exc)
        finally:
            connection.close()

    thread = threading.Thread(target=rotate)
    with transaction.atomic():
        deliveries.destination_for_update(hook.pk)
        thread.start()
        wait_until_someone_waits_for_us()
        Destination.objects.update(previous_secret_valid_until=database_clock())
    thread.join(timeout=10)

    assert not thread.is_alive()
    (second,) = ended
    assert isinstance(second, services.Rotated), repr(second)
    assert signed_with(hook) == [second.secret, begun.secret]


def test_a_planned_rotation_beside_the_end_of_the_last_one_begins(
    committed, actor, hook
):
    begun = services.rotate_secret(actor, hook.pk, RotationMode.PLANNED)

    second = while_the_first_holds(
        lambda: services.end_overlap(actor, hook.pk),
        inside(
            committed,
            lambda: services.rotate_secret(actor, hook.pk, RotationMode.PLANNED),
        ),
    )

    assert signed_with(hook) == [second.secret, begun.secret]


def test_a_planned_rotation_beside_the_sweep_keeps_what_it_wrote(
    committed, actor, hook
):
    begun = services.rotate_secret(actor, hook.pk, RotationMode.PLANNED)
    Destination.objects.update(previous_secret_valid_until=database_clock())

    second = while_the_first_holds(
        lambda: sweep.erase_ended_overlaps(database_clock()),
        inside(
            committed,
            lambda: services.rotate_secret(actor, hook.pk, RotationMode.PLANNED),
        ),
    )

    assert signed_with(hook) == [second.secret, begun.secret]


def test_the_sweep_beside_a_planned_rotation_erases_nothing_of_it(
    committed, actor, hook
):
    begun = services.rotate_secret(actor, hook.pk, RotationMode.PLANNED)
    ended = database_clock()
    Destination.objects.update(previous_secret_valid_until=ended)
    second: list[services.Rotated] = []

    erased = while_the_first_holds(
        lambda: second.append(
            services.rotate_secret(actor, hook.pk, RotationMode.PLANNED)
        ),
        inside(committed, lambda: len(sweep.erase_ended_overlaps(ended))),
        second_waits=False,
    )

    assert erased == 0
    assert sweep.erase_ended_overlaps(database_clock()) == []
    assert signed_with(hook) == [second[0].secret, begun.secret]


def test_two_rotations_run_one_after_the_other(committed, actor, hook):
    first: list[services.Rotated] = []

    second = while_the_first_holds(
        lambda: first.append(
            services.rotate_secret(actor, hook.pk, RotationMode.IMMEDIATE)
        ),
        inside(
            committed,
            lambda: services.rotate_secret(actor, hook.pk, RotationMode.PLANNED),
        ),
    )

    hook.refresh_from_db()
    credentials = credentials_of(hook)
    assert credentials is not None
    assert second.previous_valid_until is not None
    # The second's previous secret is the first's new one, not the one it began with.
    assert signing_secrets(hook, credentials, hook.secret_created_at) == [
        second.secret,
        first[0].secret,
    ]


def test_a_url_change_judged_before_a_rotation_never_brings_the_old_secret_back(
    committed, actor, hook, monkeypatch
):
    """The change opens the credentials to keep the secret, then judges the URL with
    no lock held: a rotation that commits meanwhile has destroyed that secret."""
    judging, rotated = threading.Event(), threading.Event()

    def slow_judge(url: str) -> None:
        judging.set()
        assert rotated.wait(timeout=10)

    monkeypatch.setattr(strategies, "_judged", slow_judge)
    failures: list[BaseException] = []

    def change() -> None:
        try:
            with committed:
                services.change_destination(
                    actor, hook.pk, {"url": NEW_URL}, recent_password=True
                )
        except BaseException as exc:
            failures.append(exc)
        finally:
            connection.close()

    thread = threading.Thread(target=change)
    thread.start()
    assert judging.wait(timeout=10)
    new = services.rotate_secret(actor, hook.pk, RotationMode.IMMEDIATE).secret
    rotated.set()
    thread.join(timeout=10)

    assert not thread.is_alive()
    assert failures == []
    hook.refresh_from_db()
    assert credentials_of(hook) == {"url": NEW_URL, "secret": new}


def test_a_rotation_after_a_url_change_keeps_the_new_url(committed, actor, hook):
    rotated = while_the_first_holds(
        lambda: services.change_destination(
            actor, hook.pk, {"url": NEW_URL}, recent_password=True
        ),
        inside(
            committed,
            lambda: services.rotate_secret(actor, hook.pk, RotationMode.IMMEDIATE),
        ),
    )

    hook.refresh_from_db()
    assert credentials_of(hook) == {"url": NEW_URL, "secret": rotated.secret}


def test_a_claim_after_an_immediate_rotation_commits_signs_with_the_new_secret(
    committed, published, actor, hook
):
    delivery = pending(hook)
    rotated: list[services.Rotated] = []

    claimed: Any = while_the_first_holds(
        lambda: rotated.append(
            services.rotate_secret(actor, hook.pk, RotationMode.IMMEDIATE)
        ),
        inside(committed, lambda: deliveries.claim(committed, delivery.pk)),
    )

    assert isinstance(claimed, deliveries.Claimed)
    assert secret_of(claimed.destination) == rotated[0].secret
    assert claimed.destination.previous_secret_ciphertext is None


def test_the_sweep_never_waits_for_a_claim_to_erase_an_old_secret(
    committed, actor, hook
):
    services.rotate_secret(actor, hook.pk, RotationMode.PLANNED)
    Destination.objects.update(previous_secret_valid_until=database_clock())

    def erase() -> int:
        return len(sweep.erase_ended_overlaps(database_clock()))

    held = while_the_first_holds(
        lambda: deliveries._destination_for_share(hook.pk),
        inside(committed, erase),
        second_waits=False,
    )

    assert held == 0
    assert erase() == 1
