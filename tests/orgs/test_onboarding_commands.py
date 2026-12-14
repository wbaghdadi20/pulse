"""The operator's commands around an organization nobody has joined yet:
create_organization, resend_owner_invite and drop_unclaimed_organization, and the
make targets that run them."""

import re
from io import StringIO
from pathlib import Path

import pytest
from django.core.management import CommandError, call_command

from orgs import template
from orgs.models import Invite, OperatorEvent, Organization
from orgs.operator_log import OperatorAction
from tests.conftest import TenantClient, schemas_without_a_row
from tests.orgs.conftest import PASSWORD

pytestmark = [pytest.mark.django_db, pytest.mark.starts_in_public]

ROOT = Path(__file__).resolve().parents[2]
OWNER = "carol@globex.test"
TOKEN = re.compile(r"^[A-Za-z0-9_-]{43}$")


def run(*args: str) -> list[str]:
    out = StringIO()
    call_command(*args, stdout=out)
    return out.getvalue().splitlines()


def create(slug: str = "initech", *extra: str) -> list[str]:
    return run(
        "create_organization",
        slug,
        "--name",
        "Initech",
        "--owner",
        OWNER,
        "--operator",
        "Ops Dan",
        "--ran-by",
        "dan",
        *extra,
    )


def sign_up(token: str):
    body = {"email": OWNER, "password": PASSWORD, "invite_token": token}
    return TenantClient().post("/signup", body, format="json")


def test_create_prints_the_public_id_the_validity_and_the_token_last():
    lines = create()

    org = Organization.objects.get(slug="initech")
    invite = Invite.objects.get(organization=org)
    until = invite.expires_at.strftime("%Y-%m-%d %H:%M")
    assert lines[:2] == [
        f"Organization initech created, public id {org.public_id}.",
        f"Owner invitation for {OWNER}, valid until {until} UTC, shown once:",
    ]
    assert TOKEN.match(lines[-1])
    assert len(lines) == 3
    assert sign_up(lines[-1]).status_code == 201


@pytest.mark.parametrize(
    ("slug", "message"),
    [
        ("acme", 'The slug "acme" is taken.'),
        ("admin", "This slug is reserved."),
    ],
)
def test_create_refuses_a_taken_or_reserved_slug_and_leaves_nothing(slug, message):
    before = Organization.objects.count()

    with pytest.raises(CommandError, match=re.escape(message)):
        create(slug)

    assert Organization.objects.count() == before
    assert not schemas_without_a_row()


def test_create_refuses_a_bad_email_or_name():
    with pytest.raises(CommandError):
        run("create_organization", "initech", "--name", "", "--owner", OWNER)
    with pytest.raises(CommandError):
        run("create_organization", "initech", "--name", "Initech", "--owner", "nope")

    assert not Organization.objects.filter(slug="initech").exists()


def test_busy_organizations_say_run_it_again(template_being_migrated):
    with pytest.raises(CommandError, match="Organizations are busy: run it again."):
        create()

    assert not Organization.objects.filter(slug="initech").exists()


def test_a_template_not_ready_names_its_cause_for_the_operator(monkeypatch):
    on_disk = template._tenant_migrations()
    monkeypatch.setattr(
        template,
        "_tenant_migrations",
        lambda: on_disk | {("monitors", "9999_not_applied")},
    )

    with pytest.raises(CommandError) as refused:
        create()

    message = str(refused.value)
    assert message.startswith("The template schema is not ready, nothing was made: ")
    assert "9999_not_applied" in message
    assert "make migrate" in message
    assert "Signup" not in message
    assert not Organization.objects.filter(slug="initech").exists()


def test_the_operator_comes_from_the_environment_then_the_login(monkeypatch):
    monkeypatch.setenv("PULSE_OPERATOR", "Ops Carol")
    monkeypatch.setenv("PULSE_RAN_BY", "carol")
    run("create_organization", "initech", "--name", "Initech", "--owner", OWNER)
    monkeypatch.delenv("PULSE_OPERATOR")
    run("create_organization", "globex-two", "--name", "G", "--owner", OWNER)

    first = OperatorEvent.objects.filter(organization_slug="initech")
    second = OperatorEvent.objects.filter(organization_slug="globex-two")
    assert {(e.actor, e.ran_by) for e in first} == {("Ops Carol", "carol")}
    assert {(e.actor, e.ran_by) for e in second} == {("carol", "carol")}


