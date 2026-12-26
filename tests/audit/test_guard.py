"""Every public function of the modules that change people, teams, monitors, keys and
organizations is either mapped to the actions it records or exempt with a reason; and
every action is recorded somewhere. A new service that is neither fails here, naming
itself (docs/adr/0044)."""

import importlib
import inspect
from collections.abc import Mapping
from pathlib import Path
from types import ModuleType

from audit.actions import Action
from orgs.operator_log import OperatorAction

GUARDED = [
    "monitors.services",
    "monitors.purge",
    "monitors.routes",
    "monitors.tags",
    "notifications.ping",
    "notifications.resend",
    "teams.services",
    "orgs.services",
    "orgs.members",
    "orgs.sealed",
    "orgs.slug_holds",
    "orgs.purge",
    "notifications.services",
    "notifications.purge",
    "orgs.invites",
    "orgs.onboarding",
    "orgs.invite_mail",
    "accounts.services",
    "accounts.recovery",
    "accounts.password_reset",
    "accounts.mfa",
    "accounts.enrolment",
    "apikeys.services",
]

AUDITED: dict[str, set[Action | OperatorAction]] = {
    "monitors.services.create_monitor": {Action.MONITOR_CREATED},
    "monitors.services.update_monitor": {Action.MONITOR_UPDATED},
    "monitors.services.move_monitor": {Action.MONITOR_MOVED},
    "monitors.services.delete_monitor": {Action.MONITOR_DELETED},
    "monitors.services.restore_monitor": {Action.MONITOR_RESTORED},
    "monitors.purge.purge": {Action.MONITOR_PURGED},
    "monitors.routes.create_route": {Action.ROUTE_CREATED},
    "monitors.routes.change_route": {Action.ROUTE_UPDATED},
    "monitors.routes.delete_route": {Action.ROUTE_DELETED},
    "monitors.routes.destination_created": {Action.ROUTE_CREATED},
    "monitors.routes.destination_leaving": {Action.ROUTE_DELETED},
    "monitors.routes.monitor_leaving": {Action.ROUTE_UPDATED, Action.ROUTE_DELETED},
    "monitors.tags.create_tag": {Action.TAG_CREATED},
    "monitors.tags.rename_tag": {Action.TAG_UPDATED},
    "monitors.tags.delete_tag": {Action.TAG_DELETED},
    "monitors.tags.attach": {Action.MONITOR_UPDATED},
    "monitors.tags.detach": {Action.MONITOR_UPDATED},
    "monitors.services.set_contact": {
        Action.MONITOR_CONTACT_SET,
        Action.MONITOR_CONTACT_CLEARED,
    },
    "monitors.services.clear_contact": {Action.MONITOR_CONTACT_CLEARED},
    "monitors.services.open_incident_by_hand": {Action.INCIDENT_OPENED},
    "teams.services.create_team": {Action.TEAM_CREATED},
    "teams.services.change_team": {Action.TEAM_UPDATED},
    "teams.services.delete_team": {Action.TEAM_DELETED},
    "teams.services.add_team_member": {Action.TEAM_MEMBER_ADDED},
    "teams.services.change_team_member": {Action.TEAM_MEMBER_ROLE_CHANGED},
    "teams.services.remove_team_member": {
        Action.TEAM_MEMBER_REMOVED,
        Action.TEAM_MEMBER_LEFT,
    },
    "orgs.services.create_organization": {OperatorAction.ORGANIZATION_CREATED},
    "orgs.services.delete_organization": {
        Action.ORGANIZATION_DELETED,
        OperatorAction.ORGANIZATION_DELETED,
    },
    "orgs.services.restore_organization": {
        Action.ORGANIZATION_RESTORED,
        OperatorAction.ORGANIZATION_RESTORED,
    },
    "orgs.members.change_role": {
        Action.MEMBER_PROMOTED,
        Action.MEMBER_DEMOTED,
        Action.INVITE_REVOKED,
    },
    "orgs.members.transfer_ownership": {
        Action.OWNERSHIP_TRANSFERRED,
        Action.INVITE_REVOKED,
    },
    "orgs.members.record_revoked": {Action.INVITE_REVOKED},
    "orgs.invites.create_invite": {Action.INVITE_CREATED},
    "orgs.invites.revoke_invite": {Action.INVITE_REVOKED},
    "orgs.invites.resend_invite": {Action.INVITE_RESENT},
    "orgs.invites.join": {Action.MEMBER_JOINED},
    "orgs.invites.accept_invite": {Action.MEMBER_JOINED},
    "orgs.onboarding.create_with_owner_invite": {
        Action.ORGANIZATION_CREATED,
        Action.INVITE_CREATED,
        OperatorAction.ORGANIZATION_CREATED,
        OperatorAction.OWNER_INVITE_ISSUED,
    },
    "orgs.onboarding.reissue_owner_invite": {
        Action.INVITE_REVOKED,
        Action.INVITE_CREATED,
        OperatorAction.OWNER_INVITE_ISSUED,
    },
    "orgs.onboarding.drop_unclaimed": {OperatorAction.ORGANIZATION_DROPPED},
    "accounts.services.signup": {
        Action.ORGANIZATION_CREATED,
        OperatorAction.ORGANIZATION_CREATED,
    },
    "accounts.services.signup_by_invite": {Action.MEMBER_JOINED},
    "accounts.services.end_every_session": {OperatorAction.SESSIONS_ENDED},
    "orgs.sealed.reencrypt": {OperatorAction.SECRETS_REENCRYPTED},
    "orgs.slug_holds.hold": {OperatorAction.SLUG_HELD},
    "orgs.purge.purge_organization": {OperatorAction.ORGANIZATION_PURGED},
    "notifications.services.create_destination": {
        Action.DESTINATION_CREATED,
        Action.ROUTE_CREATED,
    },
    "notifications.services.change_destination": {Action.DESTINATION_UPDATED},
    "notifications.services.delete_destination": {Action.DESTINATION_DELETED},
    "notifications.services.restore_destination": {Action.DESTINATION_RESTORED},
    "notifications.purge.purge": {Action.DESTINATION_PURGED},
    "notifications.resend.retry_delivery": {Action.DELIVERY_RETRIED},
    "accounts.recovery.issue": {OperatorAction.RECOVERY_ISSUED},
    "accounts.recovery.end": {OperatorAction.RECOVERY_ENDED},
    "accounts.enrolment.reset_by_operator": {OperatorAction.MFA_RESET},
    "apikeys.services.create_key": {Action.API_KEY_CREATED},
    "apikeys.services.revoke_key": {Action.API_KEY_REVOKED},
}

