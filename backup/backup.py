"""backup: dumps Pulse's database on a schedule, and restores it.

    python3 backup.py serve                    the service: a dump at 02:00 UTC, then
                                               every PULSE_BACKUP_INTERVAL_HOURS
    python3 backup.py dump                     one dump now
    python3 backup.py list                     the dumps, oldest first, with time and size
    python3 backup.py export FOLDER            copy the dumps not yet there into FOLDER
    python3 backup.py import FILE              copy one dump in from elsewhere
    python3 backup.py check FILE [--keep]      restore into a new database, compare the
                                               row counts with Pulse's, drop it again;
                                               --keep leaves it for the next step
    python3 backup.py drop-check               drop the database check --keep left
    python3 backup.py restore FILE             Pulse's database is kept aside, and the
                                               dump restored into a new one
    python3 backup.py restore-undo             the kept database comes back
    python3 backup.py restore-done             the kept database is dropped
    python3 backup.py restore-tenant FILE ORG_ID [--confirm]
                                               the plan for one organization, by its
                                               public id; --confirm applies it
    python3 backup.py restore-tenant-undo ORG_ID
                                               that organization's restore taken back
    python3 backup.py health                   exit 1 while dumps fail, until one succeeds

It reaches Postgres through libpq's variables (PGHOST, PGUSER, PGPASSWORD,
PGDATABASE) and its tools: pg_dump, pg_restore, psql. The steps to follow:
docs/RESTORE.md. Why: docs/adr/0029-backups.md.
"""

import fcntl
import getpass
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import uuid
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager, suppress
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

DIRECTORY = Path("/backups")

FIRST_SLOT = datetime(1970, 1, 1, 2, tzinfo=UTC)
# The longest a sleep lasts before the wall clock is read again: a suspended host
# would otherwise wake late.
MAX_NAP_S = 60
# Without it pg_dump waits for ever for a table a migration holds.
DUMP_LOCK_WAIT = "300s"
# A hung connection would otherwise hold the schedule, and every restore, for ever.
DUMP_TIMEOUT_S = 3 * 3600
RETRY_S = 900
STALLED_INTERVALS = 2
# A heuristic, not a guarantee (docs/RESTORE.md): ids handed out after the dump
# are not handed out again unless more than this many were.
ID_GAP = 1_000_000
RESTORE_LOCK_TIMEOUT = "5s"
# orgs/template.py's: no signup creates an organization while one is restored.
CLONE_LOCK = 7_011_985
SHARED_TABLES = ("users", "organizations", "memberships")

NAME = re.compile(r"(?P<database>.+)-(?P<stamp>\d{8}T\d{6}Z)\.dump")
STAMP = "%Y%m%dT%H%M%SZ"


class Refused(Exception):
    """Something the operator has to put right first; the message says what."""


@dataclass(frozen=True)
class Setting:
    name: str
    default: int
    low: int
    high: int

    def read(self, environ: Mapping[str, str]) -> int:
        """Its value; blank counts as unset. Refused, naming it, outside its range."""
        raw = environ.get(self.name, "").strip()
        if not raw:
            return self.default
        try:
            value = int(raw)
        except ValueError:
            raise Refused(f"{self.name}={raw!r} is not a whole number") from None
        if not self.low <= value <= self.high:
            raise Refused(
                f"{self.name}={value} is out of range: {self.low} to {self.high}"
            )
        return value


INTERVAL_HOURS = Setting("PULSE_BACKUP_INTERVAL_HOURS", 24, 1, 168)
KEEP_DAYS = Setting("PULSE_BACKUP_KEEP_DAYS", 7, 1, 365)
NAME_MAX_LENGTH = 100


@dataclass(frozen=True)
class Operator:
    """Who restores, for Pulse's operator log (docs/adr/0044): the name given in
    PULSE_OPERATOR, else the login; and the login, PULSE_RAN_BY, which make passes
    from the host."""

    actor: str
    ran_by: str

    @classmethod
    def of(cls, environ: Mapping[str, str]) -> "Operator":
        ran_by = one_line(
            "PULSE_RAN_BY", environ.get("PULSE_RAN_BY") or getpass.getuser()
        )
        given = environ.get("PULSE_OPERATOR", "").strip()
        return cls(one_line("PULSE_OPERATOR", given) if given else ran_by, ran_by)


def one_line(name: str, value: str) -> str:
    value = value.strip()
    if not 1 <= len(value) <= NAME_MAX_LENGTH or not value.isprintable():
        raise Refused(f"{name}: 1 to {NAME_MAX_LENGTH} characters, on one line")
    return value


def operator_event(by: Operator, action: str, organization: str, changes: str) -> str:
    """The INSERT of one operator event, in the transaction of what it records.
    `organization` is a query giving the organization's id and slug, copied."""
    return f"""
INSERT INTO public.operator_events
    (actor, ran_by, action, organization_id, organization_slug, changes)
SELECT {literal(by.actor)}, {literal(by.ran_by)}, {literal(action)}, o.id, o.slug,
    {changes}
FROM ({organization}) o;
"""


def utcnow() -> datetime:
    return datetime.now(UTC)


def log(level: str, message: str, **fields: Any) -> None:
    line = {"time": utcnow().isoformat(), "level": level, "logger": "backup"}
    print(json.dumps({**line, "message": message, **fields}), flush=True)


# Dumps


@dataclass(frozen=True)
class Dump:
    path: Path
    started: datetime

    @property
    def size(self) -> int:
        return self.path.stat().st_size


def database() -> str:
    return os.environ["PGDATABASE"]


def dump_name(started: datetime) -> str:
    return f"{database()}-{started.strftime(STAMP)}.dump"


def started_at(name: str) -> datetime | None:
    """When the dump of that name started; None for a name no dump of this
    database has, an impossible time (31 November) included."""
    match = NAME.fullmatch(name)
    if not match or match["database"] != database():
        return None
    try:
        return datetime.strptime(match["stamp"], STAMP).replace(tzinfo=UTC)
    except ValueError:
        return None


def dumps(directory: Path) -> list[Dump]:
    """Every complete dump in the directory, oldest first."""
    found = []
    for path in directory.iterdir():
        started = started_at(path.name)
        if started and path.is_file():
            found.append(Dump(path, started))
    return sorted(found, key=lambda dump: dump.started)


@contextmanager
def exclusive(directory: Path) -> Iterator[None]:
    """One dump or restore at a time in this directory, across processes: a
    scheduled dump and a make target take turns, and the waiting one says so."""
    path = directory / ".lock"
    with path.open("a") as lock:
        if os.geteuid() == 0:  # export and import run as root: keep it the owner's
            owner = directory.stat()
            os.chown(path, owner.st_uid, owner.st_gid)
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            print(
                f"Waiting for a dump or restore in {directory} to finish...",
                file=sys.stderr,
                flush=True,
            )
            fcntl.flock(lock, fcntl.LOCK_EX)
        yield


