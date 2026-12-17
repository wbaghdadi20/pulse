"""Organizations the operator creates with no member and an owner invitation, which
its first owner accepts; the operator reissues a lost one and drops an organization
nobody ever joined (orgs/onboarding.py, docs/adr/0049)."""

import hashlib
import logging
from datetime import timedelta

import pytest
from django.core.serializers.json import DjangoJSONEncoder
from django.db import IntegrityError, connection, transaction
from django.utils import timezone
from psycopg import sql

from accounts.models import User
from audit.models import AuditEvent
from core.db import violated_constraint
from core.errors import InvalidInputError
from orgs import invites, onboarding, operator_log
from orgs.errors import (
    InvalidInvite,
    InvalidSlug,
    NoOwnerInvite,
    OrganizationClaimed,
    OwnerInvitePending,
    SlugTaken,
    TemplateNotReady,
    UnknownOrganization,
)
from orgs.models import Invite, Membership, OperatorEvent, Organization
from orgs.operator_log import OperatorAction
from tests.conftest import (
    TenantClient,
    client_for,
    handed,
    membership_of,
    owner_problems,
    schemas_without_a_row,
)
from tests.orgs.conftest import PASSWORD

pytestmark = [pytest.mark.django_db, pytest.mark.starts_in_public]

OWNER = "carol@globex.test"
OPERATOR: onboarding.Operator = {"operator": "Ops Dan", "ran_by": "dan"}


def create(slug: str = "initech", email: str = OWNER, **kwargs) -> onboarding.Onboarded:
    return onboarding.create_with_owner_invite(
        "Initech", slug, email, **{**OPERATOR, **kwargs}
    )


def sign_up(token: str, email: str = OWNER):
    body = {"email": email, "password": PASSWORD, "invite_token": token}
    return TenantClient().post("/signup", body, format="json")


def schema_is_there(schema: str) -> bool:
    with connection.cursor() as cursor:
        cursor.execute("SELECT to_regnamespace(%s) IS NOT NULL", [schema])
        found: bool = cursor.fetchone()[0]
    return found


def release_row_is_there(schema: str) -> bool:
    with connection.cursor() as cursor:
        cursor.execute(
            "SELECT EXISTS (SELECT FROM public.schema_releases WHERE schema_name = %s)",
            [schema],
        )
        found: bool = cursor.fetchone()[0]
    return found


def events_of(slug: str) -> list[OperatorEvent]:
    return list(OperatorEvent.objects.filter(organization_slug=slug).order_by("id"))


def audit_of(org: Organization) -> list[AuditEvent]:
    with org:
        return list(AuditEvent.objects.order_by("id"))


def nothing_left(slug: str = "initech") -> bool:
    return (
        not Organization.objects.filter(slug=slug).exists()
        and not Invite.objects.filter(email=OWNER).exists()
        and not schemas_without_a_row()
        and not OperatorEvent.objects.filter(organization_slug=slug).exists()
    )


# Creating one.


def test_it_has_no_member_and_one_pending_owner_invitation_for_seven_days(db):
    before = timezone.now()

    made = create()

    org = made.organization
    assert (org.name, org.slug) == ("Initech", "initech")
    assert schema_is_there(org.schema_name)
    assert not Membership.objects.filter(organization=org).exists()
    (invite,) = Invite.objects.filter(organization=org)
    assert invite == made.invite.invite
    assert (invite.email, invite.role, invite.created_by_id) == (OWNER, "owner", None)
    assert (invite.used_at, invite.revoked_at) == (None, None)
    assert invite.expires_at - invite.created_at == timedelta(days=7)
    assert invite.created_at >= before
    assert invite.token_hash == hashlib.sha256(handed(made.invite).encode()).hexdigest()
    assert owner_problems() == []


def test_the_owners_log_starts_with_the_creation_and_the_invitation_by_system(db):
    made = create()

    created, invited = audit_of(made.organization)
    assert (created.action, created.actor_role, created.actor_id) == (
        "organization.created",
        "system",
        None,
    )
    assert created.changes == {
        "name": {"after": "Initech"},
        "slug": {"after": "initech"},
    }
    assert (invited.action, invited.actor_role, invited.subject_email) == (
        "invite.created",
        "system",
        OWNER,
    )
    assert invited.target_id == made.invite.invite.pk
    assert invited.changes["role"] == {"after": "owner"}