READS = "reads only"
LOCKS = "takes a lock, or reads again under one, for its caller"
CHECKS = "checks data, writes nothing"
MONITORING = "monitoring data or Pulse's bookkeeping, which the ticket leaves out"
ACCOUNT = "a person's own account and sessions: account_events, GET /me/activity"
RETENTION = "deletes what its retention period ended (ticket 61)"
BY_CALLER = "its caller records the change"
PINGS = "a test sent to a destination changes no setting: its result is logged"

EXEMPT: dict[str, str] = {
    "monitors.services.check_monitor": MONITORING,
    "monitors.services.check_monitor_now": "probes the URL and writes nothing",
    "monitors.services.claim_due_monitors": MONITORING,
    "monitors.services.get_breakdown": READS,
    "monitors.services.alerts_of": READS,
    "monitors.services.get_monitor": READS,
    "monitors.services.get_uptime": READS,
    "monitors.services.get_reliability": READS,
    "monitors.services.reliability_of_monitors": READS,
    "monitors.services.reliability_of_teams": READS,
    "monitors.services.list_monitors": READS,
    "monitors.services.list_deleted_monitors": READS,
    "monitors.purge.due": READS,
    "monitors.routes.destinations_named": READS,
    "monitors.routes.destinations_routed": READS,
    "monitors.routes.fallback_for": READS,
    "monitors.routes.has_default": READS,
    "monitors.routes.list_routes": READS,
    "monitors.routes.route_by_id": READS,
    "monitors.routes.routes_to": READS,
    "monitors.routes.uncovered_without": READS,
    "monitors.routes.lock_routes_naming": LOCKS,
    "monitors.routes.lock_routes_to": LOCKS,
    "monitors.routes.openings_under_way": READS,
    "monitors.routes.standing_by": READS,
    "monitors.tags.list_tags": READS,
    "monitors.tags.tag_by_id": READS,
    "orgs.purge.run": "each object's purge records itself",
    "orgs.purge.dry_run": READS,
    "orgs.purge.steps": READS,
    "orgs.purge.organizations_due": READS,
    "orgs.purge.drop_schema": BY_CALLER,
    "orgs.purge.slugs_due": READS,
    "orgs.purge.release_slugs": "a slug's release: one INFO line with the public id, "
    "since nothing durable may keep a released slug (docs/adr/0059)",
    "monitors.purge.preview": READS,
    "teams.services.get_team": READS,
    "teams.services.given_team": READS,
    "teams.services.list_teams": READS,
    "teams.services.team_by_id": READS,
    "teams.services.team_member": READS,
    "teams.services.teams_of": READS,
    "orgs.services.active_tenants": READS,
    "orgs.slug_holds.holds": READS,
    "orgs.services.bounded_lock_waits": LOCKS,
    "orgs.services.check_slug": CHECKS,
    "orgs.services.has_tables_from_before_organizations": READS,
    "orgs.members.active_member_with_email": READS,
    "orgs.members.active_membership": READS,
    "orgs.members.add_member": BY_CALLER,
    "orgs.members.again": LOCKS,
    "orgs.members.in_turn": LOCKS,
    "orgs.members.key_ids_of": READS,
    "orgs.members.lock_organization": LOCKS,
    "orgs.members.lock_organization_if_any": LOCKS,
    "orgs.members.lock_this_organization": LOCKS,
    "orgs.members.log_change": "a log line, not a change",
    "orgs.members.members_of": READS,
    "orgs.members.memberships_of": READS,
    "orgs.members.roles_held_by": READS,
    "orgs.members.read_again": LOCKS,
    "orgs.members.read_again_by_id": LOCKS,
    "orgs.members.require_active_member": READS,
    "orgs.members.require_again": LOCKS,
    "orgs.members.role_again": LOCKS,
    "orgs.sealed.check": CHECKS,
    "notifications.services.destination_by_id": READS,
    "notifications.purge.due": READS,
    "notifications.purge.preview": READS,
    "notifications.services.deliver": MONITORING,
    "notifications.services.notify": MONITORING,
    "notifications.services.notify_ending": MONITORING,
    "notifications.services.list_deleted": READS,
    "notifications.services.list_destinations": READS,
    "notifications.ping.request_ping": PINGS,
    "notifications.ping.queue_ping": PINGS,
    "notifications.ping.run_ping": PINGS,
    "notifications.ping.written": PINGS,
    "notifications.ping.message_for": CHECKS,
    "notifications.ping.error_code": CHECKS,
    "notifications.ping.accepted": READS,
    "orgs.sealed.places": READS,
    "orgs.sealed.remaining_under_another_key": READS,
    "orgs.invites.claim": LOCKS,
    "orgs.invites.create_owner_invite": BY_CALLER,
    "orgs.invites.queue_mail": BY_CALLER,
    "orgs.invite_mail.attempt": "a mail and its delivery status, not a change people make",
    "orgs.invites.log_joined": "a log line, not a change",
    "orgs.invites.new_token": CHECKS,
    "orgs.invites.pending_invites": READS,
    "orgs.invites.token_hash": CHECKS,
    "orgs.onboarding.is_claimed": READS,
    "accounts.services.activity": READS,
    "accounts.services.delete_ended_sessions": RETENTION,
    "accounts.services.delete_old_account_events": RETENTION,
    "accounts.services.end_session": ACCOUNT,
    "accounts.services.log_out": ACCOUNT,
    "accounts.services.log_out_everywhere": ACCOUNT,
    "accounts.services.login": ACCOUNT,
    "accounts.services.login_with_code": ACCOUNT,
    "accounts.services.open_sessions": READS,
    "accounts.services.password_is_recent": CHECKS,
    "accounts.services.reauth": ACCOUNT,
    "accounts.services.record_event": ACCOUNT,
    "accounts.services.refresh": ACCOUNT,
    "accounts.services.require_open_signup": CHECKS,
    "accounts.services.require_recent_password": CHECKS,
    "accounts.services.require_recent_password_under_lock": CHECKS,
    "accounts.services.lock_person": LOCKS,
    "accounts.services.start_session": ACCOUNT,
    "accounts.recovery.claim_attempt": ACCOUNT,
    "accounts.recovery.delete_old": RETENTION,
    "accounts.recovery.lock_account": LOCKS,
    "accounts.recovery.log_used": "a log line, not a change",
    "accounts.recovery.spend": ACCOUNT,
    "accounts.password_reset.ask": "queues a mail, changes nothing",
    "accounts.password_reset.send_link": ACCOUNT,
    "accounts.password_reset.send_notice": "a mail, not a change",
    "accounts.password_reset.confirm": ACCOUNT,
    "accounts.password_reset.require_on": CHECKS,
    "accounts.password_reset.reset_password": ACCOUNT,
    "accounts.password_reset.token_hash": "a hash, writes nothing",
    "accounts.password_reset.delete_expired": RETENTION,
    "accounts.mfa.state": CHECKS,
    "accounts.mfa.state_of": CHECKS,
    "accounts.mfa.with_second_factor": READS,
    "accounts.mfa.is_enrolled": READS,
    "accounts.mfa.confirmed_factor": READS,
    "accounts.mfa.confirmed_factor_id": READS,
    "accounts.mfa.pending_factor": READS,
    "accounts.mfa.new_pending_factor": ACCOUNT,
    "accounts.mfa.confirm_pending": ACCOUNT,
    "accounts.mfa.new_recovery_codes": ACCOUNT,
    "accounts.mfa.forget": ACCOUNT,
    "accounts.mfa.normalized": CHECKS,
    "accounts.mfa.is_totp_shaped": CHECKS,
    "accounts.mfa.is_recovery_shaped": CHECKS,
    "accounts.mfa.spend": ACCOUNT,
    "accounts.mfa.count_attempt": "a count in Redis, not a change",
    "accounts.mfa.not_a_failure": "a count in Redis, not a change",
    "accounts.enrolment.start": ACCOUNT,
    "accounts.enrolment.confirm": ACCOUNT,
    "accounts.enrolment.remove": ACCOUNT,
    "accounts.enrolment.replace_recovery_codes": ACCOUNT,
    "apikeys.services.count_request": MONITORING,
    "apikeys.services.delete_ended_keys": RETENTION,
    "apikeys.services.list_keys": READS,
    "apikeys.services.usable_key": MONITORING,
}

