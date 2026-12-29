"""The compat job's rules on notice: from 1.0.0 on an operation goes only after its own
ran out, before that a sunset once given is kept, and a field's or a parameter's sunset
is at least 90 days ahead (.github/compat_removals.py)."""

import runpy
from datetime import date
from typing import Any

import pytest
import yaml

from tests.test_project_files import ROOT

SCRIPT = runpy.run_path(str(ROOT / ".github" / "compat_removals.py"))
TODAY = date(2027, 6, 2)


BETA = ("0.3.0", "0.99.0")
STABLE = ("1.0.0", "1.0.1", "2.0.0", "10.0.0")


def schema(version: str = "1.0.0", **operations: dict[str, Any]) -> dict[str, Any]:
    return {
        "info": {"version": version},
        "paths": {f"/{name}": {"get": op} for name, op in operations.items()},
    }


def too_early(base: dict[str, Any], head: dict[str, Any]) -> Any:
    return SCRIPT["too_early"](base, head, TODAY)


def test_an_operation_kept_passes():
    assert too_early(schema(old={}), schema(old={})) == []


@pytest.mark.parametrize("version", STABLE)
def test_from_1_0_an_operation_removed_without_notice_fails(version):
    assert too_early(schema("0.9.0", old={}), schema(version)) == [
        "GET /old is removed, but the last release did not announce it: "
        "deprecate it with a sunset first"
    ]


@pytest.mark.parametrize("version", STABLE)
def test_from_1_0_an_operation_deprecated_without_a_sunset_cannot_go_yet(version):
    assert too_early(schema(old={"deprecated": True}), schema(version)) != []


@pytest.mark.parametrize("version", BETA)
@pytest.mark.parametrize("operation", [{}, {"deprecated": True}])
def test_before_1_0_an_operation_without_a_sunset_may_go(operation, version):
    assert too_early(schema("0.3.0", old=operation), schema(version)) == []


@pytest.mark.parametrize("version", BETA + STABLE)
def test_an_operation_removed_before_its_sunset_fails(version):
    base = schema("0.3.0", old={"deprecated": True, "x-sunset": "2027-06-03"})

    assert too_early(base, schema(version)) == [
        "GET /old is removed before its sunset, 2027-06-03"
    ]


def test_an_operation_removed_once_its_sunset_passed_passes():
    for sunset in ("2027-06-01", "2027-06-02"):
        base = schema(old={"deprecated": True, "x-sunset": sunset})

        assert too_early(base, schema()) == []


def test_a_path_parameter_renamed_is_the_same_operation():
    base: dict[str, Any] = {"paths": {"/t/{slug}/monitors/{id}/": {"get": {}}}}
    head: dict[str, Any] = {
        "info": {"version": "1.0.0"},
        "paths": {"/t/{slug}/monitors/{monitor_id}/": {"get": {}}},
    }

    assert too_early(base, head) == []


def fields(**properties: dict[str, Any]) -> dict[str, Any]:
    return {
        "info": {"version": "0.3.0"},
        "components": {"schemas": {"Thing": {"properties": properties}}},
    }


def parameters(*names: str, **notice: Any) -> dict[str, Any]:
    """An operation's parameters; the first one carries the notice."""
    listed = [{"in": "query", "name": name} for name in names]
    listed[0].update(notice)
    return {"paths": {"/things/{id}/": {"get": {"parameters": listed}}}}


def announced(sunset: str) -> dict[str, Any]:
    return {"deprecated": True, "x-sunset": sunset}


def short_notices(base: dict[str, Any], head: dict[str, Any]) -> Any:
    return SCRIPT["short_notices"](base, head, TODAY)


def test_a_field_announced_90_days_ahead_passes():
    assert short_notices(fields(old={}), fields(old=announced("2027-08-31"))) == []


def test_a_field_announced_with_less_than_90_days_fails():
    assert short_notices(fields(old={}), fields(old=announced("2027-08-30"))) == [
        "components.schemas.Thing.properties.old has a new sunset, 2027-08-30: "
        "a sunset gives clients at least 90 days, so 2027-08-31 or later"
    ]


def test_a_sunset_that_comes_after_the_deprecation_gives_90_days_too():
    base = fields(old={"deprecated": True})

    assert short_notices(base, fields(old=announced("2027-06-01"))) != []
    assert short_notices(base, fields(old=announced("2027-08-31"))) == []


def test_a_field_new_and_already_past_its_sunset_fails():
    assert short_notices(fields(), fields(old=announced("2027-06-01"))) != []


def test_a_sunset_moved_earlier_leaves_90_days():
    base = fields(old=announced("2027-12-01"))

    assert short_notices(base, fields(old=announced("2027-07-01"))) != []
    assert short_notices(base, fields(old=announced("2027-09-01"))) == []


def test_a_sunset_already_announced_may_come_near_or_be_postponed():
    base = fields(old=announced("2027-06-10"))

    for sunset in ("2027-06-10", "2027-06-20"):
        assert short_notices(base, fields(old=announced(sunset))) == []


def test_a_parameter_is_found_by_its_name():
    base = parameters("old", "page", **announced("2027-06-10"))
    moved: dict[str, Any] = {
        "paths": {
            "/things/{thing_id}/": {
                "get": {
                    "parameters": [
                        {"in": "query", "name": "page"},
                        {"in": "query", "name": "old", **announced("2027-06-10")},
                    ]
                }
            }
        }
    }

    assert short_notices(base, moved) == []
    assert short_notices(parameters("old"), base) == [
        "paths./things/{}/.get.parameters.query old has a new sunset, 2027-06-10: "
        "a sunset gives clients at least 90 days, so 2027-08-31 or later"
    ]


def test_an_operations_sunset_is_left_to_its_own_check():
    """core.deprecation counts it from the day the operation was deprecated."""
    head = schema(old={"responses": {}, **announced("2027-06-10")})

    assert short_notices(schema(old={"responses": {}}), head) == []


@pytest.mark.parametrize(
    ("version", "code", "level"), [("0.3.0", 0, "warning"), ("1.0.0", 1, "error")]
)
def test_the_command_names_an_operation_removed_without_notice(
    version, code, level, tmp_path, capsys
):
    for name, content in (("base", schema("0.3.0", old={})), ("head", schema(version))):
        (tmp_path / name).write_text(yaml.safe_dump(content))

    assert SCRIPT["main"]([str(tmp_path / "base"), str(tmp_path / "head")]) == code
    assert f"::{level}::GET /old is removed" in capsys.readouterr().out


def test_the_command_fails_a_short_notice(tmp_path, capsys):
    for name, content in (
        ("base", fields(old={})),
        ("head", fields(old=announced("2020-01-01"))),
    ):
        (tmp_path / name).write_text(yaml.safe_dump(content))

    assert SCRIPT["main"]([str(tmp_path / "base"), str(tmp_path / "head")]) == 1
    assert "::error::components.schemas.Thing" in capsys.readouterr().out
