"""backup.py restores one organization's rows of the shared tables outside Django,
by table and column name: a new shared model, or a renamed column, must reach it."""

import importlib.util
from pathlib import Path
from types import ModuleType

from django.apps import apps
from django.conf import settings
from django.db import models

from accounts.models import (
    AccountEvent,
    MfaFactor,
    MfaRecoveryCode,
    PasswordReset,
    RecoveryProof,
    RefreshToken,
    Session,
    User,
)
from core.models import OutgoingMail
from orgs.models import (
    Invite,
    Membership,
    OperatorEvent,
    Organization,
    SchemaRelease,
)

BACKUP = Path(__file__).resolve().parents[2] / "backup" / "backup.py"

# The columns backup.py names in its SQL (shared_rows, conflicts, tenant_postlude,
# ACCESS, restore_tenant_undo, operator_event).
NAMED_COLUMNS: dict[type[models.Model], set[str]] = {
    User: {"id", "email", "created_at"},
    Organization: {"id", "public_id", "slug", "name", "schema_name", "deleted_by_id"},
    Membership: {"id", "role", "user_id", "organization_id"},
    MfaFactor: {"id", "user_id", "confirmed_at"},
    MfaRecoveryCode: {"id", "user_id"},
    SchemaRelease: {"schema_name"},
    OperatorEvent: {
        "actor",
        "ran_by",
        "action",
        "organization_id",
        "organization_slug",
        "changes",
    },
}

# A restored account comes back logged out and without its account events, recovery
# proofs or password-reset links, so that no refresh token, proof or link from before
# the dump works again. A restored organization comes
# back without its invites, so that no invite used or revoked since the dump works
# again (docs/adr/0029, amended for invites). Its outgoing mail records stay where
# they are: they say what the installation sent, kept 30 days (docs/adr/0045).
# Undoing the restore deletes the organization and the account with SQL, and the
# database deletes or empties these rows' references with them.
LEFT_OUT: set[type[models.Model]] = {
    Session,
    RefreshToken,
    AccountEvent,
    RecoveryProof,
    PasswordReset,
    Invite,
    OutgoingMail,
}


def backup_tool() -> ModuleType:
    spec = importlib.util.spec_from_file_location("backup_tool", BACKUP)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def shared_models() -> list[type[models.Model]]:
    shared = set(settings.SHARED_APPS) - set(settings.TENANT_APPS)
    return [
        model
        for model in apps.get_models(include_auto_created=True)
        if model._meta.app_config is not None and model._meta.app_config.name in shared
    ]


def holding_an_account_or_an_organization() -> set[type[models.Model]]:
    """User, Organization, and every shared model that points at one of them, or at
    a model that does, however many steps away."""
    holding: set[type[models.Model]] = {User, Organization}
    while True:
        more = {
            model
            for model in shared_models()
            if model not in holding
            and any(
                field.related_model in holding
                for field in model._meta.concrete_fields
                if field.is_relation
            )
        }
        if not more:
            return holding
        holding |= more


def test_every_shared_table_holding_an_account_or_an_organization_is_restored():
    holding = {
        model._meta.db_table
        for model in holding_an_account_or_an_organization() - LEFT_OUT
    }

    tool = backup_tool()
    assert holding == {*tool.SHARED_TABLES, *tool.ACCOUNT_TABLES}, (
        "a restored organization would come back without these rows, and its undo "
        "would fail on their foreign keys: add them to SHARED_TABLES or ACCOUNT_TABLES "
        "in backup.py, or "
        "leave them out here, with the reason"
    )


# An invite's maker may be another account than the ones the undo deletes: its
# invites stay, without their maker. A message sent for the organization still
# counts toward the installation's limit: it stays, without its organization.
EMPTIED_BY_THE_UNDO = {(Invite, "created_by"), (OutgoingMail, "organization")}


def test_what_a_restore_leaves_out_never_stops_its_undo():
    for model in LEFT_OUT:
        for field in model._meta.concrete_fields:
            if field.remote_field is not None:
                kind = (
                    models.DB_SET_NULL
                    if (model, field.name) in EMPTIED_BY_THE_UNDO
                    else models.DB_CASCADE
                )
                assert field.remote_field.on_delete is kind, (
                    f"{model._meta.db_table}.{field.column} would stop the undo"
                )


def test_the_shared_columns_backup_names_exist():
    for model, named in NAMED_COLUMNS.items():
        columns = {field.column for field in model._meta.concrete_fields}

        assert named <= columns, f"{model._meta.db_table} lacks {named - columns}"


def test_an_accounts_own_rows_go_with_it_when_the_undo_deletes_it():
    tool = backup_tool()
    for model in (MfaFactor, MfaRecoveryCode):
        assert model._meta.db_table in tool.ACCOUNT_TABLES
        user = model._meta.get_field("user")
        assert user.remote_field.on_delete is models.DB_CASCADE, (
            f"{model._meta.db_table}.user_id would stop the undo"
        )
