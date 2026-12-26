"""The outbound guard, the transport, Pulse's own services and the encryption depend on no Pulse app, so
every app can use them.

`core` as a package imports apps elsewhere (its system checks, mail), so the rule
holds per module: each file below is read and its imports listed.
"""

import ast
from pathlib import Path

import pytest
from django.conf import settings

ROOT = Path(__file__).resolve().parents[2]
PULSE_APPS = {
    name.split(".")[0]
    for name in settings.INSTALLED_APPS
    if (ROOT / name.split(".")[0]).is_dir()
} - {"core"}


def imported_top_level_names(path: Path) -> set[str]:
    names: set[str] = set()
    for node in ast.walk(ast.parse(path.read_text())):
        if isinstance(node, ast.Import):
            names.update(alias.name.split(".")[0] for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module and node.level == 0:
            names.add(node.module.split(".")[0])
    return names


@pytest.mark.parametrize("module", ["core/ssrf.py", "core/outbound.py"])
def test_the_outbound_modules_read_no_django_setting(module):
    """Each caller passes its allow list: a list read here would open a host to every
    caller. core/own_services.py reads settings, to refuse for all of them."""
    assert "django" not in imported_top_level_names(ROOT / module)


def test_the_list_of_apps_is_not_empty():
    assert {"monitors", "orgs", "accounts"} <= PULSE_APPS


@pytest.mark.parametrize(
    "module",
    ["core/ssrf.py", "core/outbound.py", "core/own_services.py", "core/encryption.py"],
)
def test_the_module_imports_no_pulse_app(module):
    assert imported_top_level_names(ROOT / module) & PULSE_APPS == set()
