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
    python3 backup.py health                   exit 1 while dumps or their off-site copies
                                               fail, until one succeeds, or are late
    python3 backup.py offsite-init             make the off-site repository, once
    python3 backup.py offsite-list             the dumps off-site, oldest first
    python3 backup.py offsite-fetch NAME|latest
                                               bring one dump back from off-site
    python3 backup.py offsite-check            restic check of the off-site repository
    python3 backup.py offsite-unlock           remove the locks a stopped restic left

Every dump is copied off-site with restic when PULSE_BACKUP_OFFSITE_REPOSITORY is
set (.env.backup; docs/adr/0052-offsite-backups.md).

It reaches Postgres through libpq's variables (PGHOST, PGUSER, PGPASSWORD,
PGDATABASE) and its tools: pg_dump, pg_restore, psql. The steps to follow:
docs/RESTORE.md. Why: docs/adr/0029-backups.md.
"""

import fcntl
import getpass
import json
import os
import re
import select
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager, suppress
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import IO, Any
from urllib.parse import unquote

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
# orgs/purge.py's: migrate_all holds it while it migrates that organization's schema.
ORGANIZATION_LOCK = 7_011_989
# Tables, views and their kin: any of them in public would answer an unqualified name.
TABLE_KINDS = "('r', 'p', 'v', 'm', 'f')"
SHARED_TABLES = ("users", "organizations", "memberships")
# An account's own rows: a missing account comes back with them, under new ids. A dump
# from before second factors has no such tables (docs/adr/0056, D10).
ACCOUNT_TABLES = ("mfa_factors", "mfa_recovery_codes")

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


class LockWaitStopped(Exception):
    """exclusive() gave up waiting at its until."""


@contextmanager
def exclusive(
    directory: Path,
    name: str = ".lock",
    what: str = "a dump or restore",
    until: datetime | None = None,
    now: Callable[[], datetime] = utcnow,
) -> Iterator[None]:
    """One dump or restore at a time in this directory, across processes: a
    scheduled dump and a make target take turns, and the waiting one says so.
    With until, LockWaitStopped once it passes without the lock."""
    path = directory / name
    with path.open("a") as lock:
        if os.geteuid() == 0:  # export and import run as root: keep it the owner's
            owner = directory.stat()
            os.chown(path, owner.st_uid, owner.st_gid)
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            print(
                f"Waiting for {what} in {directory} to finish...",
                file=sys.stderr,
                flush=True,
            )
            if until is None:
                fcntl.flock(lock, fcntl.LOCK_EX)
            else:
                while True:
                    try:
                        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                        break
                    except BlockingIOError:
                        if now() >= until:
                            raise LockWaitStopped(what) from None
                        time.sleep(1)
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
    sync: Callable[[Path, datetime], bool] | None = None,
    off: tuple[str, str] | None = None,
) -> None:
    """Dump on every slot, for ever, and copy off-site after each dump when sync
    is given, never past the next slot; without it, log off once. A failed dump
    or copy is logged and tried again every RETRY_S until the next slot; a dump
    made is not made again for its copy. A missed slot (the service was not
    running), or a last dump or copy that failed, is made up at start."""
    upcoming = next_slot(now(), interval_hours)
    log(
        "INFO",
        f"backups every {interval_hours} h from 02:00 UTC, kept {keep_days} days; "
        f"next at {upcoming.isoformat()}",
    )
    if sync is None:
        log(*(off or ("WARNING", OFFSITE_OFF)))
    write_record(serving_path(directory), {"since": now().isoformat()})

    def wait_until(moment: datetime) -> None:
        while (left := (moment - now()).total_seconds()) > 0:
            sleep(min(left, MAX_NAP_S))

    def copied() -> bool:
        if sync is None:
            return True
        try:
            return sync(directory, next_slot(now(), interval_hours))
        except Exception as exc:  # the schedule outlives any one copy
            # Its type only: its text may hold what restic printed, unredacted.
            log("ERROR", f"offsite copy failed: {type(exc).__name__} in backup.py")
            mark_offsite_failing(
                directory, now(), "an error in backup.py: make logs SERVICE=backup"
            )
            return False

    def attempt(made: bool = False) -> None:
        while True:
            if not made:
                try:
                    made = make_dump(directory, keep_days) is not None
                except Exception as exc:  # the schedule outlives any one dump
                    log("ERROR", f"dump failed: {exc!r}")
                    mark_failing(directory, now())
            if copied() and made:
                return
            retry = now() + timedelta(seconds=RETRY_S)
            if retry >= next_slot(now(), interval_hours):
                return
            wait_until(retry)

    found = dumps(directory)
    failed_last = failing_path(directory).exists()
    if failed_last:  # healthy while it tries again: up --wait does not fail on it
        failing_path(directory).unlink(missing_ok=True)
    if sync is not None and offsite_state(directory).get("failing_since"):
        record_offsite(directory, failing_since=None, reason=None)
    due = (
        failed_last
        or not found
        or now() - found[-1].started >= timedelta(hours=interval_hours)
    )
    if due or sync is not None:
        attempt(made=not due)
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


# Off-site copies (docs/adr/0052-offsite-backups.md)

OFFSITE_KEEP_DAYS = Setting("PULSE_BACKUP_OFFSITE_KEEP_DAYS", 35, 0, 3650)
OFFSITE_PREFIX = "PULSE_BACKUP_OFFSITE_"
# Every remote kind restic 0.20 has, but rclone:, whose program the image lacks.
OFFSITE_KINDS = ("s3:", "rest:", "sftp:", "b2:", "azure:", "gs:", "swift:")
# Pulse's keys stay apart from the dumps (docs/adr/0046-destinations.md): one in
# backup's environment means .env.backup was made from .env.
PULSE_KEYS = (
    "PULSE_SECRETS_KEY",
    "PULSE_SECRETS_KEY_PREVIOUS",
    "DJANGO_SECRET_KEY",
    "PULSE_JWT_SECRET",
    "PULSE_WEBHOOK_SECRET",
    "PULSE_EMAIL_PASSWORD",
)
OFFSITE_OWN = frozenset(
    {"REPOSITORY", "PASSWORD", "KEEP_DAYS", "FETCH_ONLY", "SSH_KEY", "SSH_KNOWN_HOSTS"}
)
# restic's own names for its storages' credentials and places; each is set in
# .env.backup as PULSE_BACKUP_OFFSITE_<name>.
RESTIC_BACKEND = frozenset(
    {
        "AWS_ACCESS_KEY_ID",
        "AWS_SECRET_ACCESS_KEY",
        "AWS_SESSION_TOKEN",
        "AWS_DEFAULT_REGION",
        "RESTIC_REST_USERNAME",
        "RESTIC_REST_PASSWORD",
        "B2_ACCOUNT_ID",
        "B2_ACCOUNT_KEY",
        "AZURE_ACCOUNT_NAME",
        "AZURE_ACCOUNT_KEY",
        "AZURE_ACCOUNT_SAS",
        "AZURE_ENDPOINT_SUFFIX",
        "GOOGLE_PROJECT_ID",
        "GOOGLE_APPLICATION_CREDENTIALS",
        "OS_AUTH_URL",
        "OS_REGION_NAME",
        "OS_USERNAME",
        "OS_USER_ID",
        "OS_PASSWORD",
        "OS_TENANT_ID",
        "OS_TENANT_NAME",
        "OS_USER_DOMAIN_NAME",
        "OS_USER_DOMAIN_ID",
        "OS_PROJECT_NAME",
        "OS_PROJECT_DOMAIN_NAME",
        "OS_PROJECT_DOMAIN_ID",
        "OS_TRUST_ID",
        "OS_APPLICATION_CREDENTIAL_ID",
        "OS_APPLICATION_CREDENTIAL_NAME",
        "OS_APPLICATION_CREDENTIAL_SECRET",
        "OS_STORAGE_URL",
        "OS_AUTH_TOKEN",
        "ST_AUTH",
        "ST_USER",
        "ST_KEY",
    }
)
# Given as the file's content; restic is handed a path.
RESTIC_BACKEND_FILES = ("GOOGLE_APPLICATION_CREDENTIALS",)
OFFSITE_NEEDS = {
    "s3": ("AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY"),
    "sftp": ("SSH_KEY", "SSH_KNOWN_HOSTS"),
}
SECRET_NAME = re.compile(r"KEY|SECRET|TOKEN|PASSWORD|SAS|CREDENTIAL")
OFFSITE_TAG = "pulse-dump"
OFFSITE_TIMEOUT_S = 30 * 60
PRUNE_TIMEOUT_S = 60 * 60
PRUNE_EVERY = timedelta(hours=24)
OFFSITE_LATE = timedelta(hours=2)
RETRY_LOCK = "5m"
# restic's --time is read in the local time zone.
RESTIC_TIME = "%Y-%m-%d %H:%M:%S"
RESTIC_EXITS = {
    10: "no repository at the configured address: make backup-offsite-init",
    11: "the repository is locked by another restic",
    12: "wrong repository password",
}
OFFSITE_OFF = "off-site copy off: PULSE_BACKUP_OFFSITE_REPOSITORY is not set"
OFFSITE_FETCH_ONLY = (
    "off-site fetch only: PULSE_BACKUP_OFFSITE_FETCH_ONLY is true, so this machine"
    " lists and fetches and never writes to the repository"
)
TRUE_WORDS = ("true", "1", "yes", "on")
FALSE_WORDS = ("false", "0", "no", "off", "")
USERINFO = re.compile(r"(?<=://)[^/\s]*@")
SSH_SAID = "subprocess ssh: "
# What restic may still pass on of ssh's words after its own last line: what a pipe
# holds. A reason shows one line of it.
PIPE_HOLDS = 64 * 1024
# A refused host key makes ssh write 907 bytes.
SSH_ERRORS_KEPT = 4096


class OffsiteFailed(Refused):
    """A restic call that failed; the message is redacted."""


class OffsiteStopped(OffsiteFailed):
    """A restic call stopped at its deadline: the next dump comes first."""


class Tail:
    """The end of what others write to a pipe, read as they write it. The rest is
    thrown away: one that never stops costs no disk and no memory."""

    def __init__(self, pipe: int, keep: int) -> None:
        self.pipe, self.keep, self.kept = pipe, keep, b""
        self.ended, self.end = os.pipe()
        self.reader = threading.Thread(target=self.read, daemon=True)
        self.reader.start()

    def read(self) -> None:
        os.set_blocking(self.pipe, False)
        while True:
            ready, _, _ = select.select([self.pipe, self.ended], [], [])
            if self.ended in ready:
                # What was written before the end; not what a writer still adds.
                for _ in range(PIPE_HOLDS // self.keep):
                    self.take()
                return
            if self.take() == b"":
                return

    def take(self) -> bytes | None:
        try:
            read = os.read(self.pipe, self.keep)
        except BlockingIOError:
            return None
        self.kept = (self.kept + read)[-self.keep :]
        return read

    def close(self) -> None:
        if self.end >= 0:
            os.close(self.end)
            self.end = -1
            self.reader.join()
            os.close(self.ended)
            os.close(self.pipe)

    def text(self) -> str:
        self.close()
        return self.kept.decode(errors="replace")


RESTIC_RUNNING: set[subprocess.Popen[str]] = set()
# Docker's stop waits 10 s before it kills the container: less, together.
RESTIC_STOP_S = 8
SESSION_END_S = 1


def run_restic(
    args: Sequence[str], *, timeout: float, **kwargs: Any
) -> subprocess.CompletedProcess[str]:
    """subprocess.run, but a restic stopped by its timeout or by stop_restic() gets
    SIGTERM, on which it removes its lock: a killed one leaves a lock that holds
    every check and prune until a later copy removes it (offsite_sync). Of its
    errors only the end is kept, and no ssh it started outlives the call."""
    errors, writing = os.pipe()
    tail = Tail(errors, PIPE_HOLDS)
    try:
        try:
            kwargs |= {"stderr": writing, "start_new_session": True}
            process = subprocess.Popen(args, **kwargs)
        finally:
            os.close(writing)
        with process:
            RESTIC_RUNNING.add(process)
            try:
                stdout, _ = process.communicate(timeout=timeout)
            except BaseException:
                process.terminate()
                wait_or_kill(process)
                raise
            finally:
                end_session(process.pid)
                RESTIC_RUNNING.discard(process)
        return subprocess.CompletedProcess(
            args, process.returncode, stdout, tail.text()
        )
    finally:
        tail.close()


def wait_or_kill(process: subprocess.Popen[str]) -> None:
    try:
        process.wait(RESTIC_STOP_S)
    except subprocess.TimeoutExpired:
        process.kill()
        process.wait()


def end_session(leader: int) -> None:
    """Kill what a restic that has ended left running, and wait until it is gone.
    restic starts ssh in a process group of its own, so only their session tells
    whose it is."""
    deadline = time.monotonic() + SESSION_END_S
    while left := session_of(leader):
        for pid in left:
            with suppress(ProcessLookupError):
                os.kill(pid, signal.SIGKILL)
        if time.monotonic() > deadline:
            log("WARNING", f"still running after its restic ended: {left}")
            return
        time.sleep(0.01)


def session_of(leader: int) -> list[int]:
    """What still runs in its session, itself left out. One that has ended is
    collected: backup.py, its container's first process, inherits it from restic."""
    running = []
    for stat in Path("/proc").glob("[0-9]*/stat"):
        pid = int(stat.parent.name)
        try:
            # "pid (name) state ppid pgrp session ...": a name may hold spaces and ")".
            state, _, _, session = stat.read_text().rpartition(")")[2].split()[:4]
        except OSError:  # it ended while this looked
            continue
        if int(session) != leader or pid == leader:
            continue
        if state in "ZX":
            with suppress(ChildProcessError):
                os.waitpid(pid, os.WNOHANG)
        else:
            running.append(pid)
    return running


