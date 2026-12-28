"""What the compat job calls a break of the API (.github/oasdiff.yaml, docs/adr/0041):
README's _Compatibility_, one kind of change at a time, through the real oasdiff.
CI's compat job names the binary in OASDIFF; without it only the wiring is tested."""

import copy
import os
import subprocess
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
import yaml

from tests.test_project_files import ROOT
from tests.test_supply_chain import ci_step

CONFIG = ROOT / ".github" / "oasdiff.yaml"
LEVELS = ROOT / ".github" / "oasdiff-levels.txt"
STEP = "API changes break no client (oasdiff)"
SELF_TEST = "The rules catch what README calls breaking (oasdiff)"


def days_ahead(days: int) -> str:
    return (datetime.now(UTC).date() + timedelta(days=days)).isoformat()


FAR = days_ahead(200)
PASSED = days_ahead(-1)

needs_oasdiff = pytest.mark.skipif(
    "OASDIFF" not in os.environ, reason="needs OASDIFF, the path of the binary"
)

type Spec = dict[str, Any]
type Edit = Callable[[Spec], object]


def json_body(schema: Spec) -> Spec:
    return {"content": {"application/json": {"schema": schema}}}


def ref(name: str) -> Spec:
    return {"$ref": f"#/components/schemas/{name}"}


def described(name: str) -> Spec:
    """How drf-spectacular writes an enum that has a description of its own."""
    return {"allOf": [ref(name)], "description": "Which one."}


ERROR: Spec = {
    "type": "object",
    "properties": {"detail": {"type": "string"}},
    "required": ["detail"],
}
SPEC: Spec = {
    "openapi": "3.0.3",
    "info": {"title": "t", "version": "1"},
    "paths": {
        "/things": {
            "get": {
                "operationId": "list",
                "security": [{"bearer": []}, {"key": []}],
                "parameters": [
                    {
                        "in": "query",
                        "name": "team",
                        "schema": {"type": "string", "pattern": "^[0-9]+$"},
                    },
                    {
                        "in": "query",
                        "name": "days",
                        "schema": {"type": "integer", "enum": [7, 30]},
                    },
                ],
                "responses": {
                    "200": {
                        "description": "",
                        "headers": {"ETag": {"schema": {"type": "string"}}},
                        **json_body(ref("Thing")),
                    },
                    "404": {"description": "", **json_body(ERROR)},
                },
            },
            "post": {
                "operationId": "create",
                "security": [{"bearer": []}],
                "requestBody": {"required": True, **json_body(ref("ThingRequest"))},
                "responses": {
                    "201": {"description": "", **json_body(ref("Thing"))},
                    "409": {"description": "", **json_body(ERROR)},
                },
            },
        },
        "/state": {
            "get": {
                "operationId": "state",
                "responses": {
                    "200": {
                        "description": "",
                        **json_body({"type": "string", "enum": ["on", "off"]}),
                    }
                },
            }
        },
    },
    "components": {
        "securitySchemes": {
            "bearer": {"type": "http", "scheme": "bearer"},
            "key": {"type": "apiKey", "in": "header", "name": "X-Key"},
        },
        "schemas": {
            "State": {"type": "string", "enum": ["up", "down"]},
            "Kind": {"type": "string", "enum": ["web", "mail"]},
            "Level": {"type": "string", "enum": ["low", "high"]},
            "Thing": {
                "type": "object",
                "properties": {
                    "id": {"type": "integer"},
                    "note": {"type": "string"},
                    "title": {"type": "string", "maxLength": 100},
                    "state": described("State"),
                    "level": ref("Level"),
                },
                "required": ["id", "state"],
            },
            "ThingRequest": {
                "type": "object",
                "properties": {
                    "name": {"type": "string", "maxLength": 100},
                    "code": {"type": "string", "pattern": "^[a-z]+$"},
                    "public": {"type": "boolean"},
                    "kind": described("Kind"),
                    "level": ref("Level"),
                },
                "required": ["name"],
            },
        },
    },
}


def operation(spec: Spec, method: str) -> Any:
    return spec["paths"]["/things"][method]


def state(spec: Spec) -> Any:
    return spec["paths"]["/state"]["get"]


def schema(spec: Spec, name: str) -> Any:
    return spec["components"]["schemas"][name]


def fields(spec: Spec, name: str) -> Any:
    return schema(spec, name)["properties"]


def verdict(base: Spec, head: Spec, folder: Path) -> tuple[bool, str]:
    """Whether the job's rules fail the change, run as the job does from `folder`."""
    for name, spec in (("base", base), ("head", head)):
        (folder / f"{name}.yaml").write_text(yaml.safe_dump(spec))
    done = subprocess.run(
        [
            os.environ["OASDIFF"],
            *("breaking", "base.yaml", "head.yaml"),
            *("--config", str(CONFIG), "--fail-on", "WARN"),
        ],
        cwd=folder,
        capture_output=True,
        text=True,
        check=False,
    )
    # 1 is oasdiff's "a change at --fail-on's level"; anything higher is an error.
    assert done.returncode in (0, 1), done.stderr
    return done.returncode == 1, done.stdout


