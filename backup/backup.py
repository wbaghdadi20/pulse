"""backup: dumps Pulse's database on a schedule, and restores it.

    python3 backup.py serve                    the service: a dump at 02:00 UTC, then
                                               every PULSE_BACKUP_INTERVAL_HOURS
    python3 backup.py dump                     one dump now
    python3 backup.py list                     the dumps, oldest first, with time and size
    python3 backup.py export FOLDER            copy the dumps not yet there into FOLDER
    python3 backup.py import FILE              copy one dump in from elsewhere
    python3 backup.py check FILE               restore into a new database, compare the
                                               row counts with Pulse's, drop it again
    python3 backup.py restore FILE             Pulse's database is kept aside, and the
                                               dump restored into a new one
    python3 backup.py restore-undo             the kept database comes back
    python3 backup.py restore-done             the kept database is dropped

It reaches Postgres through libpq's variables (PGHOST, PGUSER, PGPASSWORD,
PGDATABASE) and its tools: pg_dump, pg_restore, psql. The steps to follow:
docs/RESTORE.md. Why: docs/adr/0029-backups.md.
"""

import fcntl
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import time
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager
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
RETRY_S = 900
# A heuristic, not a guarantee (docs/RESTORE.md): ids handed out after the dump
# are not handed out again unless more than this many were.
ID_GAP = 1_000_000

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


def dumps(directory: Path) -> list[Dump]:
    """Every complete dump in the directory, oldest first."""
    found = []
    for path in directory.iterdir():
        match = NAME.fullmatch(path.name)
        if match and path.is_file():
            started = datetime.strptime(match["stamp"], STAMP).replace(tzinfo=UTC)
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
            )
            if result.returncode != 0:
                raise OSError(reason(result.stderr) or f"exit {result.returncode}")
            partial.chmod(0o600)
            fsync(partial)
            partial.rename(final)
            fsync(directory)
        except OSError as exc:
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
        log(
            "INFO",
            f"dump {final.name} written",
            file=final.name,
            bytes=made.size,
            duration_s=round(time.monotonic() - clock, 1),
        )
        prune(directory, keep_days, now(), newest=made)
        return made


def reason(stderr: str) -> str:
    return " ".join(line.strip() for line in stderr.splitlines() if line.strip())[:500]


def fsync(path: Path) -> None:
    descriptor = os.open(path, os.O_RDONLY)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def prune(directory: Path, keep_days: int, now: datetime, newest: Dump) -> list[Path]:
    """Remove the dumps older than keep_days, never the newest. Called only after
    a dump succeeded, so a run of failures removes nothing."""
    cutoff = now - timedelta(days=keep_days)
    removed = []
    for old in dumps(directory):
        if old.started < cutoff and old.path != newest.path:
            old.path.unlink()
            removed.append(old.path)
            log(
                "INFO",
                f"dump {old.path.name} removed: older than {keep_days} days",
                file=old.path.name,
            )
    return removed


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
    RETRY_S until the next slot. A missed slot (the service was not running) is
    made up at start."""
    upcoming = next_slot(now(), interval_hours)
    log(
        "INFO",
        f"backups every {interval_hours} h from 02:00 UTC, kept {keep_days} days; "
        f"next at {upcoming.isoformat()}",
    )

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
            retry = now() + timedelta(seconds=RETRY_S)
            if retry >= next_slot(now(), interval_hours):
                return
            wait_until(retry)

    found = dumps(directory)
    if not found or now() - found[-1].started >= timedelta(hours=interval_hours):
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
    match = NAME.fullmatch(source.name)
    if not match or match["database"] != database() or not source.is_file():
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
    match = NAME.fullmatch(name)
    path = directory / name
    if (
        not match
        or Path(name).name != name
        or match["database"] != database()
        or not path.is_file()
    ):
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
    rows = psql(" UNION ALL ".join(selects) + ";", db)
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


def check(directory: Path, name: str) -> str:
    """Restore the dump into a new database, compare its row counts with Pulse's
    now, then drop it. Pulse is not touched."""
    path = dump_named(directory, name)
    target = check_database()
    with exclusive(directory):  # one restore at a time: the names are fixed
        drop(target, force=True)
        try:
            create(target)
            restore_into(target, path)
            restored, names = row_counts(target), organizations_in(target)
        finally:
            drop(target, force=True)
    source = None
    if exists(database()):
        source = row_counts(database())
        for schema, label in organizations_in(database()).items():
            names.setdefault(schema, f"{label}, only in {database()}")
    return with_names(names, comparison(restored, source, (target, database())))


def write_record(path: Path, record: Mapping[str, Any]) -> None:
    partial = path.with_name(path.name + ".partial")
    partial.write_text(json.dumps(record) + "\n")
    partial.chmod(0o600)
    fsync(partial)
    partial.rename(path)
    fsync(path.parent)


def restore_record(directory: Path) -> Path:
    return directory / ".restore.json"


def restore(directory: Path, name: str) -> str:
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
        write_record(
            restore_record(directory),
            {"dump": name, "restored_at": utcnow().isoformat()},
        )
        before = row_counts(kept) if renamed else None
        report = with_names(
            organizations_in(db), comparison(row_counts(db), before, (db, kept))
        )
        if renamed:
            report += "\n\n" + given_back(db, kept)
        return report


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
                drop(check_database(), force=True)
            serve(DIRECTORY, interval, keep)
        elif command == "dump":
            return 0 if dump(DIRECTORY, KEEP_DAYS.read(environ)) else 1
        else:
            print(run_command(command, args))
    except Refused as exc:
        if command == "serve":
            log("ERROR", f"backup not started: {exc}")
            return 2
        print(f"Refused: {exc}", file=sys.stderr)
        return 1
    return 0


CONFIRMED = ("restore-undo", "restore-done")


def run_command(command: str, args: Sequence[str]) -> str:
    confirm = command in CONFIRMED and args[-1:] == ["--confirm"]
    if confirm:
        args = args[:-1]
    commands: dict[str, tuple[int, Callable[..., str]]] = {
        "list": (0, lambda: listing(DIRECTORY)),
        "export": (1, lambda folder: export(DIRECTORY, Path(folder))),
        "import": (1, lambda file: import_dump(DIRECTORY, Path(file))),
        "check": (1, lambda name: check(DIRECTORY, name)),
        "restore": (1, lambda name: restore(DIRECTORY, name)),
        "restore-undo": (0, lambda: restore_undo(DIRECTORY, confirm=confirm)),
        "restore-done": (0, lambda: restore_done(DIRECTORY, confirm=confirm)),
    }
    if command not in commands or len(args) != commands[command][0]:
        raise Refused(f"usage: see the top of {__file__}")
    return commands[command][1](*args)


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
