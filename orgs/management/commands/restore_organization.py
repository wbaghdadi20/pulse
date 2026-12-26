import re
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from typing import Any

from django.core.management.base import BaseCommand, CommandError, CommandParser

from accounts.management.commands._operator import add_operator_options, one_line, shown
from core import logs
from orgs import services
from orgs.errors import RestoreRefusal, RestoreRefused
from orgs.management.commands._onboarding import refusals, who
from orgs.onboarding import Operator

RUN_ID = re.compile(r"[A-Za-z0-9._:-]{1,64}")


class Command(BaseCommand):
    help = (
        "What restoring a deleted organization brings back, within its grace period "
        "and whoever owns it. With --confirm and the deletion's time the plan "
        "printed, restores it. For a request checked outside Pulse."
    )

    def add_arguments(self, parser: CommandParser) -> None:
        parser.add_argument("public_id")
        parser.add_argument(
            "--reason", required=True, help="Why, for the operator log; one line."
        )
        parser.add_argument("--confirm", action="store_true", help="Restore it.")
        parser.add_argument(
            "--deleted-at",
            help="The deletion to undo: deleted_at as the plan printed it. Needed "
            "with --confirm; a later deletion is refused.",
        )
        parser.add_argument(
            "--operation-id",
            help="This run's id in your own records, kept with what it changes; by "
            "default a new one.",
        )
        add_operator_options(parser)

    def handle(self, *args: Any, **options: Any) -> None:
        public_id = _public_id(options["public_id"])
        reason = one_line("--reason", options["reason"])
        deleted_at = _moment(options["deleted_at"])
        run_id = _run_id(options["operation_id"])
        by = who(options)
        if options["confirm"] and deleted_at is None:
            raise CommandError(
                "--confirm needs --deleted-at, as the plan without --confirm prints it."
            )
        token = logs.request_id.set(run_id)
        try:
            with refusals():
                if options["confirm"] and deleted_at is not None:
                    self._restore(public_id, deleted_at, reason, by, run_id)
                else:
                    self._plan(public_id, deleted_at)
        finally:
            logs.request_id.reset(token)

    def _plan(self, public_id: uuid.UUID, deleted_at: datetime | None) -> None:
        with self._not_deleted_is_fine():
            plan = services.plan_operator_restore(public_id, deleted_at=deleted_at)
            org = plan.organization
            assert org.deleted_at is not None and org.purge_after is not None
            self.stdout.write(
                f"Would restore {org} {shown(org.name)}, owner {shown(plan.owner_email)}, "
                f"{_counted(plan.members, 'member', 'members')}.\n"
                f"Deleted ({org.delete_reason}): deleted_at={_utc(org.deleted_at)}\n"
                f"Restorable until {_utc(org.purge_after)}.\n"
                f"{_counted(plan.deliveries_waiting, 'delivery', 'deliveries')} still "
                "waiting would be skipped, never sent.\n"
                "Nothing changed. To restore it, run this again with that deleted_at "
                "as DELETED_AT and CONFIRM=yes."
            )

    def _restore(
        self,
        public_id: uuid.UUID,
        deleted_at: datetime,
        reason: str,
        by: Operator,
        run_id: str,
    ) -> None:
        with self._not_deleted_is_fine():
            org, skipped = services.restore_by_operator(
                public_id, deleted_at=deleted_at, reason=reason, **by
            )
            self.stdout.write(
                f"Restored {org}: "
                f"{_counted(skipped, 'delivery', 'deliveries')} skipped. Run {run_id}."
            )

    @contextmanager
    def _not_deleted_is_fine(self) -> Iterator[None]:
        """Run twice, the second finds nothing to do: exit status 0."""
        try:
            yield
        except RestoreRefused as exc:
            if exc.outcome != RestoreRefusal.NOT_DELETED:
                raise
            self.stdout.write(str(exc))


def _public_id(given: str) -> uuid.UUID:
    try:
        return uuid.UUID(given)
    except ValueError:
        raise CommandError(
            f"{given!r} is not an organization's public id: the organization_id of "
            "API answers, payloads and logs."
        ) from None


def _moment(given: str | None) -> datetime | None:
    if given is None:
        return None
    try:
        at = datetime.fromisoformat(given)
    except ValueError:
        at = None
    if at is None or at.tzinfo is None:
        raise CommandError(
            f"--deleted-at {given!r}: deleted_at as the plan printed it, in full."
        )
    return at


def _run_id(given: str | None) -> str:
    if given is None:
        return str(uuid.uuid4())
    if RUN_ID.fullmatch(given) is None:
        raise CommandError(
            "--operation-id: 1 to 64 letters, digits, dots, colons, dashes or "
            "underscores."
        )
    return given


def _utc(at: datetime) -> str:
    return at.astimezone(UTC).isoformat()


def _counted(count: int, one: str, many: str) -> str:
    return f"{count} {one if count == 1 else many}"
