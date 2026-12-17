"""An operator's hold on a slug (ticket 48, docs/adr/0059): hold_slug sets it on the
row that has the slug, whatever its state, so that the release never takes it;
slug_holds lists the slugs held. And the make targets that run them."""

import logging
import re
from io import StringIO
from pathlib import Path

import pytest
from django.core.management import CommandError, call_command
from django.db import connection
from django.test.utils import CaptureQueriesContext

from orgs.models import OperatorEvent, Organization
from orgs.operator_log import OperatorAction
from orgs.slug_holds import HELD_FOR_EVER
from tests.conftest import mark_deleted, mark_purged

pytestmark = [pytest.mark.django_db, pytest.mark.starts_in_public]

ROOT = Path(__file__).resolve().parents[2]
REASON = "impersonation report 2026-12"
STATES = {"active": lambda org: org, "deleted": mark_deleted, "purged": mark_purged}


def run(*args: str) -> list[str]:
    out = StringIO()
    call_command(*args, stdout=out)
    return out.getvalue().splitlines()


def hold(slug: str = "acme", reason: str = REASON) -> list[str]:
    return run(
        "hold_slug",
        slug,
        "--reason",
        reason,
        "--operator",
        "Ops Dan",
        "--ran-by",
        "dan",
    )


def holds_recorded() -> list[OperatorEvent]:
    return list(OperatorEvent.objects.filter(action=OperatorAction.SLUG_HELD))


def rows() -> list[tuple[object, ...]]:
    return list(Organization.objects.order_by("pk").values_list())


# --- hold_slug ----------------------------------------------------------------------


@pytest.mark.parametrize("state", STATES)
def test_a_slug_is_held_for_ever_in_any_state(acme, state, caplog):
    STATES[state](acme)
    caplog.set_level(logging.INFO, logger="orgs.slug_holds")

    lines = hold()

    acme.refresh_from_db()
    assert acme.slug_held_until == HELD_FOR_EVER
    assert lines == [f"acme ({acme.public_id}) is held for ever."]
    (record,) = [r for r in caplog.records if r.name == "orgs.slug_holds"]
    assert record.levelno == logging.INFO
    assert record.getMessage() == (
        f"slug acme of organization {acme.public_id} held for ever: {REASON}"
    )


def test_the_hold_is_written_to_the_operator_log(acme):
    hold()

    (event,) = holds_recorded()
    assert (event.actor, event.ran_by, event.organization_id) == (
        "Ops Dan",
        "dan",
        acme.pk,
    )
    assert event.organization_slug == "acme"
    assert event.changes == {"reason": REASON, "slug_held_until_before": None}


def test_the_hold_of_a_purged_organization_replaces_its_end(acme):
    held_until = mark_purged(acme).slug_held_until
    assert held_until is not None

    hold()

    (event,) = holds_recorded()
    assert event.changes["slug_held_until_before"] == held_until.isoformat()
    acme.refresh_from_db()
    assert acme.slug_held_until == HELD_FOR_EVER


def test_the_hold_locks_the_row_without_holding_back_its_people(acme):
    """FOR NO KEY UPDATE: a membership or invite inserted meanwhile, whose foreign key
    reads the row, need not wait."""
    with CaptureQueriesContext(connection) as queries:
        hold()

    (locking,) = [
        q["sql"]
        for q in queries.captured_queries
        if '"organizations"' in q["sql"] and " FOR " in q["sql"]
    ]
    assert locking.endswith("FOR NO KEY UPDATE")


def test_holding_it_again_changes_nothing_more(acme):
    hold()
    before = rows()

    lines = hold(reason="asked twice")

    assert lines == [f"acme ({acme.public_id}) is held for ever already."]
    assert rows() == before
    assert len(holds_recorded()) == 1


def test_other_organizations_are_left_alone(acme, globex):
    hold()

    globex.refresh_from_db()
    assert globex.slug_held_until is None


@pytest.mark.parametrize(
    ("slug", "message"),
    [
        ("nosuch", "No organization nosuch."),
        ("admin", "This slug is reserved."),
        ("public", "This slug is reserved."),
        ("Not A Slug", "Lowercase letters, digits and single hyphens"),
    ],
    ids=["unknown", "reserved", "public", "malformed"],
)
def test_an_unknown_or_reserved_slug_is_refused_and_nothing_changes(
    acme, slug, message
):
    before = rows()

    with pytest.raises(CommandError, match=re.escape(message)):
        hold(slug)

    assert rows() == before
    assert holds_recorded() == []


def test_a_released_slug_is_no_organization_s(acme):
    mark_purged(acme, released=True)

    with pytest.raises(CommandError, match=re.escape("No organization acme.")):
        hold()

    assert holds_recorded() == []


@pytest.mark.parametrize("reason", ["", "   ", "two\nlines", "x" * 101])
def test_the_reason_is_one_line_of_text(acme, reason):
    with pytest.raises(CommandError, match="--reason"):
        hold(reason=reason)

    acme.refresh_from_db()
    assert acme.slug_held_until is None


# --- slug_holds ---------------------------------------------------------------------


def test_slug_holds_lists_each_held_slug_with_its_state(acme, globex):
    hold("acme")
    globex = mark_purged(globex)
    until = globex.slug_held_until.strftime("%Y-%m-%d %H:%M")
    before = rows()

    lines = run("slug_holds")

    assert lines == [
        f"acme {acme.public_id} active for ever",
        f"globex {globex.public_id} purged until {until} UTC",
    ]
    assert rows() == before


def test_slug_holds_names_a_deleted_organization_and_leaves_out_released_ones(
    acme, globex
):
    hold("acme")
    mark_deleted(acme)
    mark_purged(globex, released=True)

    assert run("slug_holds") == [f"acme {acme.public_id} deleted for ever"]


def test_slug_holds_says_when_none_is_held(acme):
    assert run("slug_holds") == ["No slug is held."]


# --- make -------------------------------------------------------------------------


def recipe(target: str) -> str:
    makefile = (ROOT / "Makefile").read_text()
    (lines,) = re.findall(rf"^{target}:.*\n((?:\t.*\n)+)", makefile, re.M)
    return str(lines)


def test_the_make_targets_run_the_commands_with_values_typed_here():
    held = recipe("hold-slug")
    for name in ("SLUG", "REASON"):
        assert f"$(call typed_here,{name})" in held
    assert "$(OPERATOR_ENV)" in held
    assert "python manage.py hold_slug $(call quote,$(SLUG))" in held
    assert "--reason $(call quote,$(REASON))" in held
    assert "python manage.py slug_holds" in recipe("slug-holds")