def stop_restic() -> None:
    """SIGTERM to every restic running, then wait for each while its pipes are
    still open: restic writes as it cleans up, and a closed pipe kills it before
    it removes its lock."""
    running = list(RESTIC_RUNNING)
    for process in running:
        process.terminate()
    for process in running:
        wait_or_kill(process)
        end_session(process.pid)


def stopped_at(
    until: datetime,
    now: Callable[[], datetime],
    run: Callable[..., subprocess.CompletedProcess[str]],
) -> Callable[..., subprocess.CompletedProcess[str]]:
    """run, with every call's timeout cut short so that none outlasts until."""

    def bounded(args: Sequence[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        left = (until - now()).total_seconds()
        if left <= 0:
            raise OffsiteStopped(f"stopped at {until.isoformat()}")
        cut = left < kwargs["timeout"]
        try:
            return run(args, **(kwargs | {"timeout": left} if cut else kwargs))
        except subprocess.TimeoutExpired:
            if cut:
                raise OffsiteStopped(f"stopped at {until.isoformat()}") from None
            raise

    return bounded


@dataclass(frozen=True)
class Offsite:
    """Where the dumps are copied, and the secrets to reach it, from .env.backup."""

    repository: str = field(repr=False)
    password: str = field(repr=False)
    keep_days: int = OFFSITE_KEEP_DAYS.default
    backend: Mapping[str, str] = field(default_factory=dict, repr=False)
    ssh_key: str = field(default="", repr=False)
    ssh_known_hosts: str = ""
    fetch_only: bool = False

    @classmethod
    def of(cls, environ: Mapping[str, str]) -> "Offsite | None":
        """None when no repository is set. Refused, naming the variable but never
        its value, for a configuration that cannot work."""
        for key in PULSE_KEYS:
            if key in environ:
                raise Refused(
                    f"{key} is one of Pulse's keys, kept apart from the dumps:"
                    f" .env.backup holds {OFFSITE_PREFIX}* settings only"
                )
        keep_days = OFFSITE_KEEP_DAYS.read(environ)
        given = {
            name.removeprefix(OFFSITE_PREFIX): value.strip()
            for name, value in environ.items()
            if name.startswith(OFFSITE_PREFIX)
        }
        unknown = sorted(given.keys() - OFFSITE_OWN - RESTIC_BACKEND)
        if unknown:
            raise Refused(
                f"{OFFSITE_PREFIX}{unknown[0]} is not a setting of the off-site copy"
            )
        repository, password = given.get("REPOSITORY", ""), given.get("PASSWORD", "")
        fetch_only = given.get("FETCH_ONLY", "").lower()
        if fetch_only not in TRUE_WORDS + FALSE_WORDS:
            raise Refused(f"{OFFSITE_PREFIX}FETCH_ONLY: true or false")
        if not repository:
            return None
        if not repository.startswith(OFFSITE_KINDS):
            raise Refused(
                f"{OFFSITE_PREFIX}REPOSITORY: a remote restic repository is needed"
                f" ({', '.join(OFFSITE_KINDS)})"
            )
        if not password:
            raise Refused(
                f"{OFFSITE_PREFIX}PASSWORD is needed with {OFFSITE_PREFIX}REPOSITORY"
            )
        kind = repository.split(":", 1)[0]
        for name in OFFSITE_NEEDS.get(kind, ()):
            if not given.get(name):
                raise Refused(
                    f"{OFFSITE_PREFIX}{name} is needed with a {kind}: repository"
                )
        backend = {
            name: value
            for name, value in given.items()
            if name in RESTIC_BACKEND and value
        }
        return cls(
            repository,
            password,
            keep_days,
            backend,
            given.get("SSH_KEY", ""),
            given.get("SSH_KNOWN_HOSTS", ""),
            fetch_only in TRUE_WORDS,
        )

    @contextmanager
    def prepared(
        self, directory: Path
    ) -> Iterator[tuple[dict[str, str], list[str], Tail | None]]:
        """restic's whole environment and options: these values, never restic's
        own variables from the container's; and the end of ssh's errors, with
        sftp:. Keys that ssh and Google's client read from files, and the pipe ssh
        writes its errors to, are there for this call only, outside the volume."""
        env = {
            "PATH": os.environ.get("PATH", "/usr/local/bin:/usr/bin:/bin"),
            "HOME": os.environ.get("HOME", "/var/lib/postgresql"),
            "TZ": "UTC",
            "RESTIC_REPOSITORY": self.repository,
            "RESTIC_PASSWORD": self.password,
            "RESTIC_CACHE_DIR": str(directory / ".restic-cache"),
        } | {
            name: value
            for name, value in self.backend.items()
            if name not in RESTIC_BACKEND_FILES
        }
        files = {
            name: self.backend[name]
            for name in RESTIC_BACKEND_FILES
            if self.backend.get(name)
        }
        if self.ssh_key:
            files |= {
                "key": one_per_line(self.ssh_key),
                "known_hosts": one_per_line(self.ssh_known_hosts),
            }
        if not files:
            yield env, [], None
            return
        with tempfile.TemporaryDirectory(prefix="restic-") as folder:
            written = {name: Path(folder) / name for name in files}
            for name, content in files.items():
                handle = os.open(
                    written[name], os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600
                )
                with os.fdopen(handle, "w") as file:
                    file.write(content)
            env |= {
                name: str(written[name])
                for name in RESTIC_BACKEND_FILES
                if name in written
            }
            if not self.ssh_key:
                yield env, [], None
                return
            pipe = Path(folder) / "ssh-errors"
            os.mkfifo(pipe, 0o600)
            ssh = [
                f"-E {pipe}",
                f"-i {written['key']}",
                f"-o UserKnownHostsFile={written['known_hosts']}",
                "-o StrictHostKeyChecking=yes",
                "-o BatchMode=yes",
                "-o IdentitiesOnly=yes",
            ]
            # Open for writing too: ssh never waits for a reader, nor ends the reading.
            ssh_errors = Tail(os.open(pipe, os.O_RDWR), SSH_ERRORS_KEPT)
            try:
                yield env, ["--option", f"sftp.args={' '.join(ssh)}"], ssh_errors
            finally:
                ssh_errors.close()

    def environment(self, directory: Path) -> dict[str, str]:
        with self.prepared(directory) as (env, _, _):
            return env

    def redact(self, text: str) -> str:
        userinfo = re.search(r"://([^/\s]*)@", self.repository)
        secrets = [
            self.password,
            *(
                value
                for name, value in self.backend.items()
                if SECRET_NAME.search(name)
            ),
        ]
        if userinfo:  # user:password, and its password alone, as given and decoded
            given = [userinfo[1], *userinfo[1].split(":", 1)[1:]]
            secrets += [*given, *map(unquote, given)]
        for secret in sorted(filter(None, secrets), key=len, reverse=True):
            text = text.replace(secret, "***")
        return USERINFO.sub("***@", text)


def one_per_line(content: str) -> str:
    """A key or known_hosts pasted on one line with \\n, or across lines in quotes:
    the file ssh reads."""
    if "\n" not in content:
        content = content.replace("\\n", "\n")
    return content.rstrip("\n") + "\n"


def restic(
    directory: Path,
    offsite: Offsite,
    *args: str,
    timeout: int = OFFSITE_TIMEOUT_S,
    run: Callable[..., subprocess.CompletedProcess[str]] = run_restic,
    stdout: IO[bytes] | None = None,
) -> str:
    """One restic call; its output, or OffsiteFailed with a redacted reason."""
    try:
        with offsite.prepared(directory) as (env, options, ssh_errors):
            result = run(
                ["restic", *options, *args],
                env=env,
                stdout=stdout if stdout is not None else subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                errors="replace",
                timeout=timeout,
            )
            ssh_said = ssh_errors.text() if ssh_errors else ""
    except subprocess.TimeoutExpired as exc:
        raise OffsiteFailed(f"timed out after {exc.timeout} s") from None
    except OSError as exc:
        raise OffsiteFailed(offsite.redact(str(exc))) from None
    if result.returncode != 0:
        said = RESTIC_EXITS.get(result.returncode) or restic_reason(
            result.stderr, ssh_said, offsite.redact
        )
        raise OffsiteFailed(said or f"restic exited {result.returncode}")
    return result.stdout or ""


def restic_reason(
    stderr: str | None, ssh_said: str, redact: Callable[[str], str]
) -> str:
    """restic's own reason, its last line, after its retries and advice; with
    sftp:, ssh's last line, from its own pipe (restic may exit before it has passed
    it on), and the server's, which restic passes on. Each redacted, then cut."""
    lines = [line.strip() for line in (stderr or "").splitlines() if line.strip()]
    fatal = [
        re.sub(r"^(Fatal: )+", "", line) for line in lines if line.startswith("Fatal:")
    ]
    said = (fatal or lines or [""])[-1]
    of_ssh = [line.strip() for line in ssh_said.splitlines() if line.strip()]
    of_server = [
        line.removeprefix(SSH_SAID) for line in lines if line.startswith(SSH_SAID)
    ]
    others = dict.fromkeys(of_ssh[-1:] + of_server[-1:])
    others.pop(said.removeprefix(SSH_SAID), None)
    said, *more = [redact(text)[:500] for text in (said, *others)]
    return f"{said} ({'; '.join(more)})" if more else said


@dataclass(frozen=True)
class Snapshot:
    id: str
    name: str
    path: str
    started: datetime
    size: int | None


def offsite_snapshots(
    directory: Path,
    offsite: Offsite,
    run: Callable[..., subprocess.CompletedProcess[str]] = run_restic,
) -> list[Snapshot]:
    """The dumps of this database off-site, oldest first; one per name, the
    newest snapshot where a dump was copied twice."""
    found: dict[str, Snapshot] = {}
    listed = restic(
        directory,
        offsite,
        "snapshots",
        "--json",
        "--no-lock",
        "--host",
        database(),
        "--tag",
        OFFSITE_TAG,
        run=run,
    )
    for snapshot in json.loads(listed or "[]") or []:
        for path in snapshot.get("paths") or []:
            started = started_at(Path(path).name)
            if started:
                summary = snapshot.get("summary") or {}
                found[Path(path).name] = Snapshot(
                    snapshot["id"],
                    Path(path).name,
                    path,
                    started,
                    summary.get("total_bytes_processed"),
                )
    return sorted(found.values(), key=lambda s: s.started)


def offsite_path(directory: Path) -> Path:
    return directory / ".offsite"


def offsite_state(directory: Path) -> dict[str, Any]:
    try:
        record = json.loads(offsite_path(directory).read_text())
    except (OSError, ValueError):
        return {}
    return record if isinstance(record, dict) else {}


OFFSITE_FIELDS = (
    "last_good",
    "last_good_at",
    "verified_at",
    "failing_since",
    "reason",
    "pruned_at",
    "prune_tried_at",
    "prune_failing_since",
    "prune_reason",
)


def record_offsite(directory: Path, **changes: Any) -> None:
    record = {field: None for field in OFFSITE_FIELDS}
    record |= {k: v for k, v in offsite_state(directory).items() if k in record}
    try:
        write_record(offsite_path(directory), record | changes)
    except OSError as exc:
        log("ERROR", f"the off-site state could not be recorded: {exc}")


def mark_offsite_failing(directory: Path, at: datetime, why: str) -> None:
    since = offsite_state(directory).get("failing_since") or at.isoformat()
    record_offsite(directory, failing_since=since, reason=why)


def offsite_upload(
    directory: Path,
    offsite: Offsite,
    dump: Dump,
    run: Callable[..., subprocess.CompletedProcess[str]] = run_restic,
) -> None:
    restic(
        directory,
        offsite,
        "backup",
        "--quiet",
        "--host",
        database(),
        "--tag",
        OFFSITE_TAG,
        "--time",
        dump.started.strftime(RESTIC_TIME),
        "--retry-lock",
        RETRY_LOCK,
        str(dump.path),
        run=run,
    )


def offsite_sync(
    directory: Path,
    offsite: Offsite,
    now: Callable[[], datetime] = utcnow,
    run: Callable[..., subprocess.CompletedProcess[str]] = run_restic,
    until: datetime | None = None,
) -> bool:
    """Copy the local dumps missing off-site, newest first, check the repository,
    and record the newest checked copy; then prune once a day. False: it failed,
    was logged and recorded, or it stopped at until, the next dump's time, to go
    on after it. Never changes a local dump."""
    if until is not None:
        run = stopped_at(until, now, run)
    try:
        with exclusive(directory, ".offsite.lock", "an off-site copy", until, now):
            return offsite_copy(directory, offsite, now, run)
    except LockWaitStopped:
        log(
            "WARNING",
            f"offsite copy stopped at {until.isoformat() if until else ''}: another"
            " copy held the volume; it goes on after the next dump",
        )
        return False


def offsite_copy(
    directory: Path,
    offsite: Offsite,
    now: Callable[[], datetime],
    run: Callable[..., subprocess.CompletedProcess[str]],
) -> bool:
    """offsite_sync's work, under its lock."""
    try:
        # restic never ignores a lock, however stale: a killed restic's would
        # hold every check until removed. unlock removes only stale ones.
        restic(directory, offsite, "unlock", run=run)
        there = {s.name for s in offsite_snapshots(directory, offsite, run)}
        local = dumps(directory)
        missing = [d for d in reversed(local) if d.path.name not in there]
        if offsite.keep_days and local:
            # Not sent again once forgotten there: PULSE_BACKUP_KEEP_DAYS may be longer.
            cutoff = local[-1].started - timedelta(days=offsite.keep_days)
            missing = [d for d in missing if d.started >= cutoff]
        for dump in missing:
            clock = time.monotonic()
            try:
                offsite_upload(directory, offsite, dump, run)
            except OffsiteFailed:
                if dump.path.exists():
                    raise
                log(
                    "INFO",
                    f"offsite {dump.path.name} skipped: removed from {directory}",
                    file=dump.path.name,
                )
                continue
            log(
                "INFO",
                f"offsite {dump.path.name} uploaded",
                file=dump.path.name,
                bytes=dump.size,
                duration_s=round(time.monotonic() - clock, 1),
            )
        restic(directory, offsite, "check", "--retry-lock", RETRY_LOCK, run=run)
        checked = offsite_snapshots(directory, offsite, run)
    except OffsiteStopped as exc:
        log("WARNING", f"offsite copy {exc}: it goes on after the next dump")
        return False
    except OffsiteFailed as exc:
        offsite_failed(directory, now(), str(exc), dumps(directory))
        return False
    if checked:
        record_offsite(
            directory,
            last_good=checked[-1].name,
            last_good_at=checked[-1].started.isoformat(),
            verified_at=now().isoformat(),
            failing_since=None,
            reason=None,
        )
    else:
        record_offsite(directory, failing_since=None, reason=None)
    if offsite.keep_days:
        offsite_forget(directory, offsite, now, run)
    return True


def offsite_failed(directory: Path, at: datetime, why: str, kept: list[Dump]) -> None:
    mark_offsite_failing(directory, at, why)
    log(
        "ERROR",
        f"offsite copy failed: {why}",
        file=kept[-1].path.name if kept else None,
        last_good=offsite_state(directory).get("last_good"),
    )


def offsite_forget(
    directory: Path,
    offsite: Offsite,
    now: Callable[[], datetime],
    run: Callable[..., subprocess.CompletedProcess[str]],
) -> None:
    """At most once a day: forget the copies older than keep_days before the
    newest, and free their space. A failure is logged and recorded; the copies
    are still fresh, so it does not make the service unhealthy."""
    tried = offsite_state(directory).get("prune_tried_at")
    if tried and now() - datetime.fromisoformat(tried) < PRUNE_EVERY:
        return
    record_offsite(directory, prune_tried_at=now().isoformat())
    try:
        said = restic(
            directory,
            offsite,
            "forget",
            "--json",
            "--quiet",
            "--host",
            database(),
            "--tag",
            OFFSITE_TAG,
            "--group-by",
            "host",
            "--keep-within",
            f"{offsite.keep_days}d",
            "--prune",
            "--retry-lock",
            RETRY_LOCK,
            timeout=PRUNE_TIMEOUT_S,
            run=run,
        )
    except OffsiteStopped as exc:
        log("WARNING", f"offsite pruning {exc}: it goes on after the next dump")
        return
    except OffsiteFailed as exc:
        since = offsite_state(directory).get("prune_failing_since")
        record_offsite(
            directory,
            prune_failing_since=since or now().isoformat(),
            prune_reason=str(exc),
        )
        log("ERROR", f"offsite pruning failed: {exc}")
        return
    groups = json.loads(said.splitlines()[0]) if said.strip() else []
    forgotten = sum(len(group.get("remove") or []) for group in groups)
    record_offsite(
        directory,
        pruned_at=now().isoformat(),
        prune_failing_since=None,
        prune_reason=None,
    )
    log(
        "INFO",
        f"offsite pruned: {forgotten} forgotten, {offsite.keep_days} days kept",
        forgotten=forgotten,
    )


def offsite_health(
    directory: Path,
    interval_hours: int = INTERVAL_HOURS.default,
    now: Callable[[], datetime] = utcnow,
    keep_days: int = OFFSITE_KEEP_DAYS.default,
) -> tuple[bool, str]:
    """Unhealthy from a failed copy until one succeeds, and when no copy was
    checked for an interval and two hours while the service ran."""
    record = offsite_state(directory)
    newest = record.get("last_good")
    pruning = []
    if not keep_days:
        pruning.append(
            f"off-site pruning off: PULSE_BACKUP_OFFSITE_KEEP_DAYS={keep_days}"
        )
    elif record.get("prune_failing_since"):
        pruning.append(
            f"off-site pruning failing since {record['prune_failing_since']}:"
            f" {record.get('prune_reason')}"
        )

    def said(first: str) -> str:
        return "\n".join([first, *pruning])

    if record.get("failing_since"):
        return (
            False,
            said(
                f"off-site copies failing since {record['failing_since']}:"
                f" {record.get('reason')}"
            ),
        )
    started = recorded_time(serving_path(directory))
    latest = [
        datetime.fromisoformat(moment)
        for moment in (record.get("last_good_at"), started)
        if moment
    ]
    late = timedelta(hours=interval_hours) + OFFSITE_LATE
    if latest and now() - max(latest) > late:
        hours = int(late.total_seconds() // 3600)
        return (
            False,
            said(
                f"off-site: no checked copy for more than {hours} h;"
                f" the newest is {newest or 'none'}"
            ),
        )
    if newest:
        return True, said(
            f"off-site: the newest checked copy is {newest} ({record['last_good_at']})"
        )
    return True, said("off-site: no copy yet")


def offsite_init(
    directory: Path,
    offsite: Offsite,
    run: Callable[..., subprocess.CompletedProcess[str]] = run_restic,
) -> str:
    restic(directory, offsite, "init", run=run)
    return (
        f"Off-site repository made at {offsite.redact(offsite.repository)}."
        " Keep its password with .env.backup in the secret store: without it no copy"
        " can be read."
    )


def offsite_check(
    directory: Path,
    offsite: Offsite,
    run: Callable[..., subprocess.CompletedProcess[str]] = run_restic,
) -> str:
    """restic check, as each copy runs it, recording nothing."""
    said = restic(directory, offsite, "check", "--retry-lock", RETRY_LOCK, run=run)
    return offsite.redact(said.strip())


def offsite_unlock(
    directory: Path,
    offsite: Offsite,
    run: Callable[..., subprocess.CompletedProcess[str]] = run_restic,
) -> str:
    """restic unlock: only locks of a restic gone or older than 30 minutes."""
    restic(directory, offsite, "unlock", run=run)
    return "Stale locks removed from the off-site repository."


def offsite_listing(
    directory: Path,
    offsite: Offsite,
    run: Callable[..., subprocess.CompletedProcess[str]] = run_restic,
) -> str:
    found = offsite_snapshots(directory, offsite, run)
    first = [OFFSITE_FETCH_ONLY] if offsite.fetch_only else []
    if not found:
        return "\n".join(
            [*first, "No dump off-site yet: make backup makes one and copies it."]
        )
    lines = [
        f"{s.started:%Y-%m-%d %H:%M:%S} UTC  "
        f"{megabytes(s.size) if s.size is not None else '?':>10}  {s.name}"
        for s in found
    ]
    return "\n".join(
        [*first, *lines, f"{len(found)} dump{'' if len(found) == 1 else 's'} off-site"]
    )


def offsite_fetch(
    directory: Path,
    offsite: Offsite,
    name: str,
    run: Callable[..., subprocess.CompletedProcess[str]] = run_restic,
) -> str:
    """Bring one dump back from off-site into the directory, whole or not at all,
    as if it had been made here. `latest`: the newest there."""
    if name != "latest" and (not started_at(name) or Path(name).name != name):
        raise Refused(
            f"{name} is not a dump of {database()} (named {database()}-<UTC time>.dump)"
        )
    with exclusive(directory):
        found = offsite_snapshots(directory, offsite, run)
        if name == "latest":
            if not found:
                raise Refused("no dump off-site yet")
            name = found[-1].name
        target = directory / name
        if target.exists():
            raise Refused(f"{name} is already in {directory}")
        wanted = [s for s in found if s.name == name]
        if not wanted:
            raise Refused(
                f"{name} is not in the off-site repository: make backups-offsite"
                " lists them"
            )
        partial = directory / f".{name}.partial"
        try:
            with partial.open("wb") as out:
                partial.chmod(0o600)
                restic(
                    directory,
                    offsite,
                    "dump",
                    "--no-lock",
                    wanted[0].id,
                    wanted[0].path,
                    run=run,
                    stdout=out,
                )
            fsync(partial)
            partial.rename(target)
            fsync(directory)
        finally:
            partial.unlink(missing_ok=True)
    return f"{name} fetched: make backups lists it"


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


# An ended membership has no user. is_active is read as JSON: a dump from before accounts
# could be deactivated has no such column.
ACCESS = """
SELECT format('%s, %s in %s', u.email, m.role, o.slug) FROM memberships m
    JOIN users u ON u.id = m.user_id JOIN organizations o ON o.id = m.organization_id
    WHERE coalesce((to_jsonb(u) ->> 'is_active')::boolean, TRUE)
    ORDER BY 1;
"""


def given_back(db: str, kept: str) -> str:
    """The memberships the restored database has and the one before did not: access
    removed since the dump, back again."""
    try:
        back = set(psql(ACCESS, db).split("\n")) - set(psql(ACCESS, kept).split("\n"))
    except Refused:  # the database before had no tables yet: a lost disk
        return f"No memberships in {kept} to compare with"
    if not back:
        return f"Access given back by the dump: none; every membership is in {kept} too"
    lines = "".join(f"\n  {shown(line)}" for line in sorted(back))
    return (
        f"Access given back by the dump, removed from {kept} since it was made:{lines}"
    )


def shown(stored: str) -> str:
    """An email may hold a terminal's escapes (in a quoted local part): printed as
    their codes, they can hide or forge nothing."""
    return "".join(
        c if c.isprintable() else c.encode("unicode_escape").decode() for c in stored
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
    factor_key: str | None = None
    ended: bool = False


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
                *self.second_factors(),
                f"  conflicts     {'none' if not self.conflicts else ''}".rstrip(),
                *(f"    - {conflict}" for conflict in self.conflicts),
            ]
        )

    def second_factors(self) -> list[str]:
        keys = [
            m.factor_key
            for m in self.members
            if m.factor_key and m.user_id in self.users_missing and not self.row_there
        ]
        if not keys:
            return []
        one = len(keys) == 1
        named = sorted(set(keys))
        return [
            f"  second factors {plural(len(keys), 'account')} "
            f"{'comes' if one else 'come'} back with {'its' if one else 'their'} own,"
            f" sealed with key {', '.join(named)}: {'it opens' if one else 'each opens'}"
            " only while PULSE_SECRETS_KEY or PULSE_SECRETS_KEY_PREVIOUS is that key."
            " Without it, the recovery codes still log in; a new factor needs make"
            " mfa-reset, once acksession has checked it is the person"
        ]

    def describe(self, member: Member) -> str:
        ended = ", ended" if member.ended else ""
        this = f"membership {member.id}, {member.role}{ended}"
        if member.email is None:
            return f"{this}, of an account purged since"
        if member.ended:
            return f"{this}: {shown(member.email)}, who gets no access and no account"
        account = (
            "comes back with the dump's password"
            + (" and second factor" if member.factor_key else "")
            if member.user_id in self.users_missing
            else f"is in {database()}"
        )
        return (
            f"{this}: {shown(member.email)}, whose account {member.user_id} {account}"
        )


def counted(added: Mapping[str, Sequence[int]]) -> str:
    counts = [
        plural(len(added[table]), noun)
        for table, noun in (
            ("organizations", "organization"),
            ("memberships", "membership"),
            ("users", "account"),
        )
    ]
    if factors := added.get("mfa_factors"):
        counts.append(plural(len(factors), "second factor"))
    return ", ".join(counts)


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
            *(f"--table={table}" for table in (*SHARED_TABLES, *ACCOUNT_TABLES)),
        )
        account_tables = [table for table in ACCOUNT_TABLES if columns(scratch, table)]
        for table in (*SHARED_TABLES, *account_tables):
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
            NAMED_ACCOUNTS: copy_out(
                scratch,
                "SELECT id, created_at FROM users WHERE id IN ("
                "SELECT unnest(ARRAY[invited_by_id, removed_by_id, former_user_id])"
                f" FROM memberships WHERE organization_id = {org.id}"
                f" UNION SELECT deleted_by_id FROM organizations WHERE id = {org.id})",
            ),
        }
        for table in ACCOUNT_TABLES:
            confirmed = (
                " AND confirmed_at IS NOT NULL" if table == "mfa_factors" else ""
            )
            rows[table] = (
                copy_out(
                    scratch,
                    f"SELECT * FROM {table} WHERE user_id IN (SELECT user_id FROM"
                    f" memberships WHERE organization_id = {org.id}){confirmed}",
                )
                if table in account_tables
                else ""
            )
        factor_keys = (
            dict(
                line.split("|", 1)
                for line in psql(
                    "SELECT user_id, key_id FROM mfa_factors"
                    " WHERE confirmed_at IS NOT NULL;",
                    scratch,
                ).splitlines()
            )
            if "mfa_factors" in account_tables
            else {}
        )
        found = psql(
            "SELECT json_build_object('id', m.id, 'role', m.role, 'user_id', m.user_id,"
            " 'email', u.email, 'ended', m.removed_at IS NOT NULL)"
            " FROM memberships m"
            " LEFT JOIN users u ON u.id = coalesce(m.user_id, m.former_user_id)"
            f" WHERE m.organization_id = {org.id} ORDER BY m.id;",
            scratch,
        )
        members = [
            Member(**row, factor_key=factor_keys.get(str(row["user_id"])))
            for row in map(json.loads, found.splitlines())
        ]
    finally:
        drop(scratch, force=True)
    return org, rows, members