def remove_partials(directory: Path) -> None:
    for path in directory.glob(".*.partial"):
        path.unlink()
        log("WARNING", f"removed {path.name}, left by a dump that did not finish")


def dump(
    directory: Path,
    keep_days: int,
    now: Callable[[], datetime] = utcnow,
    run: Callable[..., subprocess.CompletedProcess[str]] = subprocess.run,
) -> Dump | None:
    """One dump of the whole database, then the old ones removed. None: it failed,
    was logged, and nothing was removed."""
    with exclusive(directory):
        remove_partials(directory)
        started = now()
        while (directory / dump_name(started)).exists():  # two in the same second
            time.sleep(1)
            started = now()
        final = directory / dump_name(started)
        partial = directory / f".{final.name}.partial"
        clock = time.monotonic()
        try:
            result = run(
                [
                    "pg_dump",
                    "--format=custom",
                    "--no-password",
                    f"--lock-wait-timeout={DUMP_LOCK_WAIT}",
                    f"--file={partial}",
                ],
                capture_output=True,
                text=True,
                timeout=DUMP_TIMEOUT_S,
            )
            if result.returncode != 0:
                raise OSError(reason(result.stderr) or f"exit {result.returncode}")
            partial.chmod(0o600)
            fsync(partial)
            partial.rename(final)
            fsync(directory)
        except (OSError, subprocess.TimeoutExpired) as exc:
            if isinstance(exc, subprocess.TimeoutExpired):
                exc = OSError(f"timed out after {exc.timeout} s")
            partial.unlink(missing_ok=True)  # first: on a full disk it holds the room
            mark_failing(directory, started)
            kept = dumps(directory)
            log(
                "ERROR",
                f"dump failed: {exc}",
                file=final.name,
                last_good=kept[-1].path.name if kept else None,
            )
            return None
        finally:
            partial.unlink(missing_ok=True)
        made = Dump(final, started)
        failing_path(directory).unlink(missing_ok=True)
        log(
            "INFO",
            f"dump {final.name} written",
            file=final.name,
            bytes=made.size,
            duration_s=round(time.monotonic() - clock, 1),
        )
        prune(directory, keep_days, newest=made)
        return made


def reason(stderr: str) -> str:
    return " ".join(line.strip() for line in stderr.splitlines() if line.strip())[:500]


def fsync(path: Path) -> None:
    descriptor = os.open(path, os.O_RDONLY)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def prune(directory: Path, keep_days: int, newest: Dump) -> list[Path]:
    """Remove the dumps older than the newest one at least keep_days older than
    newest: one that far back always stays. Called only after a dump succeeded, so a
    run of failures removes nothing."""
    cutoff = newest.started - timedelta(days=keep_days)
    found = [d for d in dumps(directory) if d.path != newest.path]
    reaching_back = [d for d in found if d.started <= cutoff]
    removed = []
    for old in reaching_back[:-1]:
        try:
            old.path.unlink()
        except OSError as exc:
            log("ERROR", f"dump {old.path.name} not removed: {exc}", file=old.path.name)
            continue
        removed.append(old.path)
        log(
            "INFO",
            f"dump {old.path.name} removed: {keep_days} days kept",
            file=old.path.name,
        )
    return removed


def failing_path(directory: Path) -> Path:
    return directory / ".failing"


def mark_failing(directory: Path, at: datetime) -> None:
    """The first failure since the last good dump; a good dump removes it."""
    path = failing_path(directory)
    if path.exists():
        return
    try:
        write_record(path, {"since": at.isoformat()})
    except OSError as exc:
        log("ERROR", f"the failure could not be marked for the health check: {exc}")


def serving_path(directory: Path) -> Path:
    return directory / ".serving"


def recorded_time(path: Path) -> str | None:
    try:
        return str(json.loads(path.read_text())["since"])
    except (OSError, ValueError, KeyError):
        return None


def health(
    directory: Path,
    interval_hours: int = INTERVAL_HOURS.default,
    now: Callable[[], datetime] = utcnow,
) -> tuple[bool, str]:
    """Unhealthy from a failed dump until one succeeds, and when no dump was made for
    two intervals while the service ran: a schedule stopped without failing."""
    kept = dumps(directory)
    last = (
        f"the last good one is {kept[-1].path.name}"
        if kept
        else f"no dump in {directory}"
    )
    if failing_path(directory).exists():
        since = recorded_time(failing_path(directory)) or "an unknown time"
        return (
            False,
            f"dumps failing since {since}; {last}: make logs SERVICE=backup says why",
        )
    started = recorded_time(serving_path(directory))
    latest = [
        *([kept[-1].started] if kept else []),
        *([datetime.fromisoformat(started)] if started else []),
    ]
    stalled = timedelta(hours=STALLED_INTERVALS * interval_hours)
    if latest and now() - max(latest) > stalled:
        return (
            False,
            f"no dump for more than {STALLED_INTERVALS * interval_hours} h; {last}:"
            " make logs SERVICE=backup says what it waits for",
        )
    return True, "no dump has failed since the last good one"


# The schedule


def next_slot(now: datetime, interval_hours: int) -> datetime:
    """The first slot after now: 02:00 UTC plus whole intervals. With an interval
    that divides 24, 02:00 every day."""
    period = timedelta(hours=interval_hours)
    passed = (now - FIRST_SLOT) // period
    return FIRST_SLOT + (passed + 1) * period


def serve(
    directory: Path,
    interval_hours: int,
    keep_days: int,
    now: Callable[[], datetime] = utcnow,
    sleep: Callable[[float], None] = time.sleep,
    make_dump: Callable[[Path, int], Dump | None] = dump,
) -> None:
    """Dump on every slot, for ever. A failed dump is logged and tried again every
    RETRY_S until the next slot. A missed slot (the service was not running), or a
    last dump that failed, is made up at start."""
    upcoming = next_slot(now(), interval_hours)
    log(
        "INFO",
        f"backups every {interval_hours} h from 02:00 UTC, kept {keep_days} days; "
        f"next at {upcoming.isoformat()}",
    )
    write_record(serving_path(directory), {"since": now().isoformat()})

    def wait_until(moment: datetime) -> None:
        while (left := (moment - now()).total_seconds()) > 0:
            sleep(min(left, MAX_NAP_S))

    def attempt() -> None:
        while True:
            try:
                if make_dump(directory, keep_days) is not None:
                    return
            except Exception as exc:  # the schedule outlives any one dump
                log("ERROR", f"dump failed: {exc!r}")
                mark_failing(directory, now())
            retry = now() + timedelta(seconds=RETRY_S)
            if retry >= next_slot(now(), interval_hours):
                return
            wait_until(retry)

    found = dumps(directory)
    failed_last = failing_path(directory).exists()
    if failed_last:  # healthy while it tries again: up --wait does not fail on it
        failing_path(directory).unlink(missing_ok=True)
    if (
        failed_last
        or not found
        or now() - found[-1].started >= timedelta(hours=interval_hours)
    ):
        attempt()
    while True:
        wait_until(next_slot(now(), interval_hours))
        attempt()


