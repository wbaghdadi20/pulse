"""GitHub requires five checks by name (docs/DEVELOPMENT.md, "Continuous integration"):
nothing in ci.yml may fail without one of them failing."""

from types import SimpleNamespace
from typing import Any

import pytest

from tests.conftest import part_of, pytest_collection_modifyitems
from tests.test_release_workflow import ci, needs

REQUIRED = {"ci", "compat", "compose", "backup", "catcher"}


def test_every_job_is_a_required_check_or_one_that_ci_waits_for():
    jobs = ci()["jobs"]

    assert set(jobs) == REQUIRED | needs(jobs["ci"])
    for name, job in jobs.items():
        assert "continue-on-error" not in job, name
        assert not [step for step in job["steps"] if "continue-on-error" in step], name


def test_ci_fails_unless_each_job_it_waits_for_succeeded():
    job = ci()["jobs"]["ci"]
    gate = job["steps"][0]

    # GitHub counts a skipped required check as passed: this one is never skipped.
    assert job["if"] == "always()"
    assert set(gate) == {"name", "env", "run"}
    assert set(gate["env"].values()) == {
        f"${{{{ needs.{name}.result }}}}" for name in needs(job)
    }
    assert gate["run"].splitlines()[-1] == ('test "$CHECKS $TESTS" = "success success"')


def test_ci_runs_every_part_of_the_tests():
    job = ci()["jobs"]["tests"]
    parts = job["strategy"]["matrix"]["part"]
    (command,) = [
        step["run"] for step in job["steps"] if step.get("name") == "Tests (pytest)"
    ]

    assert parts == list(range(1, len(parts) + 1))
    assert command.endswith("--part ${{ matrix.part }}/${{ strategy.job-total }}")


def kept(nodeids: list[str], part: str) -> list[str]:
    items: list[Any] = [SimpleNamespace(nodeid=nodeid) for nodeid in nodeids]
    config: Any = SimpleNamespace(
        getoption=lambda name: part_of(part),
        hook=SimpleNamespace(pytest_deselected=lambda items: None),
    )
    pytest_collection_modifyitems(config, items)
    return [item.nodeid for item in items]


@pytest.mark.parametrize("parts", [1, 2, 3, 7])
def test_each_test_is_in_exactly_one_part(parts):
    nodeids = [f"tests/test_{n % 9}.py::test_{n}" for n in range(300)]

    split = [kept(nodeids, f"{part}/{parts}") for part in range(1, parts + 1)]

    assert sorted(sum(split, [])) == sorted(nodeids)
    assert all(split)


def test_a_test_stays_in_its_part_whatever_its_parameters():
    """An id made from today's date or a random value differs between two runs."""
    cases = [f"tests/test_a.py::test_b[{n}]" for n in range(50)]

    assert sorted(map(len, (kept(cases, "1/2"), kept(cases, "2/2")))) == [0, 50]


@pytest.mark.parametrize("value", ["0/2", "3/2", "1", "a/b"])
def test_a_part_that_does_not_exist_is_refused(value):
    with pytest.raises(ValueError):
        part_of(value)
