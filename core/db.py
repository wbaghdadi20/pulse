import time
from collections.abc import Callable, Iterable, Iterator
from contextlib import contextmanager
from datetime import datetime
from typing import TYPE_CHECKING, Any, TypeAlias

from django.db import (
    DEFAULT_DB_ALIAS,
    DatabaseError,
    IntegrityError,
    OperationalError,
    connection,
    connections,
    transaction,
)
from django.db.backends.base.base import BaseDatabaseWrapper
from django.db.models import (
    Aggregate,
    CharField,
    DateTimeField,
    Func,
    QuerySet,
)
from django.db.models.expressions import Combinable
from psycopg import errors, sql

# 57 ms a part on a million account events in memory (docs/adr/0069).
DELETED_AT_ONCE = 10_000


class PercentileDisc(Aggregate):
    """Postgres percentile_disc(fraction) WITHIN GROUP (ORDER BY expression): the
    nearest rank, always one of the values.

    Django has no built-in percentile aggregate. Unlike avg() or count(), this one
    takes the column in a WITHIN GROUP clause, so it needs its own SQL template.
    """

    function = "percentile_disc"
    # Django writes an aggregate's FILTER (WHERE ...) where %(filter)s is: without
    # it, a filter is dropped and its values are still sent.
    template = (
        "%(function)s(%(fraction)s) WITHIN GROUP (ORDER BY %(expressions)s)%(filter)s"
    )

    def __init__(
        self, expression: Combinable | str, fraction: float, **extra: Any
    ) -> None:
        if not 0 <= fraction <= 1:
            raise ValueError("fraction must be between 0 and 1")
        # float() guarantees only a number ever reaches the SQL template.
        super().__init__(expression, fraction=float(fraction), **extra)


class ClockTimestamp(Func):
    """clock_timestamp(), for a column's db_default: database_clock() in SQL."""

    function = "clock_timestamp"
    template = "%(function)s()"
    output_field = DateTimeField()


class JsonbTypeof(Func):
    """jsonb_typeof(value): 'object', 'array', 'string'... for a CHECK."""

    function = "jsonb_typeof"
    output_field = CharField()


def database_clock() -> datetime:
    """The database's clock now (clock_timestamp(), not now(), which is when the
    transaction began): the one clock that times written by different processes are
    compared on."""
    with connection.cursor() as cursor:
        cursor.execute("SELECT clock_timestamp()")
        now: datetime = cursor.fetchone()[0]
    return now


def violated_constraint(exc: IntegrityError) -> str | None:
    """Name of the database constraint behind an IntegrityError, if Postgres reported one.

    Django wraps the driver's error; psycopg's original is in __cause__ and carries
    the constraint name in .diag.
    """
    diag = getattr(exc.__cause__, "diag", None)
    return getattr(diag, "constraint_name", None)


class FixedCharField(CharField):
    def db_type(self, connection: Any) -> str:
        # char(n) under its other name. bulk_create casts to the type cut at "(":
        # a bare char is char(1) and truncates, a bare bpchar has no length.
        return f"bpchar({self.max_length})"


if TYPE_CHECKING:
    _NullableChar: TypeAlias = CharField[str | int | None, str | None]  # noqa: UP040
else:
    _NullableChar = CharField


class NullableFixedCharField(_NullableChar):
    """A FixedCharField whose column may be NULL: the type checker reads None."""

    db_type = FixedCharField.db_type


def check_at_each_statement(constraint: str) -> None:
    """Until the transaction ends, Postgres checks this deferred constraint at each
    statement instead of at the commit, where a violation would escape every
    service's try. Only this one: ALL would also change every other deferred
    constraint the transaction writes afterwards."""
    assert connection.in_atomic_block, "SET CONSTRAINTS lasts one transaction"
    with connection.cursor() as cursor:
        cursor.execute(
            sql.SQL("SET CONSTRAINTS {} IMMEDIATE")
            .format(sql.Identifier(constraint))
            .as_string()
        )


def delete_at_once(rows: QuerySet[Any]) -> int:
    """One DELETE, the database's own cascades included; no signal is sent.

    QuerySet.delete() reads every row first and sends pre_delete and post_delete
    for each: django-tenants receives both for every model. _raw_delete is what
    delete() itself runs when nothing listens.
    """
    return rows._raw_delete(rows.db)


def delete_in_parts(rows: QuerySet[Any], size: int = DELETED_AT_ONCE) -> int:
    """delete_at_once, `size` rows a statement, for rows whose number has no bound.
    Outside a transaction each part stays deleted: a run stopped on the way leaves
    the next one less to do. The outer DELETE has the condition too: Postgres checks
    only that one again on a row it waited for."""
    deleted = 0
    while part := delete_at_once(
        rows.filter(pk__in=rows.order_by().values("pk")[:size])
    ):
        deleted += part
        if part < size:
            break
    return deleted


def time_out_lock_waits(
    connection: BaseDatabaseWrapper, timeout_ms: int, *, transaction_only: bool
) -> None:
    """From now on, a statement on this connection that waits longer than timeout_ms
    for a lock fails: until the end of the transaction, or of the session."""
    with connection.cursor() as cursor:
        cursor.execute(
            "SELECT set_config('lock_timeout', %s, %s)",
            [f"{timeout_ms}ms", transaction_only],
        )


