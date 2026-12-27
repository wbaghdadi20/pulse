"""Who builds the status page, what the others are answered meanwhile, and what is
never served again (docs/adr/0072-status-page-builds.md). Another visitor, and whoever
changes a monitor, is another database session here, as in another process: the rows are
committed, and the committed fixture empties the tables."""

import gc
import threading
from collections.abc import Callable, Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from typing import Any

import psycopg
import pytest
from django.core.cache import cache
from django.db import connection, transaction
from django.db.models import Q
from django.http import HttpResponse
from django.test import RequestFactory
from redis.exceptions import ConnectionError as RedisGone

from core import places
from monitors import (
    at_once,
    daily,
    incident_rules,
    report_time,
    retention,
    rollup,
    status_page,
)
from monitors.models import Check, CheckDay, CheckHour, Monitor
from monitors.views import StatusPageView
from orgs.models import Organization
from tests.conftest import (
    PUBLIC_SINCE,
    TenantClient,
    client_for,
    create_monitor,
    mark_deleted,
    mark_restored,
    organization,
)
from tests.monitors.test_soft_delete_races import Scene, scene  # noqa: F401
from tests.monitors.test_status_page_figures import (
    DAY,
    NOW,
    checked,
    public,
    shown,
    store_days,
)

WAIT_S = 20
NOT_READY = {"detail": "This page is being made. Try again in a moment."}


@pytest.fixture(autouse=True)
def two_processes(settings) -> None:
    settings.WEB_CONCURRENCY = 2


@pytest.fixture(autouse=True)
def nothing_spent(monkeypatch) -> None:
    """No build of a test is refused for the time the one before took."""
    monkeypatch.setattr(report_time, "FREE_PER_WINDOW_MS", 10**9)


@pytest.fixture
def shop(scene: Scene) -> Monitor:  # noqa: F811
    Monitor.objects.filter(pk=scene.monitor.pk).update(
        name="shop", is_public=True, public_since=PUBLIC_SINCE
    )
    return Monitor.objects.get(pk=scene.monitor.pk)


def elsewhere[T](work: Callable[[], T]) -> T:
    """`work` in acme on a connection of its own, committed when it returns."""

    def run() -> T:
        try:
            with organization("acme"):
                return work()
        finally:
            connection.close()

    with ThreadPoolExecutor(1) as one:
        return one.submit(run).result(timeout=WAIT_S)


def visit(slug: str = "acme") -> tuple[int, Any]:
    """A visitor's status and what they are shown: names, or the body of an error."""
    response = TenantClient(slug).get("/status")
    if response.status_code != 200:
        return response.status_code, response.json()
    return 200, [each["name"] for each in response.json()["monitors"]]


@contextmanager
def a_build_under_way(monkeypatch) -> Iterator[Callable[[], tuple[int, Any]]]:
    """Another visitor's build that has read every row and not answered yet. Calling
    what this yields lets it go on, and gives its visitor's answer."""
    read, go_on = threading.Event(), threading.Event()
    real = status_page.build_status_page

    def held(*args: Any, **kwargs: Any) -> dict[str, Any]:
        page = real(*args, **kwargs)
        if not read.is_set():
            read.set()
            assert go_on.wait(WAIT_S)
        return page

    monkeypatch.setattr(status_page, "build_status_page", held)
    with ThreadPoolExecutor(1) as other:
        answer = other.submit(elsewhere, visit)

        def finished() -> tuple[int, Any]:
            go_on.set()
            return answer.result(timeout=WAIT_S)

        try:
            assert read.wait(WAIT_S)
            yield finished
        finally:
            go_on.set()


def expire() -> None:
    cache.delete(status_page._fresh_key())


# --- nobody waits for a build ---------------------------------------------------------


def test_while_one_builds_an_expired_page_the_others_get_it_at_once(shop, monkeypatch):
    assert visit() == (200, ["shop"])
    create_monitor(None, name="newer", is_public=True)
    expire()

    with a_build_under_way(monkeypatch) as finished:
        assert [visit() for _ in range(9)] == [(200, ["shop"])] * 9
        assert finished() == (200, ["newer", "shop"])

    assert visit() == (200, ["newer", "shop"])


