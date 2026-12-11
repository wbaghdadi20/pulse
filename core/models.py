from typing import TypeAlias

from django.db import models
from django.db.models import Q

from core.db import ClockTimestamp


class MailKind(models.TextChoices):
    ALERT = "alert"
    INVITE = "invite"
    PASSWORD_RESET = "password_reset"
    ACCOUNT_NOTICE = "account_notice"


class MailResult(models.TextChoices):
    # Reserved and not answered yet; left so by a crash between the two.
    SENDING = "sending"
    SENT = "sent"
    REFUSED_PERMANENT = "refused_permanent"
    REFUSED_TEMPORARY = "refused_temporary"
    UNAVAILABLE = "unavailable"
    RATE_LIMITED = "rate_limited"


class OutgoingMail(models.Model):
    """One message core.mail.send handed to the relay or held back: what happened,
    never to whom or what it said (docs/adr/0045). Kept 30 days. In public: the
    installation's limit counts every organization's messages together."""

    Kind: TypeAlias = MailKind  # noqa: UP040
    Result: TypeAlias = MailResult  # noqa: UP040

    id = models.BigAutoField(primary_key=True)
    created_at = models.DateTimeField(db_default=ClockTimestamp())
    kind = models.CharField(max_length=32, choices=MailKind.choices)
    organization = models.ForeignKey(
        "orgs.Organization",
        null=True,
        blank=True,
        on_delete=models.DB_SET_NULL,
        db_index=False,
        related_name="+",
    )
    recipient_domain = models.CharField(max_length=253)
    result = models.CharField(max_length=24, choices=MailResult.choices)
    reply_code = models.SmallIntegerField(null=True, blank=True)

    class Meta:
        db_table = "outgoing_mail"
        constraints = [
            models.CheckConstraint(
                condition=Q(kind__in=MailKind.values), name="ck_outgoing_mail_kind"
            ),
            models.CheckConstraint(
                condition=Q(result__in=MailResult.values),
                name="ck_outgoing_mail_result",
            ),
            models.CheckConstraint(
                condition=Q(reply_code__isnull=True)
                | Q(reply_code__gte=200, reply_code__lte=599),
                name="ck_outgoing_mail_reply_code",
            ),
        ]
        indexes = [
            models.Index(fields=["created_at"], name="ix_outgoing_mail_created"),
            models.Index(
                fields=["organization", "created_at"],
                name="ix_outgoing_mail_org_created",
            ),
        ]

    def __str__(self) -> str:
        return f"{self.kind} mail {self.pk}: {self.result}"