def edited(edit: Edit, spec: Spec = SPEC) -> Spec:
    changed = copy.deepcopy(spec)
    edit(changed)
    assert changed != spec
    return changed


BREAKING: dict[str, Edit] = {
    "an endpoint removed": lambda s: s["paths"]["/things"].pop("post"),
    "an answer's required field removed": lambda s: (
        fields(s, "Thing").pop("id"),
        schema(s, "Thing")["required"].remove("id"),
    ),
    "an answer's optional field removed": lambda s: fields(s, "Thing").pop("note"),
    "a request field removed": lambda s: fields(s, "ThingRequest").pop("public"),
    "a request field renamed": lambda s: fields(s, "ThingRequest").update(
        shown=fields(s, "ThingRequest").pop("public")
    ),
    "a query parameter removed": lambda s: operation(s, "get")["parameters"].pop(0),
    "a query parameter renamed": lambda s: operation(s, "get")["parameters"][0].update(
        name="squad"
    ),
    "a request enum's value removed": lambda s: schema(s, "Kind")["enum"].pop(),
    "a parameter enum's value removed": lambda s: operation(s, "get")["parameters"][1][
        "schema"
    ]["enum"].pop(),
    "an answer enum's value removed": lambda s: schema(s, "State")["enum"].pop(),
    "a value removed from an answer that is an enum": lambda s: state(s)["responses"][
        "200"
    ]["content"]["application/json"]["schema"]["enum"].pop(),
    "a new required request field": lambda s: schema(s, "ThingRequest")[
        "required"
    ].append("public"),
    "a shorter length accepted": lambda s: fields(s, "ThingRequest")["name"].update(
        maxLength=10
    ),
    "a request field's pattern changed": lambda s: fields(s, "ThingRequest")[
        "code"
    ].update(pattern="^[a-f]+$"),
    "a parameter's pattern changed": lambda s: operation(s, "get")["parameters"][0][
        "schema"
    ].update(pattern="^[1-9]+$"),
    "a longer length given in an answer": lambda s: fields(s, "Thing")["title"].update(
        maxLength=200
    ),
    "an answer field's type changed": lambda s: fields(s, "Thing")["id"].update(
        type="string"
    ),
    "a success status changed": lambda s: operation(s, "post")["responses"].update(
        {"200": operation(s, "post")["responses"].pop("201")}
    ),
    "a success status added beside the first": lambda s: operation(s, "post")[
        "responses"
    ].update({"202": {"description": "", **json_body(ref("Thing"))}}),
    "an error status removed": lambda s: operation(s, "post")["responses"].pop("409"),
    "an error's body changed": lambda s: operation(s, "post")["responses"][
        "409"
    ].update(
        json_body(
            {
                "type": "object",
                "properties": {"error": {"type": "string"}},
                "required": ["error"],
            }
        )
    ),
    "an answer's header removed": lambda s: operation(s, "get")["responses"]["200"].pop(
        "headers"
    ),
    "an authentication scheme refused": lambda s: operation(s, "get")["security"].pop(),
    "a route made public": lambda s: operation(s, "get").pop("security"),
}

ADDITIVE: dict[str, Edit] = {
    "a new endpoint": lambda s: s["paths"].update({"/new": s["paths"]["/things"]}),
    "a new optional request field": lambda s: fields(s, "ThingRequest").update(
        extra={"type": "string"}
    ),
    "a new optional parameter": lambda s: operation(s, "get")["parameters"].append(
        {"in": "query", "name": "extra", "schema": {"type": "string"}}
    ),
    "a new answer field": lambda s: (
        fields(s, "Thing").update(extra={"type": "string"}),
        schema(s, "Thing")["required"].append("extra"),
    ),
    "a new error status": lambda s: operation(s, "get")["responses"].update(
        {"429": {"description": "", **json_body(ERROR)}}
    ),
    "a request enum's value added": lambda s: schema(s, "Kind")["enum"].append("dns"),
    # In no list of README's: whether it is a break is not decided.
    "an answer enum's value added": lambda s: schema(s, "State")["enum"].append("odd"),
    "a value added to an answer that is an enum": lambda s: state(s)["responses"][
        "200"
    ]["content"]["application/json"]["schema"]["enum"].append("odd"),
    "a longer length accepted": lambda s: fields(s, "ThingRequest")["name"].update(
        maxLength=200
    ),
    "a required request field made optional": lambda s: schema(s, "ThingRequest").pop(
        "required"
    ),
    "one more authentication scheme": lambda s: operation(s, "post")["security"].append(
        {"key": []}
    ),
    "other words": lambda s: operation(s, "get").update(description="Other words."),
    "words for an answer's enum that had none": lambda s: fields(s, "Thing").update(
        level=described("Level")
    ),
    "words for a request's enum that had none": lambda s: fields(
        s, "ThingRequest"
    ).update(level=described("Level")),
}


@needs_oasdiff
@pytest.mark.parametrize("change", BREAKING)
def test_a_breaking_change_fails(change, tmp_path):
    fails, printed = verdict(SPEC, edited(BREAKING[change]), tmp_path)

    assert fails, printed