def test_while_one_builds_the_first_page_the_others_are_asked_to_come_back(
    shop, monkeypatch
):
    with a_build_under_way(monkeypatch) as finished:
        refused = TenantClient("acme").get("/status")
        assert (refused.status_code, refused.json()) == (503, NOT_READY)
        assert refused["Retry-After"] == "1"
        assert refused["Access-Control-Allow-Origin"] == "*"
        assert finished() == (200, ["shop"])

    assert visit() == (200, ["shop"])


def test_after_an_incident_the_page_before_it_shows_only_until_the_next_is_built(
    shop, monkeypatch
):
    def state() -> str:
        page = TenantClient("acme").get("/status").json()
        found: str = page["monitors"][0]["state"]
        return found

    visit()
    before = state()
    incident_rules.open_incident_for(shop)

    with a_build_under_way(monkeypatch) as finished:
        assert state() == before != "down"
        finished()

    assert state() == "down"


def test_an_incident_during_a_build_is_on_the_next_page(shop, monkeypatch):
    with a_build_under_way(monkeypatch) as finished:
        elsewhere(lambda: incident_rules.open_incident_for(shop))
        finished()

    page = TenantClient("acme").get("/status").json()
    assert page["monitors"][0]["state"] == "down"


def test_fifty_visitors_at_once_make_one_build(shop, monkeypatch):
    builds = []
    real = status_page.build_status_page

    def counted(*args: Any, **kwargs: Any) -> dict[str, Any]:
        builds.append(threading.get_ident())
        return real(*args, **kwargs)

    monkeypatch.setattr(status_page, "build_status_page", counted)
    together = threading.Barrier(10)

    def visitor(_: int) -> int:
        together.wait(WAIT_S)
        return elsewhere(visit)[0]

    with ThreadPoolExecutor(10) as visitors:
        answers = list(visitors.map(visitor, range(50)))

    assert len(builds) == 1
    assert set(answers) <= {200, 503}
    assert answers.count(200) >= 40  # all but those beside the build


def test_who_gets_the_lock_after_a_build_ended_does_not_build_again(shop, monkeypatch):
    """It found no page, and the other's build ended before it asked for the lock."""
    lock = at_once.the_only_status_build
    first = True

    def after_the_others() -> Any:
        nonlocal first
        if first:
            first = False
            assert elsewhere(visit) == (200, ["shop"])
        return lock()

    monkeypatch.setattr(at_once, "the_only_status_build", after_the_others)
    builds = 0
    build = status_page.build_status_page

    def counted() -> dict[str, Any]:
        nonlocal builds
        builds += 1
        return build()

    monkeypatch.setattr(status_page, "build_status_page", counted)

    assert visit() == (200, ["shop"])
    assert builds == 1


def test_two_organizations_build_at_the_same_time(shop, monkeypatch):
    with a_build_under_way(monkeypatch) as finished:
        assert visit("globex") == (200, [])
        finished()


# --- what is withdrawn is never served again, on two sessions, in both orders --------


def changing(**changes: Any) -> Callable[[Scene], None]:
    def change(it: Scene) -> None:
        assert it.owner.user is not None
        answer = client_for(it.owner.user).patch(
            f"/monitors/{it.monitor.pk}/", changes, format="json"
        )
        assert answer.status_code == 200, answer.json()

    return change


def deleting(it: Scene) -> None:
    assert it.owner.user is not None
    answer = client_for(it.owner.user).delete(f"/monitors/{it.monitor.pk}/")
    assert answer.status_code == 204


def made_private_and_public_again(it: Scene) -> None:
    changing(is_public=False)(it)
    changing(is_public=True)(it)


WITHDRAWALS = {
    "made private": (changing(is_public=False), []),
    "deleted": (deleting, []),
    "renamed": (changing(name="store"), ["store"]),
}
withdrawals = pytest.mark.parametrize(
    ("withdraw", "after"), WITHDRAWALS.values(), ids=WITHDRAWALS
)


