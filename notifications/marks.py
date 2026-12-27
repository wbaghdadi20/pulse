"""Which organizations may have a line, in Redis: one marked empty is not visited. No
mark means it is not known, so what Redis loses is only looked at again."""

from collections.abc import Callable, Iterator
from contextlib import contextmanager

from django.core.cache import caches
from django.utils.connection import ConnectionProxy

from orgs.models import Organization
from orgs.tenancy import current_schema

# Not the default cache, whose keys carry the schema: one run reads every mark.
store = ConnectionProxy(caches, "ratelimit")
EMPTY, JOINED = "empty", "joined"
KEPT_S = 3600
RUNNING, ROUND = "lines:running", "lines:round"


def _mark(schema: str) -> str:
    return f"line:{schema}"


def joined() -> None:
    """After the commit that put a delivery in the current organization's line."""
    store.set(_mark(current_schema()), JOINED, KEPT_S)


@contextmanager
def looked_at() -> Iterator[Callable[[], None]]:
    """Read the line inside, and call what this gives if it is empty. The mark goes
    first and comes back with `add`: a delivery that joins meanwhile is not missed."""
    mark = _mark(current_schema())
    store.delete(mark)
    yield lambda: store.add(mark, EMPTY, KEPT_S)


def may_wait(organizations: list[Organization]) -> list[Organization]:
    found = store.get_many([_mark(org.schema_name) for org in organizations])
    return [o for o in organizations if found.get(_mark(o.schema_name)) != EMPTY]


@contextmanager
def one_run(at_most_s: int) -> Iterator[bool]:
    """False while another run holds it. `at_most_s` frees it after one that was
    killed."""
    alone = store.add(RUNNING, 1, at_most_s)
    try:
        yield alone
    finally:
        if alone:
            store.delete(RUNNING)


class Visits:
    """Rounds over the organizations: nobody is visited again before everyone was,
    though a run is cut short or killed. A visit is written before it is made."""

    def __init__(self, organizations: list[Organization]) -> None:
        self._organizations = organizations
        found = store.get_many([ROUND, *(self._key(org) for org in organizations)])
        self._round = found.get(ROUND, 0)
        self._done = {
            org.pk
            for org in organizations
            if self._round and found.get(self._key(org)) == self._round
        }

    def those_left_first(self) -> list[Organization]:
        return sorted(self._organizations, key=lambda org: org.pk in self._done)

    def begin(self, org: Organization) -> None:
        if not self._round or org.pk in self._done:
            self._round += 1
            self._done = set()
            store.set(ROUND, self._round, KEPT_S)
        store.set(self._key(org), self._round, KEPT_S)

    @staticmethod
    def _key(org: Organization) -> str:
        return f"lines:visited:{org.schema_name}"