@needs_oasdiff
@pytest.mark.parametrize("change", ADDITIVE)
def test_an_additive_change_passes(change, tmp_path):
    fails, printed = verdict(SPEC, edited(ADDITIVE[change]), tmp_path)

    assert not fails, printed


# What can be deprecated, how it is found, and how it is removed.
DEPRECATED: dict[str, tuple[Callable[[Spec], Any], Edit]] = {
    "operation": (lambda s: operation(s, "post"), BREAKING["an endpoint removed"]),
    "path's only operation": (state, lambda s: s["paths"].pop("/state")),
    "parameter": (
        lambda s: operation(s, "get")["parameters"][0],
        BREAKING["a query parameter removed"],
    ),
    "request field": (
        lambda s: fields(s, "ThingRequest")["public"],
        BREAKING["a request field removed"],
    ),
    "answer field": (
        lambda s: fields(s, "Thing")["id"],
        BREAKING["an answer's required field removed"],
    ),
    "optional answer field": (
        lambda s: fields(s, "Thing")["note"],
        BREAKING["an answer's optional field removed"],
    ),
}


def deprecate(what: str, sunset: str | None = None) -> Spec:
    find, _ = DEPRECATED[what]
    notice = {"x-sunset": sunset} if sunset else {}
    return edited(lambda s: find(s).update({"deprecated": True, **notice}))


@needs_oasdiff
@pytest.mark.parametrize("what", DEPRECATED)
def test_a_deprecation_passes_with_90_days_of_notice(what, tmp_path):
    for days, breaks in ((90, False), (89, True)):
        dated = deprecate(what, days_ahead(days))

        fails, printed = verdict(SPEC, dated, tmp_path)

        assert fails is breaks, printed


@needs_oasdiff
@pytest.mark.parametrize("what", DEPRECATED)
def test_a_deprecation_without_a_sunset_fails(what, tmp_path):
    """Stricter than ADR 0041 (B3): it says why."""
    fails, printed = verdict(SPEC, deprecate(what), tmp_path)

    assert fails, printed


@needs_oasdiff
@pytest.mark.parametrize("what", DEPRECATED)
@pytest.mark.parametrize("sunset", [None, FAR], ids=["none", "to come"])
def test_a_removal_fails_until_an_announced_sunset_has_passed(what, sunset, tmp_path):
    _, remove = DEPRECATED[what]
    announced = deprecate(what, sunset)

    fails, printed = verdict(announced, edited(remove, announced), tmp_path)

    assert fails, printed


@needs_oasdiff
@pytest.mark.parametrize("what", DEPRECATED)
def test_what_a_removal_after_its_sunset_does(what, tmp_path):
    """A known limit: oasdiff reports only an answer's optional field."""
    _, remove = DEPRECATED[what]
    announced = deprecate(what, PASSED)

    fails, printed = verdict(announced, edited(remove, announced), tmp_path)

    assert fails is (what == "optional answer field"), printed


@needs_oasdiff
@pytest.mark.parametrize("level", ["draft", "alpha", "beta"])
def test_no_stability_level_takes_an_operation_out(level, tmp_path):
    marked = edited(lambda s: operation(s, "post").update({"x-stability-level": level}))
    changed = edited(BREAKING["an error status removed"], marked)

    fails, printed = verdict(marked, changed, tmp_path)

    assert fails, printed


@needs_oasdiff
def test_only_the_named_configuration_is_read(tmp_path):
    (tmp_path / "levels.txt").write_text("api-removed-without-deprecation none\n")
    (tmp_path / ".oasdiff.yaml").write_text("severity-levels: levels.txt\n")

    fails, _ = verdict(SPEC, edited(BREAKING["an endpoint removed"]), tmp_path)

    assert fails


def test_the_rules_are_exactly_these():
    """Anything more could switch a rule off for a route the changes above don't try."""
    assert yaml.safe_load(CONFIG.read_text()) == {
        "deprecation-days-stable": 90,
        "flatten-allof": True,
        "stability-level": "draft",
        "allow-external-refs": False,
        "severity-levels": LEVELS.name,
    }
    levels = [line.split() for line in LEVELS.read_text().splitlines()]
    assert {rule for rule, level in levels if level != "err"} == {
        "response-property-enum-value-added",
        "response-mediatype-enum-value-added",
    }


def test_the_job_compares_with_these_rules():
    step = ci_step("compat", STEP)
    (command,) = [
        line for line in step["run"].splitlines() if line.strip().startswith("oasdiff=")
    ]

    assert command.strip().endswith(' docs/openapi.yaml --config .github/oasdiff.yaml"')
    assert "$oasdiff --format githubactions --fail-on WARN" in step["run"]
    assert "||" not in step["run"], "nothing may swallow oasdiff's exit status"
    assert "continue-on-error" not in step


def test_the_job_tries_the_rules_on_its_own_oasdiff():
    step = ci_step("compat", SELF_TEST)

    assert step.keys() == {"name", "env", "run"}, "it always runs, and always gates"
    assert step["env"] == {"OASDIFF": "${{ runner.temp }}/bin/oasdiff"}
    assert step["run"] == "pytest tests/test_compat_breaking.py"
