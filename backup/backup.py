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
    python3 backup.py restore-tenant FILE SLUG one organization, into the running database
    python3 backup.py restore-tenant-undo SLUG that organization's restore taken back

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
import tempfile
import time
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

DIRECTORY = Path("/backups")

# The schedule's origin: slots are 02:00 UTC plus whole intervals from this moment,
# so a restart never moves them.
FIRST_SLOT = datetime(1970, 1, 1, 2, tzinfo=UTC)
# The longest a sleep lasts before the wall clock is read again: a suspended host
# would otherwise wake late.
MAX_NAP_S = 60
# pg_dump gives up on any of the table locks it takes at its start after this long,
# instead of waiting for ever behind a migration: the dump fails, logged, retried.
DUMP_LOCK_WAIT = "300s"
# A failed dump is tried again this often until the next slot.
RETRY_S = 900
# After a restore every restored sequence moves ahead by this many ids, so an id
# handed out after the dump (an alert's, an account's) is never handed out again.
ID_GAP = 1_000_000
# Statements of a restore into the running database wait this long for a lock.
RESTORE_LOCK_TIMEOUT = "5s"
# Pulse's own clone lock (orgs/services.py, CLONE_LOCK): held while an organization
# is restored, so no signup creates one at the same moment.
CLONE_LOCK = 7_011_985
SHARED_TABLES = ("users", "organizations", "memberships")

NAME = re.compile(r"(?P<database>.+)-(?P<stamp>\d{8}T\d{6}Z)\.dump")
STAMP = "%Y%m%dT%H%M%SZ"
# orgs/slugs.py: 3 to 40 lowercase letters, digits and single hyphens, a letter first.
SLUG = re.compile(r"[a-z](?:-?[a-z0-9])+")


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
    """One JSON object per line on stdout, as Pulse's own processes log."""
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
    """A dump killed before it finished leaves its temporary file: never a dump."""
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
    """On disk before it is named, or renamed: a crash leaves no empty dump."""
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
        """Until one succeeds, or the next slot comes."""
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
    """Copy the dumps the target folder does not have yet into it, owned by the
    folder's owner."""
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
    """Run pg_restore or psql; its standard output, or Refused with its error."""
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
    """Connections to that database other than this one."""
    return int(
        maintenance(
            "SELECT count(*) FROM pg_stat_activity"
            f" WHERE datname = {literal(db)} AND pid <> pg_backend_pid();"
        )
    )


def create(db: str) -> None:
    maintenance(f"CREATE DATABASE {ident(db)};")


def drop(db: str) -> None:
    maintenance(f"DROP DATABASE IF EXISTS {ident(db)};")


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
    """Rows of every table in every schema of that database, by schema.table."""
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
        drop(target)
        try:
            create(target)
            restore_into(target, path)
            restored = row_counts(target)
        finally:
            drop(target)
    source = row_counts(database()) if exists(database()) else None
    return comparison(restored, source, (target, database()))


def restore(directory: Path, name: str) -> str:
    """Pulse's database is renamed aside, the dump restored into a new database,
    and that one renamed to Pulse's only once it is complete. A failure or an
    interruption puts the old one back; a hard kill leaves Pulse no database at all,
    never a half-restored one (make restore-undo then puts it back)."""
    path = dump_named(directory, name)
    db, kept, restoring = database(), kept_database(), restoring_database()
    with exclusive(directory):
        if exists(kept):
            raise Refused(
                f"{kept} is still there from a restore before: "
                "make restore-undo to go back to it, or make restore-done to drop it"
            )
        renamed = exists(db)
        if renamed:
            if (others := sessions(db)) > 0:
                raise Refused(
                    f"{others} other connections to {db}: stop Pulse first (make down)"
                )
            rename(db, kept)
        try:
            drop(restoring)
            create(restoring)
            restore_into(restoring, path)
            advance_sequences(restoring, USER_SCHEMAS)
            psql("ANALYZE;", restoring)  # pg_restore leaves the planner no statistics
            rename(restoring, db)
        except BaseException:
            try:
                drop(restoring)
                if renamed:
                    rename(kept, db)
            except Exception as cleanup:
                print(
                    f"Could not put {kept} back ({cleanup}): make restore-undo",
                    file=sys.stderr,
                )
            raise
        before = row_counts(kept) if renamed else None
        return comparison(row_counts(db), before, (db, kept))


