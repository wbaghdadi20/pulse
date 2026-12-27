from typing import Any

import httpx
from django.conf import settings
from django.core.management.base import BaseCommand, CommandError
from django.db import transaction

from accounts.models import User
from core import mail
from monitors import routes
from monitors import services as monitors
from monitors.models import AlertRoute, Monitor
from notifications import services as notifications
from notifications.models import Destination
from orgs import lookup, members, services
from orgs.models import Membership, Organization
from orgs.policy import Actor, SecondFactor
from teams.models import Team, TeamMember, TeamRole

# Development only: these accounts and passwords are in the repository.
ORGANIZATIONS = [
    ("acme", "Acme", "owner@acme.test", "acme demo passphrase"),
    ("globex", "Globex", "owner@globex.test", "globex demo passphrase"),
]
# The demo organization: one account per kind of power (docs/design, Q9). Each is
# <name>@<slug>.test, password "<slug> <name> demo passphrase".
DEMO_ORG = "acme"
DEMO_TEAM = "ERP"
PEOPLE: list[tuple[str, Membership.Role, TeamRole | None]] = [
    ("admin", Membership.Role.ADMIN, None),
    ("lead", Membership.Role.MEMBER, TeamRole.LEAD),
    ("dev", Membership.Role.MEMBER, TeamRole.MEMBER),
    ("member", Membership.Role.MEMBER, None),
]
# The D10 demo: shop with and without its dependencies (docs/DEVELOPMENT.md,
# shop), the organization's own, created by its owner.
DEMO_MONITORS: list[dict[str, Any]] = [
    {
        "name": "shop",
        "url": "http://shop:8000/health",
        "timeout_s": 5,
        "interval_s": 10,
        "is_public": True,
        "team_id": None,
    },
    {
        "name": "shop deep",
        "url": "http://shop:8000/ht/",
        "timeout_s": 5,
        "interval_s": 30,
        "is_public": True,
        "team_id": None,
        "assertions": {
            "Database(alias='default')": "OK",
            "Redis(db=0, host='shop-redis', port=6379)": "OK",
        },
    },
]
TEAM_MONITOR: dict[str, Any] = {
    "name": "flaky",
    "url": "http://flaky:8000/",
    "timeout_s": 5,
    "interval_s": 30,
}
# Each organization's destinations, at the catcher (docs/DEVELOPMENT.md, catcher)
# and Mailpit.
CATCHER = "http://catcher:8000"


class Command(BaseCommand):
    help = (
        "Two development organizations with an owner each and a webhook, a Slack and "
        "an email destination at the catcher and Mailpit; in acme an admin, a lead "
        "and a member of team ERP and a member in no team, the shop monitors and "
        "flaky."
    )

    def handle(self, *args: Any, **options: Any) -> None:
        # Known accounts with known passwords: never in a deployment.
        if not settings.DEBUG:
            raise CommandError("Development only: DJANGO_DEBUG is off.")
        for slug, name, email, password in ORGANIZATIONS:
            owner = self._organization(slug, name, email, password)
            self.stdout.write(f"/t/{slug}/  owner {email}  password {password!r}")
            self._destinations(owner)
            if slug == DEMO_ORG:
                self._demo(owner)

    @staticmethod
    @transaction.atomic
    def _organization(slug: str, name: str, email: str, password: str) -> Membership:
        org = lookup.routable(slug) or services.create_organization(
            name, slug, by="seed_demo"
        )
        return _member(org, email, password, Membership.Role.OWNER)

    def _demo(self, owner: Membership) -> None:
        org = owner.organization
        people = {}
        for name, role, _ in PEOPLE:
            email = f"{name}@{org.slug}.test"
            password = f"{org.slug} {name} demo passphrase"
            people[name] = _member(org, email, password, role)
            self.stdout.write(f"/t/{org.slug}/  {name} {email}  password {password!r}")
        with org:
            team, _ = Team.objects.get_or_create(name=DEMO_TEAM)
            for name, _, team_role in PEOPLE:
                if team_role is not None:
                    TeamMember.objects.get_or_create(
                        team=team, membership=people[name], defaults={"role": team_role}
                    )
            for fields in DEMO_MONITORS:
                # The operator's command acts for the demo's people: no session.
                self._monitor(Actor.of(owner, SecondFactor.PROVEN), fields)
            self._monitor(
                Actor.of(people["dev"], SecondFactor.PROVEN),
                {**TEAM_MONITOR, "team_id": team.pk},
            )

    def _destinations(self, owner: Membership) -> None:
        slug = owner.organization.slug
        wanted: list[dict[str, Any]] = [
            {
                "name": "general",
                "type": "webhook",
                "url": f"{CATCHER}/hooks/{slug}-general",
            },
            {
                "name": "chat",
                "type": "slack",
                "url": f"{settings.PULSE_SLACK_WEBHOOK_BASE}T{slug}/BCHAT/{slug}chat",
            },
            {"name": "on-call", "type": "email", "to": f"oncall@{slug}.test"},
        ]
        with owner.organization:
            for fields in wanted:
                if Destination.objects.alive().filter(name=fields["name"]).exists():
                    continue
                if fields["type"] == "email" and not mail.mail_on():
                    self.stdout.write("  destination 'on-call' left out: mail is off")
                    continue
                actor = Actor.of(owner, SecondFactor.PROVEN)
                created = notifications.create_destination(actor, fields)
                # The first has its route: each of the demo's hears everything.
                if not AlertRoute.objects.filter(
                    destination=created.destination
                ).exists():
                    routes.create_route(
                        actor, {"destination_id": created.destination.pk}
                    )
                self.stdout.write(f"  destination {fields['name']!r}")
                if created.secret is not None:
                    self._inbox(f"{slug}-general", created.secret)

    def _inbox(self, name: str, secret: str) -> None:
        """The catcher checks this inbox's deliveries against the new secret."""
        try:
            httpx.put(
                f"{CATCHER}/inboxes/{name}", json={"secrets": [secret]}, timeout=5
            ).raise_for_status()
        except httpx.HTTPError as exc:
            self.stderr.write(
                f"  warning: the catcher did not take inbox {name!r} ({exc!r}); "
                "its deliveries will be refused. Run make up, then delete the "
                "destination and run make seed again."
            )

    def _monitor(self, actor: Actor, fields: dict[str, Any]) -> None:
        if not Monitor.objects.filter(name=fields["name"]).exists():
            monitors.create_monitor(actor, dict(fields))
            self.stdout.write(f"  monitor {fields['name']!r}")


def _member(
    org: Organization, email: str, password: str, role: Membership.Role
) -> Membership:
    user = User.objects.filter(email=email).first() or User.objects.create_user(
        email, password
    )
    existing = Membership.objects.filter(user=user, organization=org).first()
    return existing or members.add_member(org, user, role)