@withdrawals
def test_a_build_that_read_before_the_withdrawal_is_never_answered(
    scene,  # noqa: F811
    shop,
    monkeypatch,
    withdraw,
    after,
):
    with a_build_under_way(monkeypatch) as finished:
        elsewhere(lambda: withdraw(scene))
        # Beside the build nothing is kept, so nothing old is shown.
        assert visit() == (503, NOT_READY)
        assert finished() == (503, NOT_READY)

    assert visit() == (200, after)


@withdrawals
def test_nor_is_the_page_kept_before_it(
    scene,  # noqa: F811
    shop,
    monkeypatch,
    withdraw,
    after,
):
    """Old enough to be rebuilt, it would else be shown beside the build."""
    assert visit() == (200, ["shop"])
    expire()

    with a_build_under_way(monkeypatch) as finished:
        assert visit() == (200, ["shop"])
        elsewhere(lambda: withdraw(scene))
        assert visit() == (503, NOT_READY)
        finished()

    assert visit() == (200, after)


@withdrawals
def test_a_build_after_the_withdrawal_shows_what_is_left(
    scene,  # noqa: F811
    shop,
    monkeypatch,
    withdraw,
    after,
):
    assert visit() == (200, ["shop"])
    elsewhere(lambda: withdraw(scene))

    with a_build_under_way(monkeypatch) as finished:
        assert visit() == (503, NOT_READY)
        assert finished() == (200, after)

    assert visit() == (200, after)


@withdrawals
def test_one_not_committed_yet_withdraws_nothing_and_then_everything(
    scene,  # noqa: F811
    shop,
    monkeypatch,
    withdraw,
    after,
):
    """The build starts and ends while the withdrawal's transaction is open."""
    with transaction.atomic():
        withdraw(scene)
        assert elsewhere(visit) == (200, ["shop"])

    assert visit() == (200, after)


def test_a_page_from_before_it_was_private_does_not_come_back_with_it(
    scene,  # noqa: F811
    shop,
    monkeypatch,
):
    """Public again, it shows no incident from before (ADR 0048)."""
    with a_build_under_way(monkeypatch) as finished:
        elsewhere(lambda: made_private_and_public_again(scene))
        assert finished() == (503, NOT_READY)


@withdrawals
def test_a_withdrawal_redis_never_heard_of_is_not_shown_beside_a_build(
    scene,  # noqa: F811
    shop,
    monkeypatch,
    withdraw,
    after,
):
    """Lost at its commit, or made through the previous release: the page kept still
    has the right stamp."""
    assert visit() == (200, ["shop"])
    with monkeypatch.context() as patch:
        patch.setattr(status_page, "withdraw", lambda: None)
        elsewhere(lambda: withdraw(scene))
    expire()

    with a_build_under_way(monkeypatch) as finished:
        assert visit() == (503, NOT_READY)
        assert finished() == (200, after)


def gone_and_back(it: Scene) -> None:
    deleting(it)
    assert it.owner.user is not None
    answer = client_for(it.owner.user).post(f"/monitors/{it.monitor.pk}/restore/")
    assert answer.status_code == 200, answer.json()


def renamed_and_back(it: Scene) -> None:
    changing(name="store")(it)
    changing(name="shop")(it)


def organization_gone_and_back(it: Scene) -> None:
    delete_organization()
    restore_organization()


COMING_BACK = {
    "private, then public": made_private_and_public_again,
    "deleted, then restored": gone_and_back,
    "renamed twice": renamed_and_back,
    "organization deleted, then restored": organization_gone_and_back,
}
coming_back = pytest.mark.parametrize("withdraw", COMING_BACK.values(), ids=COMING_BACK)


def generated_at() -> tuple[int, str | None]:
    answer = TenantClient("acme").get("/status")
    return answer.status_code, answer.json().get("generated_at")


