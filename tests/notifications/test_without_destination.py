"""without_destination: the organizations whose alerts reach nobody, for the operator
(docs/adr/0054). And the make target that runs it."""

import re
from io import StringIO
from pathlib import Path

import pytest
from django.core.management import CommandError, call_command
from django.db import ProgrammingError

from notifications import services
from notifications.models import Destination, DestinationStatus
from orgs.tenancy import current_schema
from tests.conftest import create_destination, mark_deleted

pytestmark = [pytest.mark.django_db, pytest.mark.starts_in_public]

ROOT = Path(__file__).resolve().parents[2]


def listed() -> list[str]:
    out = StringIO()
    call_command("without_destination", stdout=out)
    return out.getvalue().splitlines()


def test_each_organization_whose_alerts_reach_nobody_is_listed(acme, globex):
    with globex:
        create_destination("On-call")

    assert listed() == [
        f"acme {acme.public_id}: no destination",
        "1 of 2 organizations have no active destination",
    ]


def test_inactive_destinations_are_counted_and_deleted_ones_are_not(acme, globex):
    with acme:
        for name in ("Alice's phone", "Ops"):
            create_destination(name, url="https://hooks.acme.test/T0/abc")
        Destination.objects.update(status=DestinationStatus.INACTIVE)
        create_destination("gone", deleted=True)
    with globex:
        create_destination("gone", deleted=True)

    lines = listed()

    assert lines == [
        f"acme {acme.public_id}: 2 inactive",
        f"globex {globex.public_id}: no destination",
        "2 of 2 organizations have no active destination",
    ]


def test_nothing_is_listed_when_every_organization_has_one(acme, globex):
    for org in (acme, globex):
        with org:
            create_destination("On-call")

    assert listed() == ["0 of 2 organizations have no active destination"]


def test_a_deleted_organization_is_left_out(acme, globex):
    with acme:
        create_destination("On-call")
    mark_deleted(globex)

    assert listed() == ["0 of 1 organizations have no active destination"]


def test_one_that_cannot_be_read_is_named_and_the_others_are_listed(
    acme, globex, monkeypatch
):
    readable = services.has_active_destination

    def broken_in_acme() -> bool:
        if current_schema() == acme.schema_name:
            raise ProgrammingError('relation "destinations" does not exist')
        return readable()

    monkeypatch.setattr(services, "has_active_destination", broken_in_acme)
    out = StringIO()

    with pytest.raises(CommandError) as failed:
        call_command("without_destination", stdout=out)

    assert out.getvalue().splitlines() == [
        f"globex {globex.public_id}: no destination",
        f"acme {acme.public_id}: could not be read",
        "1 of 2 organizations have no active destination, 1 could not be read",
    ]
    assert str(failed.value).startswith("The list is incomplete")
    assert failed.value.returncode == 1


def test_the_make_target_runs_it():
    makefile = (ROOT / "Makefile").read_text()
    (recipe,) = re.findall(
        r"^without-destination:.*\n((?:\t.*\n)+)", makefile, re.MULTILINE
    )
    assert "exec api python manage.py without_destination" in recipe
