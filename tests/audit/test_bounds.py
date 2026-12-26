"""How large one entry and one page may be, whatever a field accepts
(docs/adr/0044)."""

import json

import pytest

from audit.actions import Action
from audit.bounds import KEPT_CHARACTERS, MAX_CHANGES_BYTES
from audit.models import AuditEvent
from audit.recording import SYSTEM, Target, record
from monitors.models import MAX_EXPECTED_CODES
from monitors.services import AUDITED_FIELDS

from .conftest import as_

pytestmark = pytest.mark.django_db

CUT = KEPT_CHARACTERS * "x" + "…"


def recorded(before, after):
    record(SYSTEM, Action.MONITOR_UPDATED, Target("monitor", 3), before, after)
    return AuditEvent.objects.get().changes


def size(value) -> int:
    return len(json.dumps(value, ensure_ascii=False).encode())


def test_a_value_too_long_to_keep_is_cut_and_says_so(membership):
    changes = recorded(
        {"cause": "short", "name": "ERP"}, {"cause": "x" * 1_000_000, "name": "CRM"}
    )

    assert changes == {
        "cause": {"before": "short", "after": CUT, "shortened": True},
        "name": {"before": "ERP", "after": "CRM"},
    }


def test_an_object_too_long_to_keep_is_cut_as_text(membership):
    changes = recorded({"assertions": None}, {"assertions": {"status": "x" * 40_000}})

    kept = changes["assertions"]
    assert (kept["before"], kept["shortened"]) == (None, True)
    assert kept["after"].startswith('{"status": "xxx')
    assert len(kept["after"]) == KEPT_CHARACTERS + 1


def test_only_the_largest_values_are_cut(membership):
    half = "y" * (MAX_CHANGES_BYTES // 2)

    changes = recorded({}, {"cause": half, "name": "x" * MAX_CHANGES_BYTES})

    assert changes["cause"] == {"after": half}
    assert changes["name"] == {"after": CUT, "shortened": True}


@pytest.mark.parametrize("filler", ["x", "é", "🔥", '"', "\\", "\x01"])
def test_no_entry_is_larger_than_the_bound(membership, filler):
    huge = filler * 100_000

    changes = recorded(
        dict.fromkeys(AUDITED_FIELDS, huge), dict.fromkeys(AUDITED_FIELDS, [huge])
    )

    assert size(changes) <= MAX_CHANGES_BYTES


def test_a_monitor_filled_to_its_limits_is_kept_whole(membership):
    """2,048 bytes are the most `assertions` may take."""
    codes = [100 + n for n in range(MAX_EXPECTED_CODES)]

    def filled(emoji: str, letter: str) -> dict[str, object]:
        return {
            "name": emoji * 100,
            "url": "https://" + letter * 2040,
            "assertions": {f"key{n:02}": letter * 90 for n in range(20)},
        }

    changes = recorded(
        filled("🔥", "a") | {"codes": codes}, filled("🚀", "b") | {"codes": codes[1:]}
    )

    assert not any("shortened" in change for change in changes.values())
    assert size(changes) <= 0.75 * MAX_CHANGES_BYTES


def test_a_page_never_loads_a_large_entry_that_was_stored_all_the_same(membership):
    """One written around record(), or before the bound."""
    AuditEvent.objects.create(
        actor_email="system",
        actor_role="system",
        action=Action.MONITOR_UPDATED,
        target_type="monitor",
        target_id=3,
        changes={
            "assertions": {"before": None, "after": {"status": "x" * 1_000_000}},
            "name": {"before": "ERP", "after": "CRM"},
        },
    )

    answer = as_(membership).get("/audit/")

    (entry,) = answer.json()["results"]
    assert entry["changes"] == {
        "assertions": {"shortened": True},
        "name": {"shortened": True},
    }
