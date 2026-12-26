"""When the release drill (.github/compat_smoke.py) counts a target as checked."""

import importlib.util
import itertools
from pathlib import Path
from typing import Any

import pytest

SCRIPT = Path(__file__).resolve().parent.parent / ".github" / "compat_smoke.py"
spec = importlib.util.spec_from_file_location("compat_smoke", SCRIPT)
assert spec and spec.loader
smoke = importlib.util.module_from_spec(spec)
spec.loader.exec_module(smoke)

BEFORE = "2026-12-26T10:00:00+00:00"
AFTER = "2026-12-26T10:00:20+00:00"
STARTED = smoke._seconds("2026-12-26T10:00:10+00:00")


def check(at: str, error_type: str | None = None) -> dict[str, Any]:
    return {"checked_at": at, "ok": error_type is None, "error_type": error_type}


@pytest.fixture
def answers(monkeypatch):
    """The monitor's latest check at each look, the last one repeating; each look is
    three seconds after the one before."""
    clock = itertools.count(step=3)
    monkeypatch.setattr(smoke.time, "monotonic", lambda: next(clock))
    monkeypatch.setattr(smoke.time, "sleep", lambda seconds: None)
    pulse = smoke.Pulse("http://p", "http://api:8000", "seed", "compat-api", {})
    looks: list[dict[str, Any] | None] = []
    seen: list[dict[str, Any] | None] = []

    def call(method: str, path: str) -> Any:
        seen.append(looks[min(len(seen), len(looks) - 1)])
        return {"latest_check": seen[-1]}

    monkeypatch.setattr(pulse, "call", call)
    return pulse, looks, seen


def test_a_check_that_is_up_since_the_phase_began_ends_the_wait(answers):
    pulse, looks, seen = answers
    looks += [None, check(BEFORE), check(AFTER)]

    pulse.wait_for_an_up_check("compat-seed", 1, STARTED)

    assert seen == looks


def test_a_failed_check_is_waited_past(answers):
    """One sent while Pulse was still starting."""
    pulse, looks, seen = answers
    looks += [check(AFTER, "connection_refused"), check(AFTER)]

    pulse.wait_for_an_up_check("compat-seed", 1, STARTED)

    assert seen == looks


@pytest.mark.parametrize(
    ("latest", "last"),
    [
        (check(AFTER, "dns"), "dns"),
        (check(BEFORE), "none"),
        (None, "none"),
    ],
    ids=["a name that does not resolve", "only one from before", "never checked"],
)
def test_without_an_up_check_the_drill_fails_and_says_what_it_saw(
    answers, latest, last
):
    pulse, looks, _ = answers
    looks.append(latest)

    with pytest.raises(smoke.Failed, match=rf"seed: .* monitor 1 .*last: {last}"):
        pulse.wait_for_an_up_check("compat-seed", 1, STARTED)
