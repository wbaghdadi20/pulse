"""Replacing a webhook's secret (docs/adr/0068): planned, with a day of two
signatures, and immediate, for a leak. Two connections at once:
test_rotation_races.py."""

import logging
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import pytest
from cryptography.fernet import Fernet
from django.db import IntegrityError, transaction
from django.db.models import F

from accounts.models import User
from audit.models import AuditEvent
from core.system_checks import MAX_DELIVERY_RETRY_MINUTES
from notifications import deliveries, ping, purge, services, sweep
from notifications.errors import CredentialsUnreadable
from notifications.models import Delivery, DeliveryStatus, Destination, Reason
from notifications.secrets import SECRET_PREFIX
from notifications.services import RotationMode
from orgs.models import Membership
from orgs.policy import Actor, SecondFactor
from orgs.purge import Purged
from tests.conftest import TenantClient, create_destination, membership_of
from tests.notifications.conftest import (
    START,
    due,
    notify,
    secret_of,
    verifies,
    webhook,
)
from tests.notifications.test_destinations import (
    REAUTH_REQUIRED,
    SLACK_URL,
    client_of,
    create,
    person,
)

pytestmark = pytest.mark.django_db

HOST = "hooks.acme.test"
DAY = timedelta(hours=24)


@pytest.fixture
def hook(acme) -> Destination:
    return webhook("On-call", HOST)


@pytest.fixture
def actor(acme) -> Actor:
    admin = User.objects.create_user("rotator@example.com")
    return Actor.of(
        membership_of(admin, role=Membership.Role.ADMIN), SecondFactor.PROVEN
    )


@pytest.fixture
def admin(acme) -> TenantClient:
    return client_of(person("admin@example.com"))


def rotate(client: TenantClient, pk: int, **body: Any):
    return client.post(f"/destinations/{pk}/rotate/", body, format="json")


def signatures(request: httpx.Request) -> int:
    return len(request.headers["X-Pulse-Signature"].split(","))


def only_with(secret: str) -> Any:
    """A receiver that holds this secret alone, as an inbox of the catcher."""

    def answer(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200 if verifies(request, secret) else 401)

    return answer


def sent_to(hook, receiver, send, key: str) -> httpx.Request:
    delivery = notify([hook], dedup_key=key).deliveries.get()
    send(delivery)
    request: httpx.Request = receiver.to(HOST)[-1]
    return request


# --- the answer ----------------------------------------------------------------------


def test_a_planned_rotation_answers_the_new_secret_and_when_the_old_one_ends(
    admin, hook, clock
):
    old = secret_of(hook)

    answer = rotate(admin, hook.pk, mode="planned")

    assert answer.status_code == 200
    assert answer["Cache-Control"] == "no-store"
    hook.refresh_from_db()
    assert answer.json() == {
        "secret": secret_of(hook),
        "previous_valid_until": "2026-12-15T10:00:00Z",
    }
    assert secret_of(hook).startswith(SECRET_PREFIX) and secret_of(hook) != old
    assert hook.secret_created_at == START


def test_an_immediate_rotation_keeps_nothing_of_the_old_secret(admin, hook, clock):
    rotate(admin, hook.pk, mode="planned")

    answer = rotate(admin, hook.pk, mode="immediate")

    hook.refresh_from_db()
    assert answer.json() == {"secret": secret_of(hook), "previous_valid_until": None}
    assert hook.previous_secret_ciphertext is None
    assert hook.previous_key_id == ""
    assert hook.previous_secret_valid_until is None


def test_the_url_and_the_routes_id_stay(admin, hook):
    rotate(admin, hook.pk, mode="immediate")

    before, after = hook, Destination.objects.get()
    assert after.pk == before.pk and after.config == before.config
    assert deliveries.opened_credentials(after) == {
        "url": f"https://{HOST}/hook/t0ken?key=s3cret",
        "secret": secret_of(after),
    }


@pytest.mark.parametrize(
    ("body", "refusal"),
    [
        ({}, {"mode": ["This field is required."]}),
        ({"mode": "forced"}, {"mode": ['"forced" is not a valid choice.']}),
    ],
)
def test_another_mode_is_refused(admin, hook, body, refusal):
    answer = rotate(admin, hook.pk, **body)

    assert (answer.status_code, answer.json()) == (400, refusal)


@pytest.mark.parametrize(
    "fields",
    [
        {"type": "slack", "url": SLACK_URL},
        {"type": "email", "to": "oncall@acme.test"},
    ],
)
def test_slack_and_email_have_no_secret_to_rotate(admin, mail_on, fields):
    made = create(admin, **fields).json()

    answer = rotate(admin, made["id"], mode="immediate")

    assert answer.status_code == 400
    assert answer.json() == {
        "type": [
            "A Slack or email destination has no secret to rotate; "
            "change its URL instead."
        ]
    }