@coming_back
def test_the_page_before_does_not_come_back_when_the_build_beside_it_finds_no_place(
    scene,  # noqa: F811
    shop,
    monkeypatch,
    withdraw,
):
    """The visitor holds the page before from their request's start, and falls back
    on it once their own build has failed: long enough for it to go and come back."""
    _, before = generated_at()
    expire()
    monkeypatch.setattr(report_time, "FREE_S", 0.05)
    build = status_page.build_status_page

    def meanwhile() -> dict[str, Any]:
        elsewhere(lambda: withdraw(scene))
        with connection.cursor() as cursor:
            cursor.execute("SELECT pg_sleep(1)")
        return build()

    monkeypatch.setattr(status_page, "build_status_page", meanwhile)
    with every_place_held():
        assert generated_at() == (503, None)

    monkeypatch.setattr(status_page, "build_status_page", build)
    monkeypatch.setattr(report_time, "FREE_S", 0.5)
    status, after = generated_at()
    assert status == 200
    assert after != before


@coming_back
def test_nor_when_redis_never_heard_that_it_went(
    scene,  # noqa: F811
    shop,
    monkeypatch,
    withdraw,
):
    _, before = generated_at()
    entry = cache.get(status_page.cache_key())
    tokens = {
        key: cache.get(key) for key in (status_page.GENERATION, status_page.CHANGE)
    }
    elsewhere(lambda: withdraw(scene))
    cache.set(status_page.cache_key(), entry, 60)
    cache.set_many(tokens, 60)
    expire()

    with a_build_under_way(monkeypatch) as finished:
        assert generated_at() == (503, None)
        assert finished() == (200, ["shop"])

    assert generated_at()[1] != before


def test_a_withdrawal_in_one_organization_leaves_the_others_page(
    scene,  # noqa: F811
    shop,
):
    globex = organization("globex")
    visit("globex")
    with globex:
        theirs = cache.get(status_page.cache_key())
    elsewhere(lambda: deleting(scene))

    with globex:
        assert cache.get(status_page.cache_key()) == theirs is not None
        assert status_page.served_page().fresh


# --- an organization deleted ----------------------------------------------------------


@pytest.fixture
def deletable(committed: Organization) -> Iterator[Organization]:
    try:
        yield committed
    finally:
        mark_restored(committed)


def delete_organization() -> None:
    with transaction.atomic():
        mark_deleted(organization("acme"))
        status_page.forget_for_deletion()


def restore_organization() -> None:
    with transaction.atomic():
        mark_restored(organization("acme"))
        status_page.withdraw()


GONE = (404, {"detail": "Not found."})


def test_a_build_that_read_before_the_organizations_deletion_is_a_404(
    shop, deletable, monkeypatch
):
    with a_build_under_way(monkeypatch) as finished:
        elsewhere(delete_organization)
        assert visit() == GONE
        assert finished() == GONE

    assert visit() == GONE
    cache.delete(status_page.GENERATION)  # the marker, once it has ended
    assert visit() == GONE


def test_a_page_kept_before_the_deletion_is_gone_and_stays_so_after_a_restore(
    shop, deletable, monkeypatch
):
    assert visit() == (200, ["shop"])
    kept = cache.get(status_page.cache_key())
    elsewhere(delete_organization)
    assert visit() == GONE
    elsewhere(restore_organization)
    # Written late, by a build from before both.
    cache.set(status_page.cache_key(), kept, 60)
    cache.set(status_page._fresh_key(), True, 60)

    with a_build_under_way(monkeypatch) as finished:
        assert visit() == (503, NOT_READY)
        assert finished() == (200, ["shop"])


# --- a build that dies, a long one, and no place -------------------------------------


def test_a_builder_whose_process_is_killed_leaves_the_build_to_the_next(shop):
    with psycopg.connect(
        **connection.get_connection_params(), autocommit=True
    ) as killed:
        killed.execute(
            "SELECT pg_advisory_lock(%s, %s)",
            [at_once.STATUS_LOCK, organization("acme").pk],
        )
        assert visit() == (503, NOT_READY)

    wait_until_free()
    assert visit() == (200, ["shop"])