def test_the_operator_log_names_the_operator_and_never_the_email_or_token(db, caplog):
    caplog.set_level(logging.DEBUG)

    made = create()

    created, issued = events_of("initech")
    invite = made.invite.invite
    assert (created.action, created.actor, created.ran_by) == (
        OperatorAction.ORGANIZATION_CREATED,
        "Ops Dan",
        "dan",
    )
    assert created.changes == {"name": "Initech", "slug": "initech"}
    assert (issued.action, issued.actor, issued.ran_by) == (
        OperatorAction.OWNER_INVITE_ISSUED,
        "Ops Dan",
        "dan",
    )
    assert issued.changes == {
        "invite_id": invite.pk,
        "expires_at": DjangoJSONEncoder().default(invite.expires_at),
    }
    assert invite.token_hash is not None
    for event in (created, issued):
        assert OWNER not in str(event.changes)
        assert handed(made.invite) not in str(event.changes)
        assert invite.token_hash not in str(event.changes)
    for record in caplog.records:
        assert handed(made.invite) not in record.getMessage()
        assert handed(made.invite) not in str(record.__dict__)


def test_an_email_with_capitals_is_kept_as_its_account_would_be(db):
    made = create(email="Carol@GLOBEX.test")

    assert made.invite.invite.email == OWNER


@pytest.mark.parametrize(
    ("slug", "error"),
    [
        ("acme", SlugTaken),
        ("admin", InvalidSlug),
        ("Not A Slug", InvalidSlug),
        ("x", InvalidSlug),
    ],
)
def test_a_taken_reserved_or_malformed_slug_leaves_nothing(slug, error):
    before = Organization.objects.count(), OperatorEvent.objects.count()

    with pytest.raises(error):
        create(slug)

    assert (Organization.objects.count(), OperatorEvent.objects.count()) == before
    assert not Invite.objects.filter(email=OWNER).exists()
    assert not schemas_without_a_row()


@pytest.mark.parametrize(
    ("name", "email", "field"),
    [
        ("", OWNER, "name"),
        ("   ", OWNER, "name"),
        ("x" * 101, OWNER, "name"),
        ("Two\nlines", OWNER, "name"),
        ("Initech", "not an email", "owner"),
        ("Initech", "", "owner"),
    ],
)
def test_a_bad_name_or_email_is_refused_before_anything_is_made(
    name, email, field, django_assert_num_queries
):
    with django_assert_num_queries(0), pytest.raises(InvalidInputError) as refused:
        onboarding.create_with_owner_invite(name, "initech", email, **OPERATOR)

    assert refused.value.field == field


def test_a_template_that_is_not_ready_leaves_nothing(monkeypatch):
    from orgs import template

    on_disk = template._tenant_migrations()
    monkeypatch.setattr(
        template,
        "_tenant_migrations",
        lambda: on_disk | {("monitors", "9999_not_applied")},
    )

    with pytest.raises(TemplateNotReady):
        create()

    assert nothing_left()


def test_a_failure_after_the_clone_takes_the_schema_back(monkeypatch):
    def broken(*args, **kwargs):
        raise RuntimeError("the operator log is down")

    monkeypatch.setattr(operator_log, "record", broken)

    with pytest.raises(RuntimeError):
        create()

    assert nothing_left()


# The owner joins.


def test_signing_up_with_the_owner_invitation_makes_the_only_owner(db):
    made = create()

    response = sign_up(handed(made.invite))

    assert response.status_code == 201
    assert response.json()["organization"]["role"] == "owner"
    (owner,) = Membership.objects.filter(organization=made.organization)
    assert owner.user is not None
    assert (owner.user.email, owner.role, owner.invited_by_id) == (OWNER, "owner", None)
    assert owner.user.check_password(PASSWORD)
    assert Invite.objects.get(pk=made.invite.invite.pk).used_at is not None
    assert owner_problems() == []


def test_someone_with_an_account_accepts_it_and_keeps_their_organization(globex):
    carol = User.objects.create_user(OWNER, password=PASSWORD)
    membership_of(carol, globex, Membership.Role.MEMBER)
    made = create()

    response = client_for(carol, "globex").post(
        "/invites/accept", {"token": handed(made.invite)}, format="json"
    )

    assert response.status_code == 201, response.json()
    roles = dict(
        Membership.objects.filter(user=carol).values_list("organization__slug", "role")
    )
    assert roles == {"globex": "member", "initech": "owner"}