def listing(directory: Path) -> str:
    found = dumps(directory)
    if not found:
        return f"No dumps in {directory} yet: make backup makes one now."
    lines = [
        f"{d.started:%Y-%m-%d %H:%M:%S} UTC  {megabytes(d.size):>10}  {d.path.name}"
        for d in found
    ]
    total = megabytes(sum(d.size for d in found))
    count = f"{len(found)} dump" + ("" if len(found) == 1 else "s")
    return "\n".join([*lines, f"{count}, {total}"])


def megabytes(size: int) -> str:
    if size < 1_000_000:
        return f"{size / 1000:.0f} kB"
    return f"{size / 1_000_000:.1f} MB"


# Copies elsewhere


def copy_file(source: Path, target: Path, owner: int, group: int) -> None:
    """Whole or not at all: under a temporary name, then renamed; mode 0600."""
    partial = target.with_name(f".{target.name}.partial")
    try:
        shutil.copyfile(source, partial)
        os.chown(partial, owner, group)
        partial.chmod(0o600)
        fsync(partial)
        partial.rename(target)
    finally:
        partial.unlink(missing_ok=True)


def export(directory: Path, target: Path) -> str:
    if not target.is_dir():
        raise Refused(f"No folder {target}")
    folder = target.stat()
    copied = []
    with exclusive(directory):
        for found in dumps(directory):
            there = target / found.path.name
            if there.exists() and there.stat().st_size == found.size:
                continue
            copy_file(found.path, there, folder.st_uid, folder.st_gid)
            copied.append(found.path.name)
    return f"{len(copied)} copied" + "".join(f"\n  {n}" for n in copied)


def import_dump(directory: Path, source: Path) -> str:
    """Copy one dump of this database into the directory, as if it had been made
    here. Refused if one of that name is there."""
    if not started_at(source.name) or not source.is_file():
        raise Refused(
            f"{source.name} is not a dump of {database()} "
            f"(named {database()}-<UTC time>.dump)"
        )
    target = directory / source.name
    with exclusive(directory):
        if target.exists():
            raise Refused(f"{target.name} is already in {directory}")
        owner = directory.stat()
        copy_file(source, target, owner.st_uid, owner.st_gid)
    return f"{target.name} imported: make backups lists it"


# Talking to Postgres

PSQL = ["psql", "-X", "-q", "-At", "-v", "ON_ERROR_STOP=1", "--no-password"]


