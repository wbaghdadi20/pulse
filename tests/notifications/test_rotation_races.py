"""A rotation beside another rotation, a URL change and a claim, on two real
connections: the first holds its transaction open until the second waits on the
destination's row, then commits (docs/adr/0068)."""

import threading
from typing import Any

import pytest
from django.db import connection

from core.db import database_clock
from notifications import deliveries, services, strategies, sweep
from notifications.models import Destination
from notifications.secrets import credentials_of, signing_secrets
from notifications.services import RotationMode
from tests.conftest import create_destination
from tests.notifications.conftest import secret_of
from tests.notifications.test_delivery_races import actor, inside, pending
from tests.teams.test_team_delete_race import while_the_first_holds

__all__ = ["actor"]

NEW_URL = "https://hooks.example.com/T0/new456"


@pytest.fixture
def hook(committed) -> Destination:
    return create_destination()


def test_two_immediate_rotations_run_one_after_the_other(committed, actor, hook):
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