# Accounts the organization's rows name without being its members': never restored.
NAMED_ACCOUNTS = "named_accounts"


def temporary_tables(rows: Mapping[str, str]) -> str:
    """The dump's shared rows into temporary tables, gone at the transaction's end."""
    columns_of = {NAMED_ACCOUNTS: "id bigint, created_at timestamptz"}
    return "".join(
        f"CREATE TEMP TABLE restored_{table}"
        f" ({columns_of.get(table, f'LIKE public.{table}')}) ON COMMIT DROP;\n"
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
UNION ALL
SELECT 0, format('organization %s was purged on %s: restoring one purged organization'
    ' is not supported', o.public_id, to_char(o.purged_at AT TIME ZONE 'UTC', 'YYYY-MM-DD'))
    FROM public.organizations o JOIN pg_temp.restored_organizations r
    ON o.id = r.id AND o.public_id = r.public_id
    WHERE o.purged_at IS NOT NULL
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

    def still_theirs(account: str) -> str:
        """The account of this id if it is the person the dump means, else NULL: an
        id may be missing, or another person's since."""
        return (
            "(SELECT u.id FROM public.users u JOIN pg_temp.restored_named_accounts n"
            f" ON n.id = u.id AND n.created_at = u.created_at WHERE u.id = {account})"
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
-- So may be who invited or removed a member, or was one (docs/adr/0029, amended
-- 2026-12-26).
UPDATE public.memberships m SET
    invited_by_id = {still_theirs("m.invited_by_id")},
    removed_by_id = {still_theirs("m.removed_by_id")},
    former_user_id = {still_theirs("m.former_user_id")}
    FROM pg_temp.restored_memberships r WHERE m.id = r.id;
-- A membership that ended since the dump stays ended: nothing in the schema may
-- name it, as the end of a membership leaves it (orgs/departures.py).
CREATE TEMP TABLE active_members ON COMMIT DROP AS
    SELECT m.id FROM public.memberships m JOIN public.users u ON u.id = m.user_id
    WHERE m.organization_id = {int(schema.removeprefix("org_"))}
    AND m.removed_at IS NULL AND u.is_active;
UPDATE {ident(schema)}.monitors SET contact_id = NULL WHERE contact_id IS NOT NULL
    AND contact_id NOT IN (SELECT id FROM pg_temp.active_members);
DELETE FROM {ident(schema)}.team_members
    WHERE membership_id NOT IN (SELECT id FROM pg_temp.active_members);
-- Who deleted it (docs/adr/0061): see still_theirs.
UPDATE public.organizations o SET deleted_by_id = {still_theirs("o.deleted_by_id")}
    FROM pg_temp.restored_organizations r WHERE o.id = r.id;
DO $$
DECLARE
    t text;
    named text;
BEGIN
    -- The account rows of the accounts just added, under new ids: an id may have
    -- been handed out again since the dump.
    FOREACH t IN ARRAY ARRAY[{", ".join(literal(t) for t in ACCOUNT_TABLES)}] LOOP
        SELECT string_agg(quote_ident(column_name), ', ' ORDER BY ordinal_position)
            INTO named FROM information_schema.columns
            WHERE table_schema = 'public' AND table_name = t AND column_name <> 'id';
        EXECUTE format(
            'WITH added AS (INSERT INTO public.%I (%s) SELECT %s FROM pg_temp.%I'
            ' WHERE user_id IN (SELECT id FROM pg_temp.restore_added'
            ' WHERE kind = ''users'') RETURNING id)'
            ' INSERT INTO pg_temp.restore_added SELECT %L, id FROM added',
            t, named, named, 'restored_' || t, t);
    END LOOP;
END $$;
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
    added: dict[str, list[int]] = {
        table: [] for table in (*SHARED_TABLES, *ACCOUNT_TABLES)
    }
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
    is no longer the one it restored, when someone joined it since, while
    migrate_all migrates it, or while public holds a table named as one of its."""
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
        being_migrated = literal(
            f"{schema} is being migrated: nothing was undone. Run it again once "
            "make migrate is done"
        )
        psql(
            f"""
SET lock_timeout = {literal(RESTORE_LOCK_TIMEOUT)};
SELECT pg_advisory_xact_lock({CLONE_LOCK});
DO $$
DECLARE
    since text;
    found text;
BEGIN
    IF NOT EXISTS (SELECT FROM pg_namespace WHERE nspname = {literal(schema)}
                   AND {same_schema}) THEN
        RAISE EXCEPTION '%', {not_restored};
    END IF;
    IF NOT EXISTS (SELECT FROM public.organizations WHERE id = {organization_id}
                   AND public_id = {literal(public_id)}) THEN
        RAISE EXCEPTION '%', {not_the_organization};
    END IF;
    IF NOT pg_try_advisory_xact_lock({ORGANIZATION_LOCK}, {organization_id}) THEN
        RAISE EXCEPTION '%', {being_migrated};
    END IF;
    -- orgs.checks.tenant_tables_in_public, with the schema's own tables as the tenant
    -- apps' (django_migrations is in every schema).
    SELECT string_agg(p.relname, ', ' ORDER BY p.relname) INTO found FROM pg_class p
        WHERE p.relnamespace = 'public'::regnamespace AND p.relkind IN {TABLE_KINDS}
        AND p.relname <> 'django_migrations'
        AND p.relname IN (SELECT t.relname FROM pg_class t
                          WHERE t.relnamespace = {literal(schema)}::regnamespace
                          AND t.relkind IN {TABLE_KINDS});
    IF found IS NOT NULL THEN
        RAISE EXCEPTION 'public holds %: nothing was undone', found;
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
DELETE FROM public.schema_releases WHERE schema_name = {literal(schema)};
DELETE FROM public.memberships WHERE id IN ({ids("memberships")});
DELETE FROM public.organizations WHERE id IN ({ids("organizations")});
DELETE FROM public.users u WHERE id IN ({ids("users")})
    AND NOT EXISTS (SELECT FROM public.memberships m WHERE u.id IN (m.user_id, m.former_user_id));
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
        stop_restic()
        sys.exit(stopped)

    signal.signal(signal.SIGTERM, stop)
    try:
        offsite, refused = Offsite.of(environ), None
    except Refused as exc:  # local dumps and restores go on without the copy
        offsite, refused = None, f"off-site settings refused: {exc}"
    try:
        if command == "serve":
            interval, keep = INTERVAL_HOURS.read(environ), KEEP_DAYS.read(environ)
            with exclusive(DIRECTORY):
                remove_partials(DIRECTORY)
                for leftover in (check_database(), scratch_database()):
                    drop(leftover, force=True)
            sync = None
            off = ("WARNING", OFFSITE_OFF)
            if refused:
                off = ("ERROR", f"{refused}; local dumps go on")
            elif offsite is not None and offsite.fetch_only:
                off = ("WARNING", OFFSITE_FETCH_ONLY)
            elif offsite is not None:
                copies_to = offsite
                log("INFO", f"off-site copies to {offsite.redact(offsite.repository)}")

                def sync(directory: Path, until: datetime) -> bool:
                    return offsite_sync(directory, copies_to, until=until)

            serve(DIRECTORY, interval, keep, sync=sync, off=off)
        elif command == "dump":
            return dump_command(KEEP_DAYS.read(environ), offsite, refused)
        elif command == "health":
            interval = INTERVAL_HOURS.read(environ)
            healthy, said = health(DIRECTORY, interval)
            copies_healthy, copies_said = (
                (False, refused)
                if refused
                else (True, OFFSITE_OFF)
                if offsite is None
                else (True, OFFSITE_FETCH_ONLY)
                if offsite.fetch_only
                else offsite_health(DIRECTORY, interval, keep_days=offsite.keep_days)
            )
            print(said)
            print(copies_said)
            return 0 if healthy and copies_healthy else 1
        else:
            print(run_command(command, args, offsite, refused))
    except Refused as exc:
        if command == "serve":
            log("ERROR", f"backup not started: {exc}")
            return 2
        print(f"Refused: {exc}", file=sys.stderr)
        return 1
    return 0


def dump_command(
    keep_days: int, offsite: Offsite | None, refused: str | None = None
) -> int:
    made = dump(DIRECTORY, keep_days) is not None
    if refused:
        print(
            f"{'The dump was made' if made else 'The dump failed'}; no off-site copy:"
            f" {refused}",
            file=sys.stderr,
        )
        return 1
    if offsite is None or offsite.fetch_only:
        return 0 if made else 1
    copied = offsite_sync(DIRECTORY, offsite)
    if made and copied:
        return 0
    failed = (
        "The dump was made; its off-site copy failed"
        if made
        else "The dump failed; the older dumps are copied off-site"
        if copied
        else "The dump and its off-site copy failed"
    )
    print(f"{failed}: make logs SERVICE=backup says why", file=sys.stderr)
    return 1


CONFIRMED = ("restore-undo", "restore-done", "restore-tenant", "restore-tenant-undo")


def run_command(
    command: str,
    args: Sequence[str],
    offsite: Offsite | None = None,
    refused: str | None = None,
) -> str:
    confirm = command in CONFIRMED and args[-1:] == ["--confirm"]
    if confirm:
        args = args[:-1]
    keep = command == "check" and args[-1:] == ["--keep"]
    if keep:
        args = args[:-1]

    def configured(writes: bool = False) -> Offsite:
        if refused:
            raise Refused(refused)
        if offsite is None:
            raise Refused(f"{OFFSITE_OFF} in .env.backup")
        if writes and offsite.fetch_only:
            raise Refused(
                f"{OFFSITE_PREFIX}FETCH_ONLY is true: this machine never writes to"
                " the off-site repository"
            )
        return offsite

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
        "offsite-init": (0, lambda: offsite_init(DIRECTORY, configured(True))),
        "offsite-list": (0, lambda: offsite_listing(DIRECTORY, configured())),
        "offsite-check": (0, lambda: offsite_check(DIRECTORY, configured(True))),
        "offsite-unlock": (0, lambda: offsite_unlock(DIRECTORY, configured(True))),
        "offsite-fetch": (
            1,
            lambda name: offsite_fetch(DIRECTORY, configured(), name),
        ),
    }
    if command not in commands or len(args) != commands[command][0]:
        raise Refused(f"usage: see the top of {__file__}")
    return commands[command][1](*args)


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