def test_the_token_works_once(db):
    made = create()
    assert sign_up(handed(made.invite)).status_code == 201

    again = sign_up(handed(made.invite), "other@globex.test")

    assert again.status_code == 400
    assert again.json() == {"invite_token": ["This invite is not valid."]}


# One pending owner invitation at most.


def test_a_second_pending_owner_invitation_is_refused_by_the_service(db):
    made = create()

    with pytest.raises(OwnerInvitePending):
        with transaction.atomic():
            invites.create_owner_invite(made.organization, "dan@globex.test")

    assert Invite.objects.filter(organization=made.organization).count() == 1


def test_a_second_pending_owner_invitation_is_refused_by_the_database(db):
    made = create()
    now = timezone.now()

    with pytest.raises(IntegrityError) as refused, transaction.atomic():
        Invite.objects.create(
            organization=made.organization,
            email="dan@globex.test",
            role="owner",
            token_hash="0" * 64,
            created_at=now,
            expires_at=now + timedelta(days=7),
        )

    assert violated_constraint(refused.value) == "uq_invite_one_pending_owner"


# Resending.


def test_resending_ends_the_old_token_and_the_new_one_works(db):
    made = create()

    new = onboarding.reissue_owner_invite("initech", **OPERATOR)

    old = Invite.objects.get(pk=made.invite.invite.pk)
    assert old.revoked_at is not None
    assert (new.invite.email, new.invite.role) == (OWNER, "owner")
    assert sign_up(handed(made.invite)).status_code == 400
    assert sign_up(handed(new)).status_code == 201
    issued = events_of("initech")[-1]
    assert (issued.action, issued.actor, issued.ran_by) == (
        OperatorAction.OWNER_INVITE_ISSUED,
        "Ops Dan",
        "dan",
    )
    assert issued.changes["revoked_invite_id"] == old.pk
    assert issued.changes["invite_id"] == new.invite.pk
    assert [e.action for e in audit_of(made.organization)][-3:] == [
        "invite.revoked",
        "invite.created",
        "member.joined",
    ]


def test_resending_works_after_the_invitation_expired(db):
    made = create()
    later = timezone.now() + timedelta(days=8)
    assert not Invite.objects.pending(later).exists()

    new = onboarding.reissue_owner_invite("initech", now=later, **OPERATOR)

    assert Invite.objects.get(pk=made.invite.invite.pk).revoked_at == later
    assert Invite.objects.pending(later).get() == new.invite


def test_resending_is_refused_once_claimed(db):
    made = create()
    sign_up(handed(made.invite))

    with pytest.raises(OrganizationClaimed):
        onboarding.reissue_owner_invite("initech", **OPERATOR)

    assert Invite.objects.filter(organization=made.organization).count() == 1


def test_resending_where_no_owner_was_ever_invited_is_refused(db):
    # globex of the test database: no member, and made without an owner invitation.
    with pytest.raises(
        NoOwnerInvite, match="globex has no owner invitation to resend."
    ):
        onboarding.reissue_owner_invite("globex", **OPERATOR)

    assert not Invite.objects.filter(organization__slug="globex").exists()


def test_resending_for_an_unknown_slug_is_refused(db):
    with pytest.raises(UnknownOrganization, match="No organization nowhere."):
        onboarding.reissue_owner_invite("nowhere", **OPERATOR)


# Dropping one nobody joined.


def test_dropping_without_confirm_changes_nothing(db):
    made = create()
    events = len(events_of("initech"))

    plan = onboarding.drop_unclaimed("initech", confirm=False, **OPERATOR)

    org = made.organization
    assert (plan.slug, plan.public_id, plan.schema_name, plan.invites) == (
        "initech",
        org.public_id,
        org.schema_name,
        1,
    )
    assert not plan.dropped
    assert Organization.objects.filter(pk=org.pk).exists()
    assert schema_is_there(org.schema_name)
    assert len(events_of("initech")) == events