def wait_until_free() -> None:
    """Postgres ends a session a moment after its client is gone."""
    with connection.cursor() as cursor:
        cursor.execute(
            "SELECT pg_advisory_lock(%s, %s)",
            [at_once.STATUS_LOCK, organization("acme").pk],
        )
        cursor.execute(
            "SELECT pg_advisory_unlock(%s, %s)",
            [at_once.STATUS_LOCK, organization("acme").pk],
        )


def test_a_build_that_fails_leaves_the_build_to_the_next(shop, monkeypatch):
    def fails(*args: Any, **kwargs: Any) -> Any:
        raise RuntimeError("a bug")

    with monkeypatch.context() as patch:
        patch.setattr(status_page, "build_status_page", fails)
        answer = elsewhere(
            lambda: (
                TenantClient("acme", raise_request_exception=False)
                .get("/status")
                .status_code
            )
        )
        assert answer == 500

    assert visit() == (200, ["shop"])


@contextmanager
def every_place_held() -> Iterator[None]:
    """By another organization's long report."""
    with psycopg.connect(
        **connection.get_connection_params(), autocommit=True
    ) as other:
        other.execute("SELECT pg_advisory_lock(%s, 0)", [places.PROCESS_LOCK])
        yield


def slow(monkeypatch, seconds: float) -> None:
    first = daily.rolled_until

    def slowly() -> Any:
        with connection.cursor() as cursor:
            cursor.execute("SELECT pg_sleep(%s)", [seconds])
        return first()

    monkeypatch.setattr(daily, "rolled_until", slowly)


def test_a_short_build_needs_no_place(shop):
    with every_place_held():
        assert visit() == (200, ["shop"])


def test_a_long_build_takes_a_place(shop, monkeypatch):
    monkeypatch.setattr(report_time, "FREE_S", 0.05)
    slow(monkeypatch, 0.1)

    assert visit() == (200, ["shop"])


def test_a_long_build_without_a_place_shows_the_page_before_or_asks_to_come_back(
    shop, monkeypatch
):
    monkeypatch.setattr(report_time, "FREE_S", 0.05)
    slow(monkeypatch, 0.1)
    with every_place_held():
        assert visit() == (503, NOT_READY)

    assert visit() == (200, ["shop"])
    expire()
    with every_place_held():
        assert visit() == (200, ["shop"])


def test_a_build_past_the_deadline_is_stopped_and_logged(shop, monkeypatch, caplog):
    monkeypatch.setattr(report_time, "FREE_S", 0.05)
    monkeypatch.setattr(report_time, "DEADLINE_S", 0.1)
    slow(monkeypatch, 5)

    assert visit() == (503, NOT_READY)
    assert "status_build_stopped" in caplog.messages


# --- a page whose builds take a place rests between them -------------------------------


@pytest.fixture
def in_a_place(monkeypatch) -> list[str]:
    """Every build takes 0.15 s of a place. The names of the monitors each one read."""
    monkeypatch.setattr(report_time, "FREE_PER_WINDOW_MS", 0)
    slow(monkeypatch, 0.15)
    built = []
    real = status_page.build_status_page

    def noted(*args: Any, **kwargs: Any) -> dict[str, Any]:
        page = real(*args, **kwargs)
        built.append(" ".join(each["name"] for each in page["monitors"]))
        return page

    monkeypatch.setattr(status_page, "build_status_page", noted)
    return built


def rested() -> None:
    cache.delete(status_page.REST)


def add_newer() -> None:
    create_monitor(None, name="newer", is_public=True)
    status_page.outdate()


def test_after_a_build_in_a_place_the_page_before_a_change_shows_for_a_while(
    shop, in_a_place
):
    visit()
    add_newer()

    assert [visit() for _ in range(3)] == [(200, ["shop"])] * 3
    assert in_a_place == ["shop"]

    rested()
    assert visit() == (200, ["newer", "shop"])


def test_a_build_in_any_process_needs_no_rest(shop):
    visit()
    add_newer()

    assert visit() == (200, ["newer", "shop"])