def ident(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


def literal(text: str) -> str:
    return "'" + text.replace("'", "''") + "'"


def tool(args: Sequence[str], stdin: str | None = None) -> str:
    result = subprocess.run(
        [*args], input=stdin, capture_output=True, text=True, check=False
    )
    if result.returncode != 0:
        raise Refused(reason(result.stderr) or f"{args[0]} exited {result.returncode}")
    return result.stdout


def psql(sql: str, db: str, *, single_transaction: bool = False) -> str:
    """Run SQL in that database; unaligned rows, fields split by |."""
    args = list(PSQL)
    if single_transaction:
        args.append("--single-transaction")
    return tool([*args, "-d", db, "-f", "-"], stdin=sql)


def maintenance(sql: str) -> str:
    """For statements on whole databases, run from another one."""
    return psql(sql, "postgres")


def exists(db: str) -> bool:
    found = maintenance(f"SELECT 1 FROM pg_database WHERE datname = {literal(db)};")
    return found.strip() == "1"


def sessions(db: str) -> int:
    return int(
        maintenance(
            "SELECT count(*) FROM pg_stat_activity"
            f" WHERE datname = {literal(db)} AND pid <> pg_backend_pid();"
        )
    )


def create(db: str) -> None:
    maintenance(f"CREATE DATABASE {ident(db)};")


def drop(db: str, *, force: bool = False) -> None:
    """force: for the databases these commands make, which a killed run can leave
    with a server process still in it."""
    maintenance(
        f"DROP DATABASE IF EXISTS {ident(db)}" + (" WITH (FORCE);" if force else ";")
    )


def rename(db: str, to: str) -> None:
    maintenance(f"ALTER DATABASE {ident(db)} RENAME TO {ident(to)};")


def list_of(path: Path) -> str:
    return tool(["pg_restore", "--list", str(path)])


# Restores of the whole database


def dump_named(directory: Path, name: str) -> Path:
    """A dump of this database in this directory, by the name `make backups` lists."""
    path = directory / name
    if not started_at(name) or Path(name).name != name or not path.is_file():
        raise Refused(f"No dump {name!r} in {directory}: make backups lists them")
    return path


def restore_into(db: str, path: Path, *selection: str) -> None:
    """The dump, or the selected part of it, into a new database, not in one
    transaction (ADR 0029): on a failure the caller drops the database."""
    tool(
        [
            "pg_restore",
            "--exit-on-error",
            "--no-owner",
            "--no-privileges",
            "--no-password",
            *selection,
            "-d",
            db,
            str(path),
        ]
    )


COUNT_STATEMENTS = """
SELECT format('SELECT %L, count(*) FROM %I.%I', schemaname || '.' || tablename,
              schemaname, tablename)
FROM pg_tables WHERE schemaname NOT IN ('pg_catalog', 'information_schema')
ORDER BY schemaname, tablename;
"""


def row_counts(db: str) -> dict[str, int]:
    statements = psql(COUNT_STATEMENTS, db).split("\n")
    selects = [line for line in statements if line]
    if not selects:
        return {}
    # One statement per table, each its own transaction: one statement over every
    # table would hold a lock on each of them, and their indexes, at once.
    rows = psql("".join(f"{select};\n" for select in selects), db)
    counts = {}
    for row in rows.splitlines():
        table, count = row.rsplit("|", 1)
        counts[table] = int(count)
    return counts


def comparison(
    ours: Mapping[str, int], theirs: Mapping[str, int] | None, labels: tuple[str, str]
) -> str:
    """One line per table: its rows on each side, marked where they differ."""
    width = max([len("table"), *map(len, ours), *map(len, theirs or {})])
    left_w, right_w = (max(12, len(label)) for label in labels)
    lines = [f"{'table':<{width}}  {labels[0]:>{left_w}}  {labels[1]:>{right_w}}"]
    differ = 0
    tables = sorted(set(ours) | set(theirs or {}))
    for table in tables:
        left = ours.get(table)
        right = None if theirs is None else theirs.get(table)
        mark = ""
        if theirs is not None and left != right:
            differ += 1
            mark = "  differs"
        lines.append(
            f"{table:<{width}}  {count(left):>{left_w}}  {count(right):>{right_w}}{mark}"
        )
    if theirs is None:
        lines.append(f"{len(tables)} tables; no {labels[1]} database to compare with")
    else:
        lines.append(f"{len(tables)} tables, {differ} differ")
    return "\n".join(lines)


def count(rows: int | None) -> str:
    return "-" if rows is None else f"{rows:,}"


def organizations_in(db: str) -> dict[str, str]:
    """Each organization's schema, with the slug and public id it is known by."""
    try:
        rows = psql(
            "SELECT schema_name, slug, public_id FROM public.organizations"
            " WHERE schema_name <> 'public' ORDER BY id;",
            db,
        )
    except Refused:  # a database without them, or from before public ids
        return {}
    return {
        schema: f"{slug} ({public_id})"
        for schema, slug, public_id in (row.split("|") for row in rows.splitlines())
    }


def with_names(names: Mapping[str, str], table: str) -> str:
    lines = [f"{schema}  {label}" for schema, label in names.items()]
    return "\n".join([*lines, "", table]) if lines else table


def check_database() -> str:
    return f"{database()}_restore_check"


def kept_database() -> str:
    return f"{database()}_before_restore"


def restoring_database() -> str:
    return f"{database()}_restoring"


def advance_sequences(db: str, schemas: str) -> None:
    """Move every sequence of the schemas the condition (on n.nspname) selects
    ahead by ID_GAP."""
    psql(
        f"""
DO $$
DECLARE
    s text;
BEGIN
    FOR s IN SELECT format('%I.%I', n.nspname, c.relname) FROM pg_class c
             JOIN pg_namespace n ON n.oid = c.relnamespace
             WHERE c.relkind = 'S' AND {schemas} LOOP
        EXECUTE format('SELECT setval(%L, (SELECT last_value FROM %s) + {ID_GAP})', s, s);
    END LOOP;
END $$;
""",
        db,
    )


USER_SCHEMAS = "n.nspname NOT IN ('pg_catalog', 'information_schema', 'pg_toast')"


def check(directory: Path, name: str, *, keep: bool = False) -> str:
    """Restore the dump into a new database, compare its row counts with Pulse's
    now, then drop it. Pulse is not touched. keep: leave it, restored, for the step
    that opens its secrets with Pulse's key (make restore-check), which drops it
    with drop-check; a failed restore is dropped all the same."""
    path = dump_named(directory, name)
    target = check_database()
    with exclusive(directory):  # one restore at a time: the names are fixed
        drop(target, force=True)
        kept = False
        try:
            create(target)
            restore_into(target, path)
            restored, names = row_counts(target), organizations_in(target)
            kept = keep
        finally:
            if not kept:
                drop(target, force=True)
    source = None
    if exists(database()):
        source = row_counts(database())
        for schema, label in organizations_in(database()).items():
            names.setdefault(schema, f"{label}, only in {database()}")
    said = with_names(names, comparison(restored, source, (target, database())))
    return f"{said}\n\n{target} kept for the next step." if kept else said


def drop_check() -> str:
    drop(check_database(), force=True)
    return f"{check_database()} dropped."


def write_record(path: Path, record: Mapping[str, Any]) -> None:
    partial = path.with_name(path.name + ".partial")
    partial.write_text(json.dumps(record) + "\n")
    partial.chmod(0o600)
    fsync(partial)
    partial.rename(path)
    fsync(path.parent)


def restore_record(directory: Path) -> Path:
    return directory / ".restore.json"


def restore(directory: Path, name: str, say: Callable[[str], None] = print) -> str:
    """Pulse's database is renamed aside and the dump restored into a new one, renamed
    to Pulse's once complete. A failure or an interruption puts the old one back; a
    hard kill leaves no database at all, never a half-restored one."""
    path = dump_named(directory, name)
    db, kept, restoring = database(), kept_database(), restoring_database()
    with exclusive(directory):
        if exists(kept):
            raise Refused(
                f"{kept} is left from a restore before{restored_from(directory)}. "
                f"Keep the {db} Pulse runs on now and drop {kept}: make restore-done. "
                f"Or drop that {db}, with everything written to it since, and go back "
                f"to {kept}: make restore-undo"
            )
        renamed = exists(db)
        if renamed:
            if (others := sessions(db)) > 0:
                raise Refused(
                    f"{others} other connections to {db}: stop Pulse first (make down)"
                )
            rename(db, kept)
        try:
            drop(restoring, force=True)
            create(restoring)
            restore_into(restoring, path)
            advance_sequences(restoring, USER_SCHEMAS)
            psql("ANALYZE;", restoring)  # pg_restore leaves the planner no statistics
            rename(restoring, db)
        except BaseException:
            try:
                drop(restoring, force=True)
                if renamed:
                    rename(kept, db)
            except Exception as cleanup:
                print(
                    f"Could not put {kept} back ({cleanup}): make restore-undo",
                    file=sys.stderr,
                )
            raise
        before_it = (
            f"{kept} the database before it" if renamed else f"no {db} before it"
        )
        say(f"Restored: {db} is {name} now, {before_it}.")
        lines = []
        try:
            if renamed:
                write_record(
                    restore_record(directory),
                    {"dump": name, "restored_at": utcnow().isoformat()},
                )
            else:
                restore_record(directory).unlink(missing_ok=True)
        except OSError as exc:
            lines.append(
                f"Not recorded which dump it was ({exc}): make restore-undo and"
                " make restore-done work without it."
            )
        try:
            before = row_counts(kept) if renamed else None
            report = with_names(
                organizations_in(db), comparison(row_counts(db), before, (db, kept))
            )
            if renamed:
                report += "\n\n" + given_back(db, kept)
        except Exception as exc:  # restored already: only the report is missing
            report = f"The rows could not be compared: {exc}"
        return "\n".join([*lines, report])


ACCESS = """
SELECT format('%s, %s in %s', u.email, m.role, o.slug) FROM memberships m
    JOIN users u ON u.id = m.user_id JOIN organizations o ON o.id = m.organization_id
    ORDER BY 1;
"""


def given_back(db: str, kept: str) -> str:
    """The memberships the restored database has and the one before did not: access
    removed since the dump, back again."""
    try:
        back = set(psql(ACCESS, db).splitlines()) - set(psql(ACCESS, kept).splitlines())
    except Refused:  # the database before had no tables yet: a lost disk
        return f"No memberships in {kept} to compare with"
    if not back:
        return f"Access given back by the dump: none; every membership is in {kept} too"
    lines = "".join(f"\n  {line}" for line in sorted(back))
    return (
        f"Access given back by the dump, removed from {kept} since it was made:{lines}"
    )


def restored_from(directory: Path) -> str:
    path = restore_record(directory)
    if not path.is_file():
        return ""
    record = json.loads(path.read_text())
    return f" (from {record['dump']}, on {record['restored_at']})"


def restore_undo(directory: Path, *, confirm: bool) -> str:
    db, kept = database(), kept_database()
    with exclusive(directory):
        if not exists(kept):
            raise Refused(f"No {kept}: there is no restore to undo")
        what = (
            f"drops {db}, the database restored{restored_from(directory)}, with "
            f"everything written to it since, and renames {kept} back to {db}"
        )
        if not confirm:
            return f"This {what}. Nothing was changed. To do it, add CONFIRM=yes."
        for name in (db, kept):
            if exists(name) and (others := sessions(name)) > 0:
                raise Refused(
                    f"{others} other connections to {name}: stop Pulse first (make down)"
                )
        drop(restoring_database(), force=True)  # left by a restore that was killed
        drop(db)
        rename(kept, db)
        restore_record(directory).unlink(missing_ok=True)
    return f"Done: {db} is the database from before the restore again"


def restore_done(directory: Path, *, confirm: bool) -> str:
    kept = kept_database()
    with exclusive(directory):
        if not exists(kept):
            raise Refused(f"No {kept}: nothing to drop")
        if not exists(database()):
            raise Refused(f"No {database()}: make restore-undo to put {kept} back")
        if not confirm:
            return (
                f"This drops {kept}, the database from before the restore"
                f"{restored_from(directory)}: the restore can no longer be undone."
                " Nothing was changed. To do it, add CONFIRM=yes."
            )
        if (others := sessions(kept)) > 0:
            raise Refused(f"{others} other connections to {kept}")
        drop(kept)
        restore_record(directory).unlink(missing_ok=True)
    return f"Done: {kept} dropped; the restore can no longer be undone"


# Restoring one organization


@dataclass(frozen=True)
class DumpedOrganization:
    """The organization as the dump has it."""

    id: int
    public_id: str
    slug: str
    name: str

    @property
    def schema(self) -> str:
        return f"org_{self.id}"


@dataclass(frozen=True)
class Member:
    id: int
    role: str
    user_id: int | None
    email: str | None


@dataclass(frozen=True)
class Plan:
    dump: Dump
    org: DumpedOrganization
    members: Sequence[Member]
    row_there: bool
    users_missing: Sequence[int]
    conflicts: Sequence[str]

    def adds(self) -> dict[str, list[int]]:
        """The shared rows the restore inserts, by table."""
        if self.row_there:
            return {table: [] for table in SHARED_TABLES}
        return {
            "users": list(self.users_missing),
            "organizations": [self.org.id],
            "memberships": [member.id for member in self.members],
        }

    def __str__(self) -> str:
        org = self.org
        if self.row_there:
            shared = [
                f"its row is in {database()}: the organization, its memberships "
                "and accounts there stay as they are"
            ]
        else:
            kept = len({m.user_id for m in self.members if m.user_id}) - len(
                self.users_missing
            )
            shared = [
                "added from the dump with their ids: the organization, "
                f"{plural(len(self.members), 'membership')}, "
                f"{plural(len(self.users_missing), 'account')}; "
                f"{plural(kept, 'member account')} already in {database()}, "
                "left unchanged",
                *(f"    - {self.describe(member)}" for member in self.members),
            ]
        return "\n".join(
            [
                "Restoring one organization from a dump",
                f"  dump          {self.dump.path.name}, taken "
                f"{self.dump.started:%Y-%m-%d %H:%M:%S} UTC",
                f"  organization  {org.slug} {json.dumps(org.name)}, public id "
                f"{org.public_id}, id {org.id}, as the dump has it",
                f"  destination   the database {database()}",
                f"  schema        {org.schema}, from the dump",
                f"  shared rows   {shared[0]}",
                *shared[1:],
                f"  conflicts     {'none' if not self.conflicts else ''}".rstrip(),
                *(f"    - {conflict}" for conflict in self.conflicts),
            ]
        )

    def describe(self, member: Member) -> str:
        if member.user_id is None:
            return f"membership {member.id}, {member.role}, of an account purged since"
        account = (
            "comes back with the dump's password"
            if member.user_id in self.users_missing
            else f"is in {database()}"
        )
        return (
            f"membership {member.id}, {member.role}: {member.email}, whose account "
            f"{member.user_id} {account}"
        )


def counted(added: Mapping[str, Sequence[int]]) -> str:
    return ", ".join(
        plural(len(added[table]), noun)
        for table, noun in (
            ("organizations", "organization"),
            ("memberships", "membership"),
            ("users", "account"),
        )
    )


def plural(n: int, noun: str) -> str:
    return f"{n} {noun}" + ("" if n == 1 else "s")


def public_id_of(raw: str) -> str:
    try:
        return str(uuid.UUID(raw))
    except ValueError:
        raise Refused(
            f"{raw!r} is not a public id: ORG_ID is the organization_id of API "
            "answers, payloads and logs"
        ) from None


def tenant_record(directory: Path, public_id: str) -> Path:
    return directory / f".restore-tenant-{public_id}.json"


def scratch_database() -> str:
    return f"{database()}_restore_tenant"


def columns(db: str, table: str) -> list[str]:
    found = psql(
        "SELECT column_name FROM information_schema.columns"
        f" WHERE table_schema = 'public' AND table_name = {literal(table)}"
        " ORDER BY ordinal_position;",
        db,
    )
    return found.split()


def copy_out(db: str, query: str) -> str:
    """The rows of a query in COPY's text format, which loads back exactly."""
    return psql(f"COPY ({query}) TO STDOUT;", db)


def restore_tenant(
    directory: Path,
    name: str,
    public_id: str,
    *,
    confirm: bool,
    say: Callable[[str], None] = print,
    by: Operator | None = None,
) -> str:
    by = by or Operator.of(os.environ)
    path = dump_named(directory, name)
    public_id = public_id_of(public_id)
    db = database()
    with exclusive(directory):
        org, rows, members = shared_rows(path, name, public_id, db, scratch_database())
        if not re.search(rf"^\d+; \d+ \d+ SCHEMA - {org.schema} ", list_of(path), re.M):
            raise Refused(f"{name} holds no schema {org.schema}")
        plan = plan_of(db, path, org, rows, members)
        say(str(plan))
        if plan.conflicts:
            raise Refused(
                f"{plural(len(plan.conflicts), 'conflict')}: nothing was changed"
            )
        if not confirm:
            return "Nothing was changed. To apply this plan, add CONFIRM=yes."
        token = uuid.uuid4().hex
        record = {
            "dump": name,
            "public_id": public_id,
            "organization_id": org.id,
            "started_at": utcnow().isoformat(),
            "token": token,
        }
        # Before the transaction, so that a restore killed after its commit can be
        # undone too.
        record_path = tenant_record(directory, public_id)
        write_record(record_path, {**record, "pending": plan.adds()})
        output = run_restore_script(
            db,
            tenant_prelude(org.schema, rows),
            ["pg_restore", "--no-owner", "--no-privileges", f"--schema={org.schema}"],
            path,
            tenant_postlude(org.schema, token, restored_event(by, org, name)),
        )
        result = tenant_result(output)
        write_record(record_path, {**record, **result})
    added = counted(result["added"])
    return (
        f"Applied: {org.schema} restored from {name}; added to the shared tables: "
        f"{added}. Undo: make restore-tenant-undo ORG_ID={public_id}"
    )


def shared_rows(
    path: Path, name: str, public_id: str, db: str, scratch: str
) -> tuple[DumpedOrganization, dict[str, str], list[Member]]:
    """The organization, its rows of the shared tables in the dump as COPY text, and
    its members, read from a scratch database the dump's shared tables go into."""
    drop(scratch, force=True)
    try:
        create(scratch)
        restore_into(
            scratch,
            path,
            "--schema=public",
            *(f"--table={table}" for table in SHARED_TABLES),
        )
        for table in SHARED_TABLES:
            if columns(scratch, table) != columns(db, table):
                raise Refused(
                    f"{table} has other columns in {name} than in {db}: the dump "
                    "is from another version of Pulse. Restore it whole instead"
                )
        found = psql(
            "SELECT json_build_object('id', id, 'public_id', public_id, 'slug', slug,"
            " 'name', name, 'schema_name', schema_name) FROM organizations"
            f" WHERE public_id = {literal(public_id)};",
            scratch,
        )
        if not found:
            raise Refused(f"{name} has no organization with the public id {public_id}")
        row = json.loads(found)
        org = DumpedOrganization(row["id"], row["public_id"], row["slug"], row["name"])
        if row["schema_name"] != org.schema:
            raise Refused(
                f"{org.slug} is in the schema {row['schema_name']} in {name}, not "
                f"{org.schema}: the dump is from a version of Pulse before schemas "
                "named after ids. Restore it whole instead"
            )
        rows = {
            "organizations": copy_out(
                scratch, f"SELECT * FROM organizations WHERE id = {org.id}"
            ),
            "memberships": copy_out(
                scratch, f"SELECT * FROM memberships WHERE organization_id = {org.id}"
            ),
            "users": copy_out(
                scratch,
                "SELECT * FROM users WHERE id IN (SELECT user_id FROM memberships"
                f" WHERE organization_id = {org.id})",
            ),
        }
        found = psql(
            "SELECT json_build_object('id', m.id, 'role', m.role, 'user_id', m.user_id,"
            " 'email', u.email) FROM memberships m LEFT JOIN users u ON u.id = m.user_id"
            f" WHERE m.organization_id = {org.id} ORDER BY m.id;",
            scratch,
        )
        members = [Member(**json.loads(line)) for line in found.splitlines()]
    finally:
        drop(scratch, force=True)
    return org, rows, members


def temporary_tables(rows: Mapping[str, str]) -> str:
    """The dump's shared rows into temporary tables, gone at the transaction's end."""
    return "".join(
        f"CREATE TEMP TABLE restored_{table} (LIKE public.{table}) ON COMMIT DROP;\n"
        f"COPY pg_temp.restored_{table} FROM stdin;\n{data}\\.\n"
        for table, data in rows.items()
    )


ROW_THERE = """EXISTS (SELECT FROM public.organizations o
    JOIN pg_temp.restored_organizations r ON o.id = r.id AND o.public_id = r.public_id)"""


def conflicts(schema: str, *, schema_made: bool = False) -> str:
    """One row (rank, message) per conflict between the dump's rows and the running
    database. The members' only count when their organization's row is added."""
    return f"""
SELECT 1 AS rank, format('the schema %s exists in %s', {literal(schema)}, current_database())
    AS message WHERE {"FALSE" if schema_made else "TRUE"}
    AND EXISTS (SELECT FROM pg_namespace WHERE nspname = {literal(schema)})
UNION ALL
SELECT 2, format('organization %s (%s) has the id %s now', o.slug, o.public_id, o.id)
    FROM public.organizations o JOIN pg_temp.restored_organizations r
    ON o.id = r.id AND o.public_id <> r.public_id
UNION ALL
SELECT 3, format('organization %s, id %s, has the public id %s now', o.slug, o.id, o.public_id)
    FROM public.organizations o JOIN pg_temp.restored_organizations r
    ON o.public_id = r.public_id AND o.id <> r.id
UNION ALL
SELECT 4, format('the slug %s is organization %s''s now, id %s', o.slug, o.public_id, o.id)
    FROM public.organizations o JOIN pg_temp.restored_organizations r
    ON o.slug = r.slug AND o.id <> r.id AND o.public_id <> r.public_id
UNION ALL
SELECT 5, format('member account %s: its email belongs to account %s now', r.id, u.id)
    FROM public.users u JOIN pg_temp.restored_users r ON u.email = r.email AND u.id <> r.id
    WHERE NOT {ROW_THERE} AND NOT EXISTS (SELECT FROM public.users x WHERE x.id = r.id)
UNION ALL
SELECT 6, format('member account %s: its id belongs to another account now', r.id)
    FROM public.users u JOIN pg_temp.restored_users r
    ON u.id = r.id AND u.created_at <> r.created_at
    WHERE NOT {ROW_THERE}
UNION ALL
SELECT 7, format('membership %s: its id belongs to another membership now', r.id)
    FROM public.memberships m JOIN pg_temp.restored_memberships r ON m.id = r.id
    WHERE NOT {ROW_THERE}
"""


def plan_of(
    db: str,
    path: Path,
    org: DumpedOrganization,
    rows: Mapping[str, str],
    members: list[Member],
) -> Plan:
    output = psql(
        f"""
BEGIN;
SET LOCAL lock_timeout = {literal(RESTORE_LOCK_TIMEOUT)};
{temporary_tables(rows)}
SELECT 'conflict', message FROM ({conflicts(org.schema)}) c ORDER BY rank, message;
SELECT 'row_there', {ROW_THERE};
SELECT 'user_missing', r.id FROM pg_temp.restored_users r
    WHERE NOT EXISTS (SELECT FROM public.users u WHERE u.id = r.id) ORDER BY r.id;
ROLLBACK;
""",
        db,
    )
    found: dict[str, list[str]] = {}
    for line in output.splitlines():
        kind, _, value = line.partition("|")
        found.setdefault(kind, []).append(value)
    started = started_at(path.name)
    assert started is not None
    return Plan(
        dump=Dump(path, started),
        org=org,
        members=members,
        row_there=found["row_there"] == ["t"],
        users_missing=[int(i) for i in found.get("user_missing", [])],
        conflicts=found.get("conflict", []),
    )


def refuse_on_conflicts(schema: str, *, schema_made: bool = False) -> str:
    return f"""
DO $$
DECLARE
    found text;
BEGIN
    SELECT string_agg(message, '; ' ORDER BY rank, message) INTO found
        FROM ({conflicts(schema, schema_made=schema_made)}) c;
    IF found IS NOT NULL THEN
        RAISE EXCEPTION 'refused, nothing was changed: %', found;
    END IF;
END $$;
"""


def run_restore_script(
    db: str, prelude: str, restore_args: list[str], path: Path, postlude: str
) -> str:
    """prelude, then pg_restore's SQL streamed from the dump, then postlude, in one
    transaction of one psql session. Only a script sent whole is committed."""
    with (
        tempfile.TemporaryFile() as out,
        tempfile.TemporaryFile() as err,
        tempfile.TemporaryFile() as restore_err,
    ):
        session = subprocess.Popen(
            [*PSQL, "-d", db, "-f", "-"], stdin=subprocess.PIPE, stdout=out, stderr=err
        )
        source = subprocess.Popen(
            [*restore_args, "-f", "-", str(path)],
            stdout=subprocess.PIPE,
            stderr=restore_err,
        )
        assert session.stdin is not None and source.stdout is not None
        failed = ""
        sent_whole = False
        try:
            session.stdin.write(b"BEGIN;\n" + prelude.encode())
            session.stdin.flush()
            shutil.copyfileobj(source.stdout, session.stdin)
            if source.wait() == 0:
                session.stdin.write(postlude.encode() + b"\nCOMMIT;\n")
                session.stdin.close()
                sent_whole = True
            else:
                restore_err.seek(0)
                failed = "pg_restore failed: " + (
                    reason(restore_err.read().decode()) or f"exit {source.returncode}"
                )
        except BrokenPipeError:
            pass  # psql stopped at an error: its own message says which
        finally:
            if not sent_whole:
                # Killed, not left to read the end of its input: psql would end a COPY
                # there and go on. Without a COMMIT the server rolls everything back.
                session.kill()
                with suppress(BrokenPipeError):
                    session.stdin.close()
            source.kill()
            source.wait()
            code = session.wait()
        out.seek(0)
        err.seek(0)
        if failed or code != 0:
            raise Refused(
                failed or reason(err.read().decode()) or f"psql exited {code}"
            )
        return out.read().decode()


def tenant_prelude(schema: str, rows: Mapping[str, str]) -> str:
    return f"""
SET lock_timeout = {literal(RESTORE_LOCK_TIMEOUT)};
{temporary_tables(rows)}
{refuse_on_conflicts(schema)}
CREATE SCHEMA {ident(schema)};
"""


def restored_mark(token: str) -> str:
    """The schema's comment: whether a restore that may not have committed made it."""
    return f"restored by backup.py, {token}"


def restored_event(by: Operator, org: DumpedOrganization, name: str) -> str:
    added = (
        "SELECT coalesce(jsonb_object_agg(kind, ids), '{}') FROM (SELECT kind,"
        " jsonb_agg(id ORDER BY id) AS ids FROM pg_temp.restore_added GROUP BY kind) a"
    )
    return operator_event(
        by,
        "organization.restored_from_dump",
        f"SELECT {int(org.id)} AS id, {literal(org.slug)} AS slug",
        f"jsonb_build_object('dump', {literal(name)}, 'public_id',"
        f" {literal(org.public_id)}, 'added', ({added}))",
    )


def tenant_postlude(schema: str, token: str, event: str = "") -> str:
    """After the schema's SQL, which turns lock_timeout off: under Pulse's clone
    lock, the conflicts again, then the shared rows, then what was added."""
    inserts = "".join(
        f"WITH added AS (INSERT INTO public.{table} SELECT r.* FROM pg_temp.restored_{table} r"
        f" WHERE {condition} RETURNING id)"
        f" INSERT INTO pg_temp.restore_added SELECT {literal(table)}, id FROM added;\n"
        for table, condition in (
            ("organizations", "TRUE"),
            ("memberships", "TRUE"),
            ("users", "NOT EXISTS (SELECT FROM public.users u WHERE u.id = r.id)"),
        )
    )
    return f"""
SET lock_timeout = {literal(RESTORE_LOCK_TIMEOUT)};
SELECT pg_advisory_xact_lock({CLONE_LOCK});
{refuse_on_conflicts(schema, schema_made=True)}
CREATE TEMP TABLE restore_added (kind text, id bigint) ON COMMIT DROP;
DO $$
BEGIN
    IF {ROW_THERE} THEN
        DELETE FROM pg_temp.restored_organizations;
        DELETE FROM pg_temp.restored_memberships;
        DELETE FROM pg_temp.restored_users;
    END IF;
END $$;
{inserts}
{event}
DO $$
DECLARE
    t text;
    s text;
BEGIN
    -- setval is not transactional: a sequence is only ever moved forward.
    FOREACH t IN ARRAY ARRAY['users', 'organizations', 'memberships'] LOOP
        s := pg_get_serial_sequence('public.' || t, 'id');
        EXECUTE format('SELECT setval(%L, m) FROM (SELECT max(id) AS m FROM public.%I) x'
                       ' WHERE m >= (SELECT last_value FROM %s)', s, t, s);
    END LOOP;
END $$;
DO $$
DECLARE
    s text;
BEGIN
    FOR s IN SELECT format('%I.%I', n.nspname, c.relname) FROM pg_class c
             JOIN pg_namespace n ON n.oid = c.relnamespace
             WHERE c.relkind = 'S' AND n.nspname = {literal(schema)} LOOP
        EXECUTE format('SELECT setval(%L, (SELECT last_value FROM %s) + {ID_GAP})', s, s);
    END LOOP;
END $$;
COMMENT ON SCHEMA {ident(schema)} IS {literal(restored_mark(token))};
SELECT 'added', kind, id FROM pg_temp.restore_added ORDER BY 2, 3;
SELECT 'schema', oid FROM pg_namespace WHERE nspname = {literal(schema)};
"""


def tenant_result(output: str) -> dict[str, Any]:
    added: dict[str, list[int]] = {table: [] for table in SHARED_TABLES}
    result: dict[str, Any] = {"added": added}
    for line in output.splitlines():
        parts = line.split("|")
        if len(parts) == 3 and parts[0] == "added":
            added[parts[1]].append(int(parts[2]))
        elif len(parts) == 2 and parts[0] == "schema":
            result["schema_id"] = int(parts[1])
    return result


def restore_tenant_undo(
    directory: Path, public_id: str, *, confirm: bool, by: Operator | None = None
) -> str:
    """Drop the schema restore_tenant created, with what Pulse wrote to it since,
    and delete the shared rows it added. Refused when that schema or organization
    is no longer the one it restored, or when someone joined it since."""
    public_id = public_id_of(public_id)
    record_path = tenant_record(directory, public_id)
    with exclusive(directory):
        if not record_path.is_file():
            raise Refused(f"No restore of the organization {public_id} to undo")
        record = json.loads(record_path.read_text())
        organization_id = int(record["organization_id"])
        schema = f"org_{organization_id}"
        pending = "pending" in record
        if pending and not psql(
            f"SELECT 1 FROM pg_namespace WHERE nspname = {literal(schema)};", database()
        ):
            record_path.unlink()
            return (
                f"The restore of {public_id} started on {record['started_at']} did not "
                "commit: there is nothing to undo"
            )
        added = record["pending"] if pending else record["added"]
        what = (
            f"drops {schema}, restored from {record['dump']} on "
            f"{record['started_at']}, with everything written to it since, and "
            "deletes the shared rows that restore added: " + counted(added)
        )
        if not confirm:
            return f"This {what}. Nothing was changed. To do it, add CONFIRM=yes."
        event = operator_event(
            by or Operator.of(os.environ),
            "organization.restore_undone",
            f"SELECT id, slug FROM public.organizations WHERE id = {organization_id}",
            f"jsonb_build_object('dump', {literal(record['dump'])}, 'public_id',"
            f" {literal(public_id)}, 'deleted', {literal(json.dumps(added))}::jsonb)",
        )

        def ids(table: str) -> str:
            return ", ".join(str(int(i)) for i in added[table]) or "NULL"

        if pending:
            mark = literal(restored_mark(record.get("token", "")))
            same_schema = f"obj_description(oid, 'pg_namespace') = {mark}"
        else:
            same_schema = f"oid = {int(record['schema_id'])}"
        not_restored = literal(
            f"{schema} is not the schema restored from {record['dump']} on "
            f"{record['started_at']}: nothing was undone"
        )
        not_the_organization = literal(
            f"the organization {public_id} is not the one restored: nothing was undone"
        )
        psql(
            f"""
SET lock_timeout = {literal(RESTORE_LOCK_TIMEOUT)};
SELECT pg_advisory_xact_lock({CLONE_LOCK});
DO $$
DECLARE
    since text;
BEGIN
    IF NOT EXISTS (SELECT FROM pg_namespace WHERE nspname = {literal(schema)}
                   AND {same_schema}) THEN
        RAISE EXCEPTION '%', {not_restored};
    END IF;
    IF NOT EXISTS (SELECT FROM public.organizations WHERE id = {organization_id}
                   AND public_id = {literal(public_id)}) THEN
        RAISE EXCEPTION '%', {not_the_organization};
    END IF;
    SELECT string_agg(id::text, ', ' ORDER BY id) INTO since FROM public.memberships
        WHERE organization_id IN ({ids("organizations")})
        AND id NOT IN ({ids("memberships")});
    IF since IS NOT NULL THEN
        RAISE EXCEPTION 'memberships % joined it since the restore: nothing was undone',
            since;
    END IF;
END $$;
{event}
DROP SCHEMA {ident(schema)} CASCADE;
DELETE FROM public.memberships WHERE id IN ({ids("memberships")});
DELETE FROM public.organizations WHERE id IN ({ids("organizations")});
DELETE FROM public.users u WHERE id IN ({ids("users")})
    AND NOT EXISTS (SELECT FROM public.memberships m WHERE m.user_id = u.id);
""",
            database(),
            single_transaction=True,
        )
        record_path.unlink()
    return (
        f"Done: {schema} dropped, and the shared rows its restore added deleted: "
        + counted(added)
    )


# The command line


def main(argv: Sequence[str], environ: Mapping[str, str] = os.environ) -> int:
    os.umask(0o077)  # every file made here is the owner's alone: dumps hold everything
    command, *args = argv or ["serve"]
    # As PID 1 an unhandled SIGTERM is ignored. Stopping the service is normal (0);
    # any other command stopped halfway fails (143) after its clean-up has run.
    stopped = 0 if command == "serve" else 128 + signal.SIGTERM

    def stop(*_: object) -> None:
        signal.signal(signal.SIGTERM, signal.SIG_IGN)  # let the clean-up finish
        sys.exit(stopped)

    signal.signal(signal.SIGTERM, stop)
    try:
        if command == "serve":
            interval, keep = INTERVAL_HOURS.read(environ), KEEP_DAYS.read(environ)
            with exclusive(DIRECTORY):
                remove_partials(DIRECTORY)
                for leftover in (check_database(), scratch_database()):
                    drop(leftover, force=True)
            serve(DIRECTORY, interval, keep)
        elif command == "dump":
            return 0 if dump(DIRECTORY, KEEP_DAYS.read(environ)) else 1
        elif command == "health":
            healthy, said = health(DIRECTORY, INTERVAL_HOURS.read(environ))
            print(said)
            return 0 if healthy else 1
        else:
            print(run_command(command, args))
    except Refused as exc:
        if command == "serve":
            log("ERROR", f"backup not started: {exc}")
            return 2
        print(f"Refused: {exc}", file=sys.stderr)
        return 1
    return 0


CONFIRMED = ("restore-undo", "restore-done", "restore-tenant", "restore-tenant-undo")


def run_command(command: str, args: Sequence[str]) -> str:
    confirm = command in CONFIRMED and args[-1:] == ["--confirm"]
    if confirm:
        args = args[:-1]
    keep = command == "check" and args[-1:] == ["--keep"]
    if keep:
        args = args[:-1]
    commands: dict[str, tuple[int, Callable[..., str]]] = {
        "list": (0, lambda: listing(DIRECTORY)),
        "export": (1, lambda folder: export(DIRECTORY, Path(folder))),
        "import": (1, lambda file: import_dump(DIRECTORY, Path(file))),
        "check": (1, lambda name: check(DIRECTORY, name, keep=keep)),
        "drop-check": (0, drop_check),
        "restore": (1, lambda name: restore(DIRECTORY, name)),
        "restore-undo": (0, lambda: restore_undo(DIRECTORY, confirm=confirm)),
        "restore-done": (0, lambda: restore_done(DIRECTORY, confirm=confirm)),
        "restore-tenant": (
            2,
            lambda name, org_id: restore_tenant(
                DIRECTORY, name, org_id, confirm=confirm
            ),
        ),
        "restore-tenant-undo": (
            1,
            lambda org_id: restore_tenant_undo(DIRECTORY, org_id, confirm=confirm),
        ),
    }
    if command not in commands or len(args) != commands[command][0]:
        raise Refused(f"usage: see the top of {__file__}")
    return commands[command][1](*args)


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