def restore_undo(directory: Path) -> str:
    """Back to the database from before the restore. What Pulse wrote to the
    restored one since is dropped with it."""
    db, kept = database(), kept_database()
    with exclusive(directory):
        if not exists(kept):
            raise Refused(f"No {kept}: there is no restore to undo")
        for name in (db, kept):
            if exists(name) and (others := sessions(name)) > 0:
                raise Refused(
                    f"{others} other connections to {name}: stop Pulse first (make down)"
                )
        drop(restoring_database())  # left by a restore that was killed
        drop(db)
        rename(kept, db)
    return f"{db} is the database from before the restore again"


def restore_done(directory: Path) -> str:
    kept = kept_database()
    with exclusive(directory):
        if not exists(kept):
            raise Refused(f"No {kept}: nothing to drop")
        if not exists(database()):
            raise Refused(f"No {database()}: make restore-undo to put {kept} back")
        if (others := sessions(kept)) > 0:
            raise Refused(f"{others} other connections to {kept}")
        drop(kept)
    return f"{kept} dropped: the restore can no longer be undone"


# Restoring one organization


def schema_of(slug: str) -> str:
    """orgs/slugs.py's schema_name, for a slug its rules allow."""
    if not SLUG.fullmatch(slug) or not 3 <= len(slug) <= 40:
        raise Refused(f"{slug!r} is not an organization's slug")
    return "org_" + slug.replace("-", "_")


def tenant_record(directory: Path, slug: str) -> Path:
    return directory / f".restore-tenant-{slug}.json"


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


def restore_tenant(directory: Path, name: str, slug: str) -> str:
    """The organization's schema from the dump, into the running database. If its
    row in organizations is gone too, the row comes back with its memberships and
    those of their accounts that are missing, ids kept. If the row is there, the
    shared tables are not touched. One transaction; existing rows never change."""
    path = dump_named(directory, name)
    schema = schema_of(slug)
    db, scratch = database(), scratch_database()
    with exclusive(directory):
        if not re.search(rf"^\d+; \d+ \d+ SCHEMA - {schema} ", list_of(path), re.M):
            raise Refused(f"{name} holds no schema {schema}")
        if psql(f"SELECT 1 FROM pg_namespace WHERE nspname = {literal(schema)};", db):
            raise Refused(
                f"{schema} exists: only an organization whose schema is gone is restored"
            )
        rows = shared_rows(path, name, slug, db, scratch)
        output = run_restore_script(
            db,
            tenant_prelude(schema, slug, rows),
            ["pg_restore", "--no-owner", "--no-privileges", f"--schema={schema}"],
            path,
            tenant_postlude(schema, slug),
        )
        result = tenant_result(output)
        write_record(
            tenant_record(directory, slug),
            {"dump": name, "slug": slug, "restored_at": utcnow().isoformat(), **result},
        )
    added = result["added"]
    return f"{schema} restored from {name}; added to the shared tables: " + ", ".join(
        f"{len(ids)} {table}" for table, ids in added.items()
    )


def shared_rows(
    path: Path, name: str, slug: str, db: str, scratch: str
) -> dict[str, str]:
    """The organization's rows of the shared tables in the dump, as COPY text, read
    from a scratch database the dump's shared tables are restored into."""
    drop(scratch)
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
        in_org = f"SELECT id FROM organizations WHERE slug = {literal(slug)}"
        rows = {
            "organizations": copy_out(
                scratch, f"SELECT * FROM organizations WHERE slug = {literal(slug)}"
            ),
            "memberships": copy_out(
                scratch, f"SELECT * FROM memberships WHERE organization_id = ({in_org})"
            ),
            "users": copy_out(
                scratch,
                "SELECT * FROM users WHERE id IN (SELECT user_id FROM memberships"
                f" WHERE organization_id = ({in_org}))",
            ),
        }
    finally:
        drop(scratch)
    if not rows["organizations"]:
        raise Refused(f"{name} has no organization {slug}")
    return rows