def test_the_rest_is_a_multiple_of_the_time_in_the_place_and_the_page_outlives_it(
    shop, in_a_place, redis_db, settings
):
    settings.CACHES = on_redis(settings, redis_db)
    settings.PULSE_STATUS_CACHE_SECONDS = 1

    visit()

    def left_s(ending: str) -> float:
        (key,) = redis_db.keys(f"*{ending}")
        ms: int = redis_db.pttl(key)
        return ms / 1000

    assert 0 < left_s(status_page.REST) <= status_page.REST_TIMES * 5
    assert (
        left_s(status_page.cache_key())
        >= left_s(status_page.REST) + status_page.KEPT_WHILE_BUILDING_S - 1
    )


def test_what_is_withdrawn_leaves_a_resting_page_at_once(scene, shop, in_a_place):  # noqa: F811
    create_monitor(None, name="other", is_public=True)
    visit()

    deleting(scene)

    assert visit() == (200, ["other"])


def test_a_build_stopped_at_the_deadline_is_not_started_again_at_once(
    shop, monkeypatch, caplog
):
    monkeypatch.setattr(report_time, "FREE_PER_WINDOW_MS", 0)
    monkeypatch.setattr(report_time, "DEADLINE_S", 0.1)
    slow(monkeypatch, 5)

    assert [visit() for _ in range(3)] == [(503, NOT_READY)] * 3
    assert caplog.messages.count("status_build_stopped") == 1

    rested()
    visit()
    assert caplog.messages.count("status_build_stopped") == 2


def test_who_gets_the_lock_after_a_build_was_stopped_does_not_start_another(
    shop, in_a_place, monkeypatch
):
    lock = at_once.the_only_status_build

    def after_the_others() -> Any:
        cache.set(status_page.REST, status_page.STOPPED, 60)
        return lock()

    monkeypatch.setattr(at_once, "the_only_status_build", after_the_others)

    assert visit() == (503, NOT_READY)
    assert in_a_place == []


@pytest.mark.parametrize(
    ("processes", "answer"), [(2, (503, NOT_READY)), (3, (200, ["shop"]))]
)
def test_builds_find_another_place_when_the_first_is_taken(
    shop, in_a_place, settings, processes, answer
):
    settings.WEB_CONCURRENCY = processes
    with every_place_held():
        assert visit() == answer


def test_with_several_places_builds_leave_one_to_the_others(shop, in_a_place, settings):
    settings.WEB_CONCURRENCY = 3
    with psycopg.connect(
        **connection.get_connection_params(), autocommit=True
    ) as another_build:
        another_build.execute("SELECT pg_advisory_lock(%s, 1)", [places.PROCESS_LOCK])

        assert visit() == (503, NOT_READY)
        with at_once.place_for_a_check_now():
            pass


# --- memory --------------------------------------------------------------------------


@pytest.mark.parametrize("known", [False, True])
def test_a_process_keeps_no_page_it_has_answered(shop, known):
    """Django REST framework's view and request hold each other until the garbage
    collector comes by, which is after a dozen visits: nothing large hangs from them."""
    etag = TenantClient("acme").get("/status")["ETag"]
    headers = {"if-none-match": etag} if known else {}
    view = StatusPageView.as_view()
    gc.collect()
    gc.disable()
    try:
        for _ in range(3):
            response = view(RequestFactory().get("/status", headers=headers))
            assert response.status_code == (304 if known else 200)
        del response
        left = [
            type(each).__name__
            for each in gc.get_objects()
            if issubclass(type(each), (HttpResponse, status_page.Kept))
        ]
    finally:
        gc.enable()

    assert left == []


# --- Redis ---------------------------------------------------------------------------


class Failing:
    """The cache, failing from its `after`th call on."""

    def __init__(self, after: int) -> None:
        self.calls, self.after = 0, after

    def __getattr__(self, name: str) -> Any:
        self.calls += 1
        if self.calls > self.after:
            raise RedisGone("Error 111 connecting to redis:6379")
        return getattr(cache, name)