def test_resend_prints_a_new_token_and_the_old_one_stops_working():
    old = create()[-1]

    lines = run("resend_owner_invite", "initech", "--operator", "Ops Dan")

    assert lines[0].startswith(f"Owner invitation for {OWNER}, valid until ")
    assert TOKEN.match(lines[-1]) and lines[-1] != old
    assert len(lines) == 2
    assert sign_up(old).status_code == 400
    assert sign_up(lines[-1]).status_code == 201


def test_resend_is_refused_once_claimed_and_for_an_unknown_slug():
    sign_up(create()[-1])

    with pytest.raises(
        CommandError,
        match=re.escape("initech already has members: its owner invites people now."),
    ):
        run("resend_owner_invite", "initech")
    with pytest.raises(CommandError, match=re.escape("No organization nowhere.")):
        run("resend_owner_invite", "nowhere")


def test_drop_without_confirm_says_what_it_would_drop():
    create()
    org = Organization.objects.get(slug="initech")

    lines = run("drop_unclaimed_organization", "initech")

    assert lines == [
        f"Would drop initech (public id {org.public_id}), its schema "
        f"{org.schema_name} and 1 invitations."
    ]
    assert Organization.objects.filter(slug="initech").exists()


def test_drop_with_confirm_drops_it_and_says_to_wait_before_reusing_the_slug():
    create()

    lines = run(
        "drop_unclaimed_organization", "initech", "--confirm", "--operator", "Ops Dan"
    )

    assert lines == [
        "Dropped initech. Wait 5 minutes before creating it again under the same slug."
    ]
    assert not Organization.objects.filter(slug="initech").exists()
    dropped = OperatorEvent.objects.filter(organization_slug="initech").last()
    assert dropped is not None
    assert dropped.action == OperatorAction.ORGANIZATION_DROPPED


def test_drop_is_refused_once_claimed():
    sign_up(create()[-1])

    with pytest.raises(
        CommandError,
        match=re.escape("initech has or had members: it cannot be dropped here."),
    ):
        run("drop_unclaimed_organization", "initech", "--confirm")


def recipe(target: str) -> str:
    makefile = (ROOT / "Makefile").read_text()
    (lines,) = re.findall(rf"^{target}:.*\n((?:\t.*\n)+)", makefile, re.M)
    return str(lines)


def test_the_make_targets_take_their_values_typed_here_and_pass_the_operator():
    create_recipe = recipe("create-organization")
    for name in ("SLUG", "NAME", "OWNER"):
        assert f"$(call typed_here,{name})" in create_recipe
    assert "python manage.py create_organization" in create_recipe
    assert "python manage.py resend_owner_invite" in recipe("resend-owner-invite")
    drop = recipe("drop-unclaimed-organization")
    assert "$(confirmed)" in drop
    assert "--confirm" in drop
    for target in (
        "create-organization",
        "resend-owner-invite",
        "drop-unclaimed-organization",
    ):
        assert "$(OPERATOR_ENV)" in recipe(target), target


def test_with_mail_on_create_and_resend_say_the_invitation_was_mailed(
    settings, published, django_capture_on_commit_callbacks
):
    """The owner gets the token by mail (docs/adr/0050): no line holds it."""
    settings.PULSE_EMAIL_HOST = "smtp.relay.test"
    settings.PULSE_EMAIL_FROM = "Pulse <alerts@pulse.test>"
    settings.PULSE_PUBLIC_URL = "https://pulse.example.com"

    with django_capture_on_commit_callbacks(execute=True):
        made = create()
        resent = run("resend_owner_invite", "initech", "--operator", "Ops Dan")

    invite = Invite.objects.get(organization__slug="initech", revoked_at=None)
    until = invite.expires_at.strftime("%Y-%m-%d %H:%M")
    mailed = f"Owner invitation for {OWNER}, valid until {until} UTC, sent by mail."
    assert len(made) == 2
    assert made[1].startswith(f"Owner invitation for {OWNER}, valid until ")
    assert made[1].endswith(" UTC, sent by mail.")
    assert resent == [mailed]
    assert not any(TOKEN.match(line) for line in [*made, *resent])
    assert [m.task for m in published] == ["orgs.tasks.send_invite_mail"] * 2
