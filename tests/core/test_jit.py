"""Postgres compiles none of Pulse's statements (JIT): it took seconds for statements that
run in a fraction of one. Checked on real connections: this process's, and those that a
worker and a management command open for themselves."""

import os
import re
import subprocess
import sys
from pathlib import Path

import pytest
from django.apps import apps
from django.conf import settings
from django.db import DEFAULT_DB_ALIAS, connection, connections

SHOW = "with connection.cursor() as c: c.execute('SHOW jit'); print(c.fetchone()[0])"
OPENS_ITS_OWN = re.compile(r"psycopg\.(Async)?(connect|Connection)|ConnectionPool")


def jit_of(using: object) -> str:
    with using.cursor() as cursor:  # type: ignore[attr-defined]
        cursor.execute("SHOW jit")
        return str(cursor.fetchone()[0])


def test_it_is_off_on_every_database_and_on_a_connection_made_beside(db):
    assert {alias: jit_of(connections[alias]) for alias in connections} == {
        DEFAULT_DB_ALIAS: "off"
    }
    # As migrate_all makes the one that holds its locks.
    beside = connections.create_connection(DEFAULT_DB_ALIAS)
    try:
        assert jit_of(beside) == "off"
    finally:
        beside.close()


@pytest.mark.parametrize(
    "command",
    [
        ["manage.py", "shell", "--no-imports", "-c"],
        ["-c"],
    ],
    ids=["a management command", "a worker"],
)
def test_it_is_off_in_the_other_processes(db, command):
    setup = "from django.db import connection\n"
    if command == ["-c"]:
        setup = (
            "from config.celery import app; app.loader.import_default_modules()\n"
            + (setup)
        )

    done = subprocess.run(
        [sys.executable, *command, setup + SHOW],
        cwd=settings.BASE_DIR,
        env={**os.environ, "POSTGRES_DB": connection.settings_dict["NAME"]},
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )

    assert done.stdout.split()[-1:] == ["off"], done.stderr[-2000:]


def test_no_app_opens_a_connection_past_the_settings():
    own = [
        Path(app.path)
        for app in apps.get_app_configs()
        if Path(app.path).parent == Path(settings.BASE_DIR)
    ]
    assert own
    assert [
        str(path)
        for folder in own
        for path in folder.rglob("*.py")
        if OPENS_ITS_OWN.search(path.read_text())
    ] == []