def test_a_deleted_destination_is_not_found(admin):
    gone = create_destination(deleted=True)

    assert rotate(admin, gone.pk, mode="planned").status_code == 404


def test_another_organizations_destination_is_not_found(admin, globex):
    with globex:
        theirs = create_destination("Theirs")
        secret = secret_of(theirs)

    # Ids are per schema: acme has none with this one.
    assert rotate(admin, theirs.pk, mode="immediate").status_code == 404
    with globex:
        assert secret_of(Destination.objects.get()) == secret


def test_it_needs_a_recent_password_before_the_lookup(admin, hook):
    stale = client_of(person("stale@example.com"), minutes_since_login=10)
    secret = secret_of(hook)

    for pk in (hook.pk, 999_999):
        answer = rotate(stale, pk, mode="planned")
        assert (answer.status_code, answer.json()) == (403, REAUTH_REQUIRED)

    hook.refresh_from_db()
    assert secret_of(hook) == secret


def test_an_inactive_destination_rotates_and_stays_inactive(admin, hook):
    Destination.objects.update(status="inactive")

    assert rotate(admin, hook.pk, mode="immediate").status_code == 200
    hook.refresh_from_db()
    assert hook.status == "inactive"


def test_one_no_key_opens_is_a_409_and_changes_nothing(admin, hook, settings):
    other = Destination.objects.get(pk=hook.pk)
    sealed_with = settings.PULSE_SECRETS_KEY
    settings.PULSE_SECRETS_KEY = Fernet.generate_key().decode()
    settings.PULSE_SECRETS_KEY_PREVIOUS = ""
    try:
        # The admin's second factor was sealed with the first key: act as a service.
        with pytest.raises(CredentialsUnreadable):
            services.rotate_secret(
                Actor.of(person("late@example.com"), SecondFactor.PROVEN),
                hook.pk,
                RotationMode.IMMEDIATE,
            )
    finally:
        settings.PULSE_SECRETS_KEY = sealed_with

    hook.refresh_from_db()
    assert secret_of(hook) == secret_of(other)


# --- signing -------------------------------------------------------------------------


def test_during_the_overlap_a_receiver_with_either_secret_takes_the_alert(
    hook, actor, receiver, clock, send
):
    old = secret_of(hook)
    new = services.rotate_secret(actor, hook.pk, RotationMode.PLANNED).secret

    request = sent_to(hook, receiver, send, "report:1")

    assert signatures(request) == 2
    assert verifies(request, old) and verifies(request, new)
    assert request.headers["X-Pulse-Signature"].count("v1=") == 2


def test_a_planned_rotation_never_has_an_alert_refused(
    hook, actor, receiver, clock, send
):
    """The receiver switches at any time of the day; every alert is taken at once."""
    old = secret_of(hook)
    new = services.rotate_secret(actor, hook.pk, RotationMode.PLANNED).secret

    for hours, installed in ((0, old), (11, old), (12, new), (24, new), (30, new)):
        clock.to(START + timedelta(hours=hours))
        receiver.answer(HOST, only_with(installed))
        delivery = notify(
            [hook], dedup_key=f"report:{hours}", occurred_at=clock.now
        ).deliveries.get()
        send(delivery)
        assert (delivery.status, delivery.attempts) == (DeliveryStatus.SENT, 1)


@pytest.mark.parametrize(
    ("after", "count"), [(DAY - timedelta(seconds=1), 2), (DAY, 1)]
)
def test_the_old_secret_stops_signing_at_its_end_though_no_sweep_ran(
    hook, actor, receiver, clock, send, after, count
):
    old = secret_of(hook)
    services.rotate_secret(actor, hook.pk, RotationMode.PLANNED)
    clock.to(START + after)

    delivery = notify([hook], occurred_at=clock.now).deliveries.get()
    send(delivery)

    (request,) = receiver.to(HOST)
    assert signatures(request) == count
    assert verifies(request, old) is (count == 2)
    hook.refresh_from_db()
    assert hook.previous_secret_ciphertext is not None


def test_retries_under_way_at_a_rotation_end_within_the_overlap_at_any_setting():
    longest = timedelta(minutes=MAX_DELIVERY_RETRY_MINUTES) + deliveries.MAX_RETRY_AFTER

    assert longest < services.OVERLAP


def test_a_delivery_from_before_the_rotation_sent_after_the_overlap_verifies(
    hook, actor, receiver, clock, send
):
    delivery = notify([hook]).deliveries.get()
    new = services.rotate_secret(actor, hook.pk, RotationMode.PLANNED).secret
    receiver.answer(HOST, only_with(new))
    clock.advance(hours=47)

    send(delivery)

    assert delivery.status == DeliveryStatus.SENT
    assert signatures(receiver.to(HOST)[0]) == 1


