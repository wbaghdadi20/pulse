"""An organization's audit log, in its schema (docs/adr/0044): one row per change a
person, an API key or Pulse made. Ids are kept as history: no foreign key, never
joined."""

from django.core.serializers.json import DjangoJSONEncoder
from django.db import models
from django.db.models import F, Q, Value
from django.db.models.lookups import Exact

from core.db import ClockTimestamp, JsonbTypeof

ACTOR_ROLES = ["owner", "admin", "member", "system"]
TEAM_ROLES = ["", "lead", "member"]


class AuditEvent(models.Model):
    id = models.BigAutoField(primary_key=True)
    # A public.users id; null for an API key and for Pulse itself.
    actor_id = models.BigIntegerField(null=True, blank=True)
    # The user's email then, key:<prefix> for a key, or system.
    actor_email = models.CharField(max_length=254)
    actor_role = models.CharField(max_length=20)
    actor_team_role = models.CharField(max_length=16, db_default="")
    action = models.CharField(max_length=64)
    target_type = models.CharField(max_length=32)
    # The id the API shows for the target: a membership id for a member.
    target_id = models.BigIntegerField(null=True, blank=True)
    subject_email = models.CharField(max_length=254, db_default="")
    changes = models.JSONField(encoder=DjangoJSONEncoder)
    request_id = models.CharField(max_length=64, db_default="")
    at = models.DateTimeField(db_default=ClockTimestamp())

    class Meta:
        db_table = "audit_events"
        constraints = [
            models.CheckConstraint(
                condition=Q(actor_role__in=ACTOR_ROLES),
                name="ck_audit_event_actor_role",
            ),
            models.CheckConstraint(
                condition=Q(actor_team_role__in=TEAM_ROLES),
                name="ck_audit_event_team_role",
            ),
            models.CheckConstraint(
                condition=Exact(JsonbTypeof(F("changes")), Value("object")),
                name="ck_audit_event_changes_object",
            ),
        ]
        indexes = [
            models.Index(
                F("at").desc(),
                F("id").desc(),
                name="audit_events_at_id_idx",
            ),
            models.Index(fields=["actor_id", "at"], name="audit_events_actor_at_idx"),
            models.Index(
                fields=["subject_email", "at"], name="audit_events_subject_at_idx"
            ),
            models.Index(
                fields=["target_type", "target_id", "at"],
                name="audit_events_target_at_idx",
            ),
            models.Index(
                fields=["actor_email", "id"], name="audit_events_actor_email_idx"
            ),
            models.Index(fields=["action", "id"], name="audit_events_action_idx"),
        ]

    def __str__(self) -> str:
        return f"{self.action} on {self.target_type} {self.target_id} by {self.actor_email}"