# backup.py runs without Django and writes its operator events in its own SQL.
BACKUP = Path(__file__).resolve().parents[2] / "backup" / "backup.py"
WRITTEN_BY_BACKUP = {
    OperatorAction.ORGANIZATION_RESTORED_FROM_DUMP,
    OperatorAction.ORGANIZATION_RESTORE_UNDONE,
}


def public_functions(module: ModuleType) -> set[str]:
    """Defined in the module, not imported into it."""
    return {
        f"{module.__name__}.{name}"
        for name, function in inspect.getmembers(module, inspect.isfunction)
        if function.__module__ == module.__name__ and not name.startswith("_")
    }


def unplaced(
    modules: list[ModuleType], audited: Mapping[str, object], exempt: Mapping[str, str]
) -> list[str]:
    """Each public function neither mapped nor exempt, or both."""
    problems = []
    for module in modules:
        for name in sorted(public_functions(module)):
            if (name in audited) == (name in exempt):
                problems.append(name)
    return problems


def test_every_public_function_is_mapped_or_exempt():
    modules = [importlib.import_module(name) for name in GUARDED]

    assert unplaced(modules, AUDITED, EXEMPT) == [], (
        "map each to the actions it records in AUDITED, or give the reason it records "
        "nothing in EXEMPT"
    )


def test_every_mapped_or_exempt_function_exists():
    known = set().union(
        *(public_functions(importlib.import_module(name)) for name in GUARDED)
    )

    assert (set(AUDITED) | set(EXEMPT)) - known == set()


def test_every_action_is_recorded_somewhere():
    mapped = set().union(*AUDITED.values())

    assert set(Action) - mapped == set()
    assert set(OperatorAction) - mapped - WRITTEN_BY_BACKUP == set()


def test_backup_writes_its_operator_actions():
    source = BACKUP.read_text()

    for action in WRITTEN_BY_BACKUP:
        assert f'"{action.value}"' in source, action


def test_the_check_names_a_new_function_that_is_neither():
    fake = ModuleType("fake.services")

    def remove_everyone() -> None: ...

    def list_people() -> None: ...

    remove_everyone.__module__ = list_people.__module__ = "fake.services"
    fake.remove_everyone = remove_everyone  # type: ignore[attr-defined]
    fake.list_people = list_people  # type: ignore[attr-defined]

    assert unplaced([fake], {}, {"fake.services.list_people": READS}) == [
        "fake.services.remove_everyone"
    ]