def test_rotating_twice_in_an_overlap_destroys_the_oldest(
    hook, actor, receiver, clock, send
):
    first = secret_of(hook)
    second = services.rotate_secret(actor, hook.pk, RotationMode.PLANNED).secret
    clock.advance(hours=1)
    rotated = services.rotate_secret(actor, hook.pk, RotationMode.PLANNED)

    request = sent_to(hook, receiver, send, "report:1")

    assert rotated.previous_valid_until == START + timedelta(hours=25)
    assert signatures(request) == 2
    assert [verifies(request, s) for s in (first, second, rotated.secret)] == [
        False,
        True,
        True,
    ]


def test_a_previous_secret_no_key_opens_is_left_out_and_the_alert_goes(
    hook, actor, receiver, clock, send, caplog
):
    services.rotate_secret(actor, hook.pk, RotationMode.PLANNED)
    Destination.objects.update(
        previous_secret_ciphertext=Fernet(Fernet.generate_key()).encrypt(b"whsec_old")
    )
    hook.refresh_from_db()

    request = sent_to(hook, receiver, send, "report:1")

    assert signatures(request) == 1 and verifies(request, secret_of(hook))
    (line,) = [
        r for r in caplog.records if "previous_secret_unreadable" in r.getMessage()
    ]
    assert line.levelno == logging.ERROR
    assert line.destination_id == hook.pk


# --- a leak --------------------------------------------------------------------------


def test_after_an_immediate_rotation_a_refused_alert_is_sent_once_the_receiver_switches(
    hook, actor, receiver, clock, send
):
    old = secret_of(hook)
    receiver.answer(HOST, only_with(old))
    delivery = notify([hook]).deliveries.get()
    new = services.rotate_secret(actor, hook.pk, RotationMode.IMMEDIATE).secret

    send(delivery)
    assert (delivery.status, delivery.last_status_code) == (DeliveryStatus.PENDING, 401)
    receiver.answer(HOST, only_with(new))
    due(delivery, clock)
    send(delivery)

    assert delivery.status == DeliveryStatus.SENT
    assert not any(verifies(request, old) for request in receiver.to(HOST))
    assert list(
        delivery.attempt_rows.order_by("number").values_list("number", "status_code")
    ) == [(1, 401), (2, 200)]


def test_a_receiver_not_switched_in_the_window_fails_and_a_retry_by_hand_sends_it(
    admin, hook, actor, receiver, clock, send
):
    receiver.answer(HOST, only_with(secret_of(hook)))
    delivery = notify([hook]).deliveries.get()
    new = services.rotate_secret(actor, hook.pk, RotationMode.IMMEDIATE).secret

    send(delivery)
    while delivery.status == DeliveryStatus.PENDING:
        due(delivery, clock)
        send(delivery)
    assert clock.now <= START + timedelta(minutes=31)
    assert (delivery.status, delivery.reason) == (
        DeliveryStatus.FAILED,
        Reason.RECEIVER_AUTH_REFUSED,
    )

    receiver.answer(HOST, only_with(new))
    assert admin.post(f"/deliveries/{delivery.pk}/retry/").status_code == 202
    send(delivery)
    assert delivery.status == DeliveryStatus.SENT


def signed_with_destroyed(caplog) -> list[logging.LogRecord]:
    return [
        r for r in caplog.records if r.getMessage().startswith("signed_with_destroyed")
    ]


@pytest.mark.parametrize(
    ("modes", "logged"),
    [
        (["immediate"], 1),
        (["planned"], 0),
        (["planned", "planned"], 1),
        (["planned", "immediate"], 1),
    ],
)
def test_an_attempt_in_flight_with_a_secret_destroyed_since_is_recorded_and_logged(
    acme, hook, actor, receiver, clock, caplog, modes, logged
):
    caplog.set_level(logging.INFO)
    delivery: Delivery = notify([hook]).deliveries.get()
    old = secret_of(hook)
    claimed = deliveries.claim(acme, delivery.pk)
    assert isinstance(claimed, deliveries.Claimed)
    for mode in modes:
        services.rotate_secret(actor, hook.pk, RotationMode(mode))

    tried = deliveries.attempt(claimed)
    assert tried is not None
    assert deliveries.record(claimed, *tried) == DeliveryStatus.SENT

    assert verifies(receiver.to(HOST)[0], old)
    lines = signed_with_destroyed(caplog)
    assert len(lines) == logged
    if logged:
        assert lines[0].levelno == logging.WARNING
        said = vars(lines[0])
        assert (said["destination_id"], said["delivery"]) == (hook.pk, delivery.pk)


