from typing import Any

from django.conf import settings
from django.core.management.base import BaseCommand, CommandError
from django.db import transaction

from accounts.models import User
from monitors import services as monitors
from monitors.models import Monitor
from orgs import members, services
from orgs.models import Membership, Organization

# Development only: these accounts and passwords are in the repository.
ORGANIZATIONS = [
    ("acme", "Acme", "owner@acme.test", "acme demo passphrase"),
    ("globex", "Globex", "owner@globex.test", "globex demo passphrase"),
]
# Besides its owner, each organization has one of each other role: <role>@<slug>.test,
# password "<slug> <role> demo passphrase".
OTHER_ROLES = [Membership.Role.ADMIN, Membership.Role.MEMBER]
# The D10 demo, in acme: shop with and without its dependencies (README, shop).
DEMO_ORG = "acme"
DEMO_MONITORS: list[dict[str, Any]] = [
    {
        "name": "shop",
        "url": "http://shop:8000/health",
        "timeout_s": 5,
        "interval_s": 10,
        "is_public": True,
    },
    {
        "name": "shop deep",
        "url": "http://shop:8000/ht/",
        "timeout_s": 5,
        "interval_s": 30,
        "is_public": True,
        "assertions": {
            "Database(alias='default')": "OK",
            "Redis(db=0, host='shop-redis', port=6379)": "OK",
        },
    },
]


class Command(BaseCommand):
    help = (
        "Two development organizations with an owner, an admin and a member each, "
        "and the shop monitors in acme."
    )

    def handle(self, *args: Any, **options: Any) -> None:
        # Known accounts with known passwords: never in a deployment.
        if not settings.DEBUG:
            raise CommandError("Development only: DJANGO_DEBUG is off.")
        for slug, name, email, password in ORGANIZATIONS:
            owner = self._organization(slug, name, email, password)
            self.stdout.write(f"/t/{slug}/  owner {email}  password {password!r}")
            for role in OTHER_ROLES:
                their_email = f"{role}@{slug}.test"
                their_password = f"{slug} {role} demo passphrase"
                self._member(owner.organization, their_email, their_password, role)
                self.stdout.write(
                    f"/t/{slug}/  {role} {their_email}  password {their_password!r}"
                )
            if slug == DEMO_ORG:
                with owner.organization:
                    self._monitors(owner)

    @classmethod
    @transaction.atomic
    def _organization(
        cls, slug: str, name: str, email: str, password: str
    ) -> Membership:
        org = Organization.objects.filter(slug=slug).first()
        if org is None:
            org = services.create_organization(name, slug)
        return cls._member(org, email, password, Membership.Role.OWNER)

    @staticmethod
    def _member(
        org: Organization, email: str, password: str, role: Membership.Role
    ) -> Membership:
        user = User.objects.filter(email=email).first() or User.objects.create_user(
            email, password
        )
        existing = Membership.objects.filter(user=user, organization=org).first()
        return existing or members.add_member(org, user, role)

    def _monitors(self, owner: Membership) -> None:
        for fields in DEMO_MONITORS:
            if not Monitor.objects.filter(name=fields["name"]).exists():
                monitors.create_monitor(owner, dict(fields))
                self.stdout.write(f"  monitor {fields['name']!r}")
