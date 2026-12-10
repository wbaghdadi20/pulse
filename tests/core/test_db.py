"""core.db.other_sessions: who else is connected to this database right now."""

import threading

import pytest
from django.db import connection, connections

from core.db import other_sessions

pytestmark = pytest.mark.django_db


def test_other_sessions_names_a_second_connection():
    ready, done = threading.Event(), threading.Event()

    def hold() -> None:
        try:
            with connections["default"].cursor() as cursor:
                cursor.execute("SET application_name = 'second'")
                ready.set()
                done.wait(10)
        finally:
            connections["default"].close()

    second = threading.Thread(target=hold)
    second.start()
    try:
        assert ready.wait(10)
        assert any(session.startswith("second from ") for session in other_sessions())
    finally:
        done.set()
        second.join()


def test_other_sessions_leaves_out_its_own():
    with connection.cursor() as cursor:
        cursor.execute("SET application_name = 'this one'")

    assert not any(s.startswith("this one ") for s in other_sessions())
