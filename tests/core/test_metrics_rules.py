"""The example alert rules (docs/adr/0066-metrics.md): each complete, on metrics that
exist, and linked to a runbook section that exists. No Prometheus in CI for an example:
promtool checks its expressions by hand (docs/HEALTH.md)."""

import re
from pathlib import Path
from typing import Any

import pytest
import yaml

from core import metrics, pipeline
from core.backup_status import CopyState
from monitors.state import State
from notifications.models import DeliveryStatus, Reason

ROOT = Path(__file__).parents[2]
RULES = ROOT / "deploy" / "prometheus" / "pulse-alerts.example.yml"
RUNBOOK = "docs/RUNBOOK.md"
HEALTH = (ROOT / "docs" / "HEALTH.md").read_text()

rules: list[dict[str, Any]] = [
    rule
    for group in yaml.safe_load(RULES.read_text())["groups"]
    for rule in group["rules"]
]
each_rule = pytest.mark.parametrize("rule", rules, ids=lambda rule: rule["alert"])


def anchors(document: str) -> set[str]:
    """The names GitHub gives a document's sections."""
    text = re.sub(r"```.*?```", "", (ROOT / document).read_text(), flags=re.DOTALL)
    return {
        re.sub(r"[^\w\- ]", "", title.lower()).replace(" ", "-")
        for title in re.findall(r"^#+ (.+)$", text, flags=re.MULTILINE)
    }


@each_rule
def test_each_rule_says_what_how_urgent_and_what_to_do(rule):
    assert set(rule) <= {"alert", "expr", "for", "labels", "annotations"}
    assert rule["expr"]
    assert set(rule["labels"]) == {"urgency"}
    assert rule["labels"]["urgency"] in {"urgent", "next-working-day"}
    assert set(rule["annotations"]) == {"summary", "runbook"}
    assert rule["annotations"]["summary"].endswith(".")
    document, _, section = rule["annotations"]["runbook"].partition("#")
    assert document == RUNBOOK
    assert section in anchors(RUNBOOK)


@each_rule
def test_each_rule_reads_metrics_and_values_that_exist(rule):
    expr = rule["expr"]
    named = set(re.findall(r"\bpulse_\w+", expr))
    known = {
        "signal": set(pipeline.SIGNALS),
        "queue": set(metrics.QUEUES),
        "state": {*DeliveryStatus.values, *State.values, *CopyState},
        "reason": set(Reason.values),
    }

    assert named <= set(metrics.METRICS)
    assert named or "up{" in expr
    for label, values in re.findall(r'(\w+)=~?"([^"]+)"', expr):
        if label in known:
            assert set(values.split("|")) <= known[label], (label, values)


def test_the_rules_names_are_unique():
    assert len({rule["alert"] for rule in rules}) == len(rules)


@pytest.mark.parametrize("metric", metrics.METRICS)
def test_the_health_page_explains_every_metric(metric):
    assert f"`{metric}" in HEALTH


@each_rule
def test_the_health_page_says_what_each_rule_rests_on(rule):
    assert f"`{rule['alert']}`" in HEALTH