def run_restore_script(
    db: str, prelude: str, restore_args: list[str], path: Path, postlude: str
) -> str:
    """prelude, then pg_restore's SQL streamed from the dump, then postlude, through
    one psql session in one transaction. If pg_restore fails, nothing commits."""
    with tempfile.TemporaryFile() as out, tempfile.TemporaryFile() as err:
        session = subprocess.Popen(
            [*PSQL, "--single-transaction", "-d", db, "-f", "-"],
            stdin=subprocess.PIPE,
            stdout=out,
            stderr=err,
        )
        source = subprocess.Popen(
            [*restore_args, "-f", "-", str(path)],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        assert session.stdin is not None and source.stdout is not None
        failed = ""
        try:
            session.stdin.write(prelude.encode())
            shutil.copyfileobj(source.stdout, session.stdin)
            if source.wait() != 0:
                failed = reason(source.communicate()[1].decode())
                # psql commits at the end of its input: an error stops it first.
                session.stdin.write(
                    b"DO $$ BEGIN RAISE EXCEPTION 'pg_restore failed'; END $$;\n"
                )
            else:
                session.stdin.write(postlude.encode())
        except BrokenPipeError:
            pass  # psql stopped at an error: its own message says which
        finally:
            session.stdin.close()
            source.kill()
            source.wait()
            code = session.wait()
        out.seek(0)
        err.seek(0)
        if code != 0 or failed:
            raise Refused(
                failed or reason(err.read().decode()) or f"psql exited {code}"
            )
        return out.read().decode()


def tenant_prelude(schema: str, slug: str, rows: Mapping[str, str]) -> str:
    """Before the schema's SQL: the dump's shared rows into temporary tables, the
    checks that refuse a restore, and the new schema."""
    loads = "".join(
        f"CREATE TEMP TABLE restored_{table} (LIKE public.{table}) ON COMMIT DROP;\n"
        f"COPY pg_temp.restored_{table} FROM stdin;\n{data}\\.\n"
        for table, data in rows.items()
    )
    return f"""
SET lock_timeout = {literal(RESTORE_LOCK_TIMEOUT)};
{loads}
{tenant_checks(schema, slug)}
CREATE SCHEMA {ident(schema)};
"""


def tenant_checks(schema: str, slug: str, *, schema_made: bool = False) -> str:
    """Refusals, run before the schema is loaded and again under the clone lock,
    once this transaction has made the schema."""
    return f"""
DO $$
DECLARE
    org_missing boolean := NOT EXISTS (
        SELECT FROM public.organizations o JOIN pg_temp.restored_organizations r
        ON o.id = r.id);
    ids text;
BEGIN
    IF {"FALSE" if schema_made else "TRUE"} AND EXISTS (
            SELECT FROM pg_namespace WHERE nspname = {literal(schema)}) THEN
        RAISE EXCEPTION '{schema} exists: only an organization whose schema is gone is restored';
    END IF;
    IF EXISTS (SELECT FROM public.organizations o JOIN pg_temp.restored_organizations r
               ON o.id <> r.id AND (o.slug = r.slug OR o.schema_name = r.schema_name)) THEN
        RAISE EXCEPTION 'another organization has the slug {slug} now';
    END IF;
    IF EXISTS (SELECT FROM public.organizations o JOIN pg_temp.restored_organizations r
               ON o.id = r.id AND (o.slug <> r.slug OR o.created_at <> r.created_at)) THEN
        RAISE EXCEPTION 'the id of {slug} belongs to another organization now';
    END IF;
    IF org_missing THEN
        SELECT string_agg(r.id::text, ', ') INTO ids FROM public.users u
            JOIN pg_temp.restored_users r ON u.email = r.email AND u.id <> r.id;
        IF ids IS NOT NULL THEN
            RAISE EXCEPTION 'the email of member account % belongs to another account now', ids;
        END IF;
        SELECT string_agg(r.id::text, ', ') INTO ids FROM public.users u
            JOIN pg_temp.restored_users r ON u.id = r.id AND u.created_at <> r.created_at;
        IF ids IS NOT NULL THEN
            RAISE EXCEPTION 'account id % belongs to another account now', ids;
        END IF;
        SELECT string_agg(r.id::text, ', ') INTO ids FROM public.memberships m
            JOIN pg_temp.restored_memberships r ON m.id = r.id;
        IF ids IS NOT NULL THEN
            RAISE EXCEPTION 'membership id % belongs to another membership now', ids;
        END IF;
    END IF;
END $$;
"""


def tenant_postlude(schema: str, slug: str) -> str:
    """After the schema's SQL (which turns lock_timeout off): under Pulse's clone
    lock, the checks again, then the shared rows, then what was added."""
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
{tenant_checks(schema, slug, schema_made=True)}
CREATE TEMP TABLE restore_added (kind text, id bigint) ON COMMIT DROP;
DO $$
BEGIN
    -- The organization's row is there: the running database's shared rows stand.
    IF EXISTS (SELECT FROM public.organizations o JOIN pg_temp.restored_organizations r
               ON o.id = r.id) THEN
        DELETE FROM pg_temp.restored_organizations;
        DELETE FROM pg_temp.restored_memberships;
        DELETE FROM pg_temp.restored_users;
    END IF;
END $$;
{inserts}
DO $$
DECLARE
    t text;
    s text;
BEGIN
    -- Restored ids may be past a sequence (a dump newer than the database). Only
    -- then is it moved: setval is not transactional, so never backwards.
    FOREACH t IN ARRAY ARRAY['users', 'organizations', 'memberships'] LOOP
        s := pg_get_serial_sequence('public.' || t, 'id');
        EXECUTE format('SELECT setval(%L, m) FROM (SELECT max(id) AS m FROM public.%I) x'
                       ' WHERE m > (SELECT last_value FROM %s)', s, t, s);
    END LOOP;
END $$;
DO $$
DECLARE
    s text;
BEGIN
    -- Ahead by ID_GAP: ids handed out in this schema after the dump stay unused.
    FOR s IN SELECT format('%I.%I', n.nspname, c.relname) FROM pg_class c
             JOIN pg_namespace n ON n.oid = c.relnamespace
             WHERE c.relkind = 'S' AND n.nspname = {literal(schema)} LOOP
        EXECUTE format('SELECT setval(%L, (SELECT last_value FROM %s) + {ID_GAP})', s, s);
    END LOOP;
END $$;
SELECT 'added', kind, id FROM pg_temp.restore_added ORDER BY 2, 3;
SELECT 'organization', id FROM pg_temp.restored_organizations
    UNION ALL SELECT 'organization', o.id FROM public.organizations o WHERE o.slug = {literal(slug)}
    LIMIT 1;
SELECT 'schema', oid FROM pg_namespace WHERE nspname = {literal(schema)};
"""


def tenant_result(output: str) -> dict[str, Any]:
    added: dict[str, list[int]] = {table: [] for table in SHARED_TABLES}
    result: dict[str, Any] = {"added": added}
    for line in output.splitlines():
        parts = line.split("|")
        if len(parts) == 3 and parts[0] == "added":
            added[parts[1]].append(int(parts[2]))
        elif len(parts) == 2 and parts[0] in ("organization", "schema"):
            result[f"{parts[0]}_id"] = int(parts[1])
    return result


def write_record(path: Path, record: Mapping[str, Any]) -> None:
    """Whole or not at all, readable by the service's user only."""
    partial = path.with_name(path.name + ".partial")
    partial.write_text(json.dumps(record) + "\n")
    partial.chmod(0o600)
    partial.rename(path)


def restore_tenant_undo(directory: Path, slug: str) -> str:
    """Take back what restore_tenant did: drop the schema it created, with what Pulse
    wrote to it since, and delete the shared rows it added. Refused when that schema
    or organization is no longer the one it restored."""
    schema = schema_of(slug)
    record_path = tenant_record(directory, slug)
    with exclusive(directory):
        if not record_path.is_file():
            raise Refused(f"No restore of {slug} to undo")
        record = json.loads(record_path.read_text())
        added = record["added"]

        def ids(table: str) -> str:
            return ", ".join(str(int(i)) for i in added[table]) or "NULL"

        psql(
            f"""
SET lock_timeout = {literal(RESTORE_LOCK_TIMEOUT)};
SELECT pg_advisory_xact_lock({CLONE_LOCK});
DO $$
BEGIN
    IF NOT EXISTS (SELECT FROM pg_namespace WHERE nspname = {literal(schema)}
                   AND oid = {int(record["schema_id"])}) THEN
        RAISE EXCEPTION '{schema} is not the schema restored from {record["dump"]} on {record["restored_at"]}: nothing undone';
    END IF;
    IF NOT EXISTS (SELECT FROM public.organizations WHERE slug = {literal(slug)}
                   AND id = {int(record["organization_id"])}) THEN
        RAISE EXCEPTION 'the organization {slug} is not the one restored: nothing undone';
    END IF;
END $$;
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
        f"{schema} dropped, with what was written to it since {record['restored_at']},"
        " and the shared rows its restore added deleted"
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


def run_command(command: str, args: Sequence[str]) -> str:
    commands: dict[str, tuple[int, Callable[..., str]]] = {
        "list": (0, lambda: listing(DIRECTORY)),
        "export": (1, lambda folder: export(DIRECTORY, Path(folder))),
        "import": (1, lambda file: import_dump(DIRECTORY, Path(file))),
        "check": (1, lambda name: check(DIRECTORY, name)),
        "restore": (1, lambda name: restore(DIRECTORY, name)),
        "restore-undo": (0, lambda: restore_undo(DIRECTORY)),
        "restore-done": (0, lambda: restore_done(DIRECTORY)),
        "restore-tenant": (2, lambda name, slug: restore_tenant(DIRECTORY, name, slug)),
        "restore-tenant-undo": (1, lambda slug: restore_tenant_undo(DIRECTORY, slug)),
    }
    if command not in commands or len(args) != commands[command][0]:
        raise Refused(f"usage: see the top of {__file__}")
    return commands[command][1](*args)


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