def test_a_test_in_flight_with_a_destroyed_secret_is_logged_too(
    acme, hook, actor, receiver, caplog
):
    old = secret_of(hook)

    def rotated_meanwhile(request: httpx.Request) -> httpx.Response:
        services.rotate_secret(actor, hook.pk, RotationMode.IMMEDIATE)
        return httpx.Response(200 if verifies(request, old) else 401)

    receiver.answer(HOST, rotated_meanwhile)
    ping_id = uuid.uuid4()

    ping.run_ping(acme, hook.pk, ping_id)

    hook.refresh_from_db()
    assert hook.last_ping_status_code == 200
    (line,) = signed_with_destroyed(caplog)
    assert vars(line)["ping_id"] == str(ping_id)


# --- the sweep -----------------------------------------------------------------------


def test_the_sweep_erases_an_old_secret_past_its_end_and_only_then(
    hook, actor, clock, published, caplog
):
    caplog.set_level(logging.INFO)
    new = services.rotate_secret(actor, hook.pk, RotationMode.PLANNED).secret
    clock.advance(hours=23, minutes=59)
    sweep.sweep()
    hook.refresh_from_db()
    assert hook.previous_secret_ciphertext is not None

    clock.advance(minutes=1)
    sweep.sweep()

    hook.refresh_from_db()
    assert (
        hook.previous_secret_ciphertext,
        hook.previous_key_id,
        hook.previous_secret_valid_until,
    ) == (None, "", None)
    assert secret_of(hook) == new
    (line,) = [r for r in caplog.records if "secret_overlap_ended" in r.getMessage()]
    assert line.destination_ids == [hook.pk]


def test_the_sweep_erases_the_old_secret_of_a_deleted_destination_too(
    hook, actor, clock, published
):
    services.rotate_secret(actor, hook.pk, RotationMode.PLANNED)
    services.delete_destination(actor, hook.pk)
    clock.advance(hours=24)

    sweep.sweep()

    hook.refresh_from_db()
    assert hook.previous_secret_ciphertext is None


def test_a_purge_in_an_overlap_leaves_neither_secret(hook, actor, published):
    delivery = notify([hook]).deliveries.get()
    services.rotate_secret(actor, hook.pk, RotationMode.PLANNED)
    services.delete_destination(actor, hook.pk)
    Destination.objects.update(purge_after=F("deleted_at"))

    assert isinstance(purge.purge(hook.pk), Purged)

    hook.refresh_from_db()
    assert delivery.destination_id == hook.pk and hook.purged_at is not None
    assert hook.credentials_ciphertext is None
    assert hook.previous_secret_ciphertext is None


# --- what is written -----------------------------------------------------------------


@pytest.mark.parametrize(
    ("mode", "until"),
    [("planned", "2026-12-15T10:00:00Z"), ("immediate", None)],
)
def test_a_rotation_writes_one_entry_with_its_mode_and_no_secret(
    hook, actor, clock, mode, until
):
    services.rotate_secret(actor, hook.pk, RotationMode(mode))

    (entry,) = AuditEvent.objects.filter(target_type="destination")
    assert entry.action == "destination.rotated"
    assert entry.changes == {
        "mode": {"after": mode},
        "previous_valid_until": {"after": until},
    }


def test_a_refused_rotation_writes_no_entry(admin):
    slack = create(admin, type="slack", url=SLACK_URL).json()
    AuditEvent.objects.all().delete()

    assert rotate(admin, slack["id"], mode="planned").status_code == 400

    assert AuditEvent.objects.count() == 0


def test_no_later_answer_log_line_or_entry_holds_a_secret(admin, hook, caplog):
    caplog.set_level(logging.DEBUG)
    secrets = [secret_of(hook)]
    for mode in ("planned", "planned", "immediate"):
        secrets.append(rotate(admin, hook.pk, mode=mode).json()["secret"])

    shown = [
        admin.get(f"/destinations/{hook.pk}/").content.decode(),
        admin.get("/destinations/").content.decode(),
        rotate(admin, hook.pk, mode="forced").content.decode(),
        *(str(entry.changes) for entry in AuditEvent.objects.all()),
        *(f"{r.getMessage()} {vars(r)}" for r in caplog.records),
    ]

    assert len(set(secrets)) == 4
    assert [s for s in secrets if any(s in text for text in shown)] == []


# --- the rule in the database --------------------------------------------------------


@pytest.mark.parametrize(
    "missing",
    [
        {"previous_secret_ciphertext": None},
        {"previous_key_id": ""},
        {"previous_secret_valid_until": None},
        {"type": "slack"},
    ],
)
def test_a_previous_secret_is_whole_and_a_webhooks(hook, missing):
    whole = {
        "previous_secret_ciphertext": b"token",
        "previous_key_id": "0a1b2c3d",
        "previous_secret_valid_until": datetime(2026, 12, 15, tzinfo=UTC),
    }
    Destination.objects.update(**whole)

    with pytest.raises(IntegrityError, match="ck_destination_previous_secret"):
        with transaction.atomic():
            Destination.objects.update(**(whole | missing))