def time_out_idling(connection: BaseDatabaseWrapper, timeout_ms: int) -> None:
    """Until the transaction ends, Postgres ends this session, and frees its locks,
    once the client leaves it idle that long between two statements."""
    assert connection.in_atomic_block, "set_config(..., true) lasts one transaction"
    with connection.cursor() as cursor:
        cursor.execute(
            "SELECT set_config('idle_in_transaction_session_timeout', %s, true)",
            [f"{timeout_ms}ms"],
        )


def bound_statements_of_new_connections(timeout_s: int) -> None:
    """Every connection this process and its children open from now on cancels a
    statement that runs longer. Sent with the connection, so it costs no statement:
    a worker opens one for each task."""
    options = connections.settings[DEFAULT_DB_ALIAS]["OPTIONS"]
    given = options.get("options", "")
    options["options"] = f"{given} -c statement_timeout={timeout_s}s".strip()


@contextmanager
def statements_timed_out(
    connection: BaseDatabaseWrapper, timeout_ms: int
) -> Iterator[None]:
    """Within the block, transactions or not, a statement on this connection that
    runs longer than timeout_ms is cancelled; then the connection's own value is back."""
    with connection.cursor() as cursor:
        cursor.execute("SHOW statement_timeout")
        before = cursor.fetchone()[0]
        cursor.execute(
            "SELECT set_config('statement_timeout', %s, false)", [f"{timeout_ms}ms"]
        )
    try:
        yield
    finally:
        with connection.cursor() as cursor:
            cursor.execute(
                "SELECT set_config('statement_timeout', %s, false)", [before]
            )


def timed_out(exc: BaseException) -> bool:
    """Whether statement_timeout cancelled it, through Django's wrapping."""
    return _caused_by(exc, errors.QueryCanceled)


def time_out_statements(connection: BaseDatabaseWrapper, timeout_ms: int) -> None:
    """Until the transaction ends, a statement on this connection that runs longer
    than timeout_ms is cancelled."""
    assert connection.in_atomic_block, "set_config(..., true) lasts one transaction"
    with connection.cursor() as cursor:
        cursor.execute(
            "SELECT set_config('statement_timeout', %s, true)", [f"{timeout_ms}ms"]
        )


@contextmanager
def finished_within(connection: BaseDatabaseWrapper, seconds: float) -> Iterator[None]:
    """A transaction whose statements all end within `seconds`, counted together from
    its start; then TimeoutError. The connection's own timeout is back after it."""
    deadline = time.monotonic() + seconds
    limited = "SELECT set_config('statement_timeout', %s, true)"

    def bounded(execute: Callable[..., Any], *of: Any) -> Any:
        left_ms = int(1000 * (deadline - time.monotonic()))
        if left_ms < 1:  # 0 would be no limit
            raise TimeoutError
        connection.connection.execute(limited, [f"{left_ms}ms"])
        return execute(*of)

    try:
        with transaction.atomic(using=connection.alias):
            with connection.cursor() as cursor:
                cursor.execute("SHOW statement_timeout")
                before = cursor.fetchone()[0]
            # Not around atomic(): a transaction that failed takes no set_config().
            with connection.execute_wrapper(bounded):
                yield
            with connection.cursor() as cursor:
                cursor.execute(limited, [before])
    except DatabaseError as exc:
        if timed_out(exc):
            raise TimeoutError from exc
        raise


def lock_not_granted(exc: BaseException) -> bool:
    """Whether a lock_timeout ended it. Django wraps the driver's error, and a
    management command wraps Django's."""
    return _caused_by(exc, errors.LockNotAvailable)


def idled_too_long(exc: BaseException) -> bool:
    """Whether `time_out_idling` ended the session, through Django's wrapping."""
    return _caused_by(exc, errors.IdleInTransactionSessionTimeout)


def again_if_lost[T](
    connection: BaseDatabaseWrapper, work: Callable[[], T], pauses_s: Iterable[float]
) -> T:
    """What `work` returns, run again on a new connection, after each pause, when it
    failed because its own was lost or refused. It must be safe to repeat: a commit
    whose answer was lost may have happened."""
    for pause_s in pauses_s:
        used = None
        try:
            connection.ensure_connection()
            used = connection.connection
            return work()
        except OperationalError:
            # atomic() has replaced a dead connection by now; outside it, it is still there.
            same = used is not None and connection.connection is used
            if connection.in_atomic_block or (same and connection.is_usable()):
                raise
            connection.close()
            time.sleep(pause_s)
    return work()


def _caused_by(exc: BaseException, error: type[errors.Error]) -> bool:
    cause: BaseException | None = exc
    while cause is not None:
        if isinstance(cause, error):
            return True
        cause = cause.__cause__
    return False


# Only sessions that hold a connection now: a process between two requests or
# tasks holds none, so this backs up "every process stopped" without proving it.
# A copy of orgs/migrations/0006_schema_name_is_id.py's, which keeps its own.
_OTHER_SESSIONS = """
SELECT coalesce(nullif(application_name, ''), 'a client') || ' from '
    || coalesce(client_addr::text, 'the local socket')
FROM pg_stat_activity
WHERE datname = current_database() AND pid <> pg_backend_pid()
    AND backend_type = 'client backend'
"""


def other_sessions() -> list[str]:
    """Each other client connected to this database, as `<application> from <address>`."""
    with connection.cursor() as cursor:
        # Postgres keeps what pg_stat_activity showed for the rest of the transaction.
        cursor.execute("SELECT pg_stat_clear_snapshot()")
        cursor.execute(_OTHER_SESSIONS)
        return [row[0] for row in cursor.fetchall()]