@pytest.mark.parametrize("after", range(10))
def test_whenever_redis_goes_the_page_comes_from_postgres(shop, monkeypatch, after):
    monkeypatch.setattr(status_page, "cache", Failing(after))

    assert visit() == (200, ["shop"])


def test_without_redis_one_builds_and_the_others_are_asked_to_come_back(
    shop, monkeypatch
):
    monkeypatch.setattr(status_page, "cache", Failing(0))

    with a_build_under_way(monkeypatch) as finished:
        assert visit() == (503, NOT_READY)
        assert finished() == (200, ["shop"])


@pytest.mark.parametrize("lost", [status_page.GENERATION, status_page.CHANGE])
def test_a_token_redis_dropped_costs_a_build(shop, lost, django_assert_num_queries):
    visit()
    cache.delete(lost)

    assert not status_page.served_page().fresh
    assert visit() == (200, ["shop"])
    assert status_page.served_page().fresh


def test_on_a_real_redis_the_same(shop, redis_db, settings, monkeypatch):
    settings.CACHES = on_redis(settings, redis_db)
    assert visit() == (200, ["shop"])
    assert status_page.served_page().fresh
    (ttl,) = [
        redis_db.ttl(key) for key in redis_db.keys("*:fresh") if b"status:page" in key
    ]
    assert 0 < ttl <= settings.PULSE_STATUS_CACHE_SECONDS

    with transaction.atomic():
        status_page.withdraw()

    assert status_page.served_page() == status_page.Kept()
    assert visit() == (200, ["shop"])


def on_redis(settings, client: Any) -> dict[str, Any]:
    at = client.connection_pool.connection_kwargs
    return {
        **settings.CACHES,
        "default": {
            **settings.CACHES["default"],
            "BACKEND": "django.core.cache.backends.redis.RedisCache",
            "LOCATION": f"redis://{at['host']}:{at['port']}/{at['db']}",
        },
    }


# --- the hourly job ------------------------------------------------------------------


def hourly_job() -> None:
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr("django.utils.timezone.now", lambda: NOW)
        assert rollup.hourly() is not None


def test_the_hourly_job_between_any_two_statements_moves_no_figure(committed):
    """Ten days behind: it sums hours up, stores days, and deletes checks the figures
    have still to read."""
    for name in ("one", "two"):
        monitor = public(name, NOW - 95 * DAY, 21_600, contact=None)
        checked(monitor, NOW - 40 * DAY, NOW - 9 * DAY)
        checked(monitor, NOW - 9 * DAY, NOW, "down")
        # Slow ones among those it deletes: counted twice or not at all, they move the p95.
        Check.objects.filter(
            monitor=monitor, checked_at__range=(NOW - 10 * DAY, NOW - 7 * DAY)
        ).update(latency_ms=5_000)
    retention.roll_up(NOW - 10 * DAY)
    store_days(NOW - 10 * DAY)
    behind = daily.rolled_until()
    tables: tuple[Any, ...] = (Check, CheckHour, CheckDay)
    rows = [list(table.objects.all()) for table in tables]
    before = shown(Q())
    statements = 0

    def count(execute: Any, *of: Any) -> Any:
        nonlocal statements
        statements += 1
        return execute(*of)

    with connection.execute_wrapper(count):
        shown(Q())
    assert statements >= 6

    for turn in range(1, statements + 1):
        with connection.execute_wrapper(job_before(turn)):
            assert shown(Q()) == before, f"the job ran before statement {turn}"
        assert daily.rolled_until() == NOW.date() - DAY
        assert Check.objects.count() < len(rows[0])
        for table, saved in zip(tables, rows, strict=True):
            table.objects.all().delete()
            table.objects.bulk_create(saved)
        assert daily.rolled_until() == behind


def job_before(turn: int) -> Callable[..., Any]:
    asked = 0

    def wrapper(execute: Any, *of: Any) -> Any:
        nonlocal asked
        asked += 1
        if asked == turn:
            elsewhere(hourly_job)
        return execute(*of)

    return wrapper
