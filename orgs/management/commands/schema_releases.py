from typing import Any

from django.core.management.base import BaseCommand, CommandError

from orgs import releases


class Command(BaseCommand):
    help = (
        "List the release that last migrated each schema (public, the template, "
        "every organization) and the newest that ever did, and fail naming each one "
        "not at this code's release, never recorded, or whose last migration did "
        "not finish. A deleted organization whose schema is gone is named, never a "
        "failure: migrate_all skips it. Changes nothing."
    )

    def handle(self, *args: Any, **options: Any) -> None:
        problems = 0
        for schema, name, recorded in releases.every_schema():
            problem = problem_of(recorded)
            problems += problem is not None
            release = recorded.release if recorded and recorded.release else "-"
            state = recorded.state if recorded else "-"
            line = f"{schema} ({name}): {release}, {state}"
            if recorded and recorded.newest_release not in ("", recorded.release):
                line = f"{line}, newest {recorded.newest_release}"
            self.stdout.write(f"{line}: {problem}" if problem else line)
        for schema, slug in releases.purged_organizations():
            self.stdout.write(f"{schema} ({slug}): deleted, its schema gone: skipped")
        if problems:
            raise CommandError(
                f"{problems} of them not at {releases.RELEASE}: run migrate_all with "
                "this release (README, Releases, Running one)"
            )


def problem_of(recorded: releases.Recorded | None) -> str | None:
    if recorded is None:
        return "never recorded"
    if not recorded.ready:
        return "its last migration did not finish"
    if recorded.release != releases.RELEASE:
        return f"not at {releases.RELEASE}"
    return None
