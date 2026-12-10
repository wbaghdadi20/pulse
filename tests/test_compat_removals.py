"""The compat job's rule that an operation goes only after its notice ran out
(.github/compat_removals.py)."""

import runpy
from datetime import date
from typing import Any

from tests.test_project_files import ROOT

SCRIPT = runpy.run_path(str(ROOT / ".github" / "compat_removals.py"))
TODAY = date(2027, 6, 2)


def schema(**operations: dict[str, Any]) -> dict[str, Any]:
    return {"paths": {f"/{name}": {"get": op} for name, op in operations.items()}}


def too_early(base: dict[str, Any], head: dict[str, Any]) -> Any:
    return SCRIPT["too_early"](base, head, TODAY)


def test_an_operation_kept_passes():
    assert too_early(schema(old={}), schema(old={})) == []


def test_an_operation_removed_without_notice_fails():
    assert too_early(schema(old={}), schema()) == [
        "GET /old is removed, but the last release did not announce it: "
        "deprecate it with a sunset first"
    ]


def test_an_operation_deprecated_without_a_sunset_cannot_go_yet():
    assert too_early(schema(old={"deprecated": True}), schema()) != []


def test_an_operation_removed_before_its_sunset_fails():
    base = schema(old={"deprecated": True, "x-sunset": "2027-06-03"})

    assert too_early(base, schema()) == [
        "GET /old is removed before its sunset, 2027-06-03"
    ]


def test_an_operation_removed_once_its_sunset_passed_passes():
    for sunset in ("2027-06-01", "2027-06-02"):
        base = schema(old={"deprecated": True, "x-sunset": sunset})

        assert too_early(base, schema()) == []


def test_a_path_parameter_renamed_is_the_same_operation():
    base: dict[str, Any] = {"paths": {"/t/{slug}/monitors/{id}/": {"get": {}}}}
    head: dict[str, Any] = {"paths": {"/t/{slug}/monitors/{monitor_id}/": {"get": {}}}}

    assert too_early(base, head) == []