def test_dropping_removes_the_schema_the_row_its_invitations_and_its_release(db):
    made = create()
    onboarding.reissue_owner_invite("initech", **OPERATOR)
    org = made.organization

    plan = onboarding.drop_unclaimed("initech", confirm=True, **OPERATOR)

    assert plan.dropped and plan.invites == 2
    assert not schema_is_there(org.schema_name)
    assert not release_row_is_there(org.schema_name)
    assert not Organization.objects.filter(pk=org.pk).exists()
    assert not Invite.objects.filter(organization_id=org.pk).exists()
    dropped = events_of("initech")[-1]
    assert (dropped.action, dropped.actor, dropped.ran_by, dropped.organization_id) == (
        OperatorAction.ORGANIZATION_DROPPED,
        "Ops Dan",
        "dan",
        org.pk,
    )
    assert dropped.changes == {
        "name": "Initech",
        "slug": "initech",
        "public_id": str(org.public_id),
    }
    assert [e.action for e in events_of("initech")][:2] == [
        OperatorAction.ORGANIZATION_CREATED,
        OperatorAction.OWNER_INVITE_ISSUED,
    ]


def test_dropping_writes_one_log_line_without_the_token(db, caplog):
    made = create()
    caplog.set_level(logging.INFO, logger="orgs.members")

    onboarding.drop_unclaimed("initech", confirm=True, **OPERATOR)

    (line,) = [
        r for r in caplog.records if r.__dict__.get("action") == "organization_dropped"
    ]
    assert line.getMessage() == "organization_dropped: initech, nobody had joined"
    assert line.__dict__["organization_id"] == str(made.organization.public_id)
    assert handed(made.invite) not in str(line.__dict__)


def test_an_organization_whose_schema_is_already_gone_is_still_dropped(db):
    made = create()
    org = made.organization
    with connection.cursor() as cursor:
        cursor.execute(
            sql.SQL("DROP SCHEMA {} CASCADE").format(sql.Identifier(org.schema_name))
        )

    plan = onboarding.drop_unclaimed("initech", confirm=True, **OPERATOR)

    assert plan.dropped
    assert not Organization.objects.filter(pk=org.pk).exists()
    assert not Invite.objects.filter(organization_id=org.pk).exists()
    assert not release_row_is_there(org.schema_name)


def test_a_tenant_table_in_public_stops_the_drop(db):
    """The purge's check: a statement still running in the dropped schema would
    use that table."""
    made = create()
    with connection.cursor() as cursor:
        cursor.execute("CREATE TABLE public.monitors (id bigint)")

    with pytest.raises(RuntimeError, match="public holds monitors"):
        onboarding.drop_unclaimed("initech", confirm=True, **OPERATOR)

    assert schema_is_there(made.organization.schema_name)
    assert Organization.objects.filter(slug="initech").exists()


def test_the_slug_can_be_used_again_after_a_drop(db):
    create()
    onboarding.drop_unclaimed("initech", confirm=True, **OPERATOR)

    again = create()

    assert again.organization.slug == "initech"


def test_an_unclaimed_organization_never_breaks_the_one_owner_rule(db):
    create()

    assert owner_problems() == []


@pytest.mark.parametrize("confirm", [False, True])
def test_dropping_is_refused_with_a_member(db, confirm):
    made = create()
    sign_up(handed(made.invite))

    with pytest.raises(OrganizationClaimed):
        onboarding.drop_unclaimed("initech", confirm=confirm, **OPERATOR)

    assert schema_is_there(made.organization.schema_name)


def test_dropping_is_refused_with_a_member_whose_account_was_deleted(db):
    made = create()
    sign_up(handed(made.invite))
    User.objects.filter(email=OWNER).delete()

    with pytest.raises(OrganizationClaimed):
        onboarding.drop_unclaimed("initech", confirm=True, **OPERATOR)

    assert Organization.objects.filter(slug="initech").exists()


def test_dropping_is_refused_with_a_used_invitation(db):
    made = create()
    Invite.objects.filter(pk=made.invite.invite.pk).update(used_at=timezone.now())

    with pytest.raises(OrganizationClaimed):
        onboarding.drop_unclaimed("initech", confirm=True, **OPERATOR)

    assert Organization.objects.filter(slug="initech").exists()


def test_dropping_an_unknown_slug_is_refused(db):
    with pytest.raises(UnknownOrganization):
        onboarding.drop_unclaimed("nowhere", confirm=True, **OPERATOR)


def test_a_token_of_a_dropped_organization_is_one_more_bad_token(db):
    made = create()
    onboarding.drop_unclaimed("initech", confirm=True, **OPERATOR)

    response = sign_up(handed(made.invite))

    assert response.status_code == 400
    assert response.json() == {"invite_token": ["This invite is not valid."]}
    with pytest.raises(InvalidInvite), transaction.atomic():
        invites.claim(handed(made.invite), OWNER, "token", timezone.now())
