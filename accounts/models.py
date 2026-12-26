import uuid
from datetime import datetime, timedelta
from typing import ClassVar

from django.contrib.auth.base_user import AbstractBaseUser, BaseUserManager
from django.contrib.auth.hashers import check_password
from django.db import models
from django.db.models import Q
from django.db.models.functions import Lower

from core.db import FixedCharField
from core.encryption import EncryptedColumns

LABEL_MAX_LENGTH = 100
RECOVERY_PROOF_LIFETIME = timedelta(minutes=15)
RECOVERY_PROOF_ATTEMPTS = 3
RECOVERY_PROOF_KEPT = timedelta(days=30)


class UserManager(BaseUserManager["User"]):
    @classmethod
    def normalize_email(cls, email: str | None) -> str:
        """Lowercase all of it. Django's version keeps the case of the part before @."""
        return (email or "").strip().lower()

    def create_user(self, email: str, password: str | None = None) -> User:
        """With password=None the account exists but nobody can log in to it."""
        user = self.model(email=self.normalize_email(email))
        user.set_password(password)
        user.save()
        return user


class User(AbstractBaseUser):
    """A person who can log in; their memberships say where. Hashing and checking the
    password are Django's."""

    email = models.EmailField()
    password = models.CharField(max_length=128, db_column="password_hash")
    created_at = models.DateTimeField(auto_now_add=True)
    last_login = None  # inherited from AbstractBaseUser, not kept

    objects: ClassVar[UserManager] = UserManager()

    USERNAME_FIELD = "email"

    class Meta:
        db_table = "users"
        constraints = [
            models.UniqueConstraint(fields=["email"], name="uq_user_email"),
            # A@x.com and a@x.com are one account, whichever code path wrote the row.
            models.CheckConstraint(
                condition=Q(email=Lower("email")), name="ck_user_email_lowercase"
            ),
        ]

    def __str__(self) -> str:
        return self.email

    def check_password(self, raw_password: str | None) -> bool:
        """Django's, except that the re-hash a check makes of an older hash is
        written only over the hash it checked: a password changed meanwhile stays.
        When another login re-hashed it first, this one keeps the stored hash if the
        password matches it, so the login goes on."""
        checked = self.password

        def upgrade(raw: str | None) -> None:
            self.set_password(raw)
            self._password = None
            if User.objects.filter(pk=self.pk, password=checked).update(
                password=self.password
            ):
                return
            stored = User.objects.filter(pk=self.pk).values_list("password", flat=True)
            now_stored = stored.first()
            if now_stored is not None and check_password(raw, now_stored):
                self.password = now_stored

        return check_password(raw_password, checked, upgrade)


SESSION_LIFETIME = timedelta(days=30)
SESSION_IDLE_LIFETIME = timedelta(days=7)


class Session(models.Model):
    """One login. Its id is the `sid` claim of every access token it issues."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    user = models.ForeignKey(
        User, on_delete=models.DB_CASCADE, related_name="sessions", db_index=False
    )
    label = models.CharField(max_length=LABEL_MAX_LENGTH, blank=True)
    created_at = models.DateTimeField()
    last_used_at = models.DateTimeField()
    expires_at = models.DateTimeField()
    revoked_at = models.DateTimeField(null=True, blank=True)
    # When a second factor was last proven in this session, on the database's clock.
    mfa_at = models.DateTimeField(null=True, blank=True)
    # Wrong passwords at /reauth since the last right one.
    failed_reauths = models.SmallIntegerField(db_default=0)

    class Meta:
        db_table = "sessions"
        indexes = [
            models.Index(
                fields=["user"],
                condition=Q(revoked_at__isnull=True),
                name="ix_session_user_open",
            ),
        ]
        constraints = [
            models.CheckConstraint(
                condition=Q(failed_reauths__gte=0), name="ck_session_failed_reauths"
            ),
        ]

    def __str__(self) -> str:
        return f"session {self.pk} of {self.user_id}"


def is_open(now: datetime, through: str = "") -> Q:
    """`through` is the path to the session from another model: "user__sessions__"
    from a membership."""
    return Q(
        **{
            f"{through}revoked_at__isnull": True,
            f"{through}expires_at__gt": now,
            f"{through}last_used_at__gt": now - SESSION_IDLE_LIFETIME,
        }
    )


def session_is_open(session_id: uuid.UUID, now: datetime, through: str = "") -> Q:
    return Q(**{f"{through}id": session_id}) & is_open(now, through)


def is_revocable(now: datetime) -> Q:
    """What ending every session revokes: the open ones and those unused too long.
    Nothing is written when a session goes unused, so the previous release, or a
    longer limit, would open it again."""
    return Q(revoked_at__isnull=True, expires_at__gt=now)


class RefreshToken(models.Model):
    session = models.ForeignKey(
        Session, on_delete=models.DB_CASCADE, related_name="refresh_tokens"
    )
    token_hash = FixedCharField(max_length=64)
    created_at = models.DateTimeField()
    used_at = models.DateTimeField(null=True, blank=True)
    expires_at = models.DateTimeField()

    class Meta:
        db_table = "refresh_tokens"
        constraints = [
            models.UniqueConstraint(
                fields=["token_hash"], name="uq_refresh_token_hash"
            ),
        ]

    def __str__(self) -> str:
        return f"refresh token {self.pk} of session {self.session_id}"


class AccountEvent(models.Model):
    class Action(models.TextChoices):
        LOGIN = "login"
        LOGIN_FAILED = "login_failed"
        LOGOUT = "logout"
        REFRESH_REUSED = "refresh_reused"
        REAUTH = "reauth"
        REAUTH_FAILED = "reauth_failed"
        REAUTH_SESSION_ENDED = "reauth_session_ended"
        RECOVERY_ISSUED = "recovery_issued"
        RECOVERY_LOGIN = "recovery_login"
        PASSWORD_RESET = "password_reset"
        MFA_ENROLLED = "mfa_enrolled"
        MFA_REPLACED = "mfa_replaced"
        MFA_REMOVED = "mfa_removed"
        MFA_CODE_FAILED = "mfa_code_failed"
        MFA_RECOVERY_CODE_USED = "mfa_recovery_code_used"
        MFA_RECOVERY_CODES_REPLACED = "mfa_recovery_codes_replaced"
        MFA_RESET_BY_OPERATOR = "mfa_reset_by_operator"
        MFA_CODE_REQUIRED = "mfa_code_required"

    user = models.ForeignKey(
        User, on_delete=models.DB_CASCADE, related_name="events", db_index=False
    )
    action = models.CharField(max_length=32, choices=Action.choices)
    address = models.GenericIPAddressField(null=True, blank=True)
    request_id = models.CharField(max_length=64, blank=True)
    at = models.DateTimeField()

    class Meta:
        db_table = "account_events"
        indexes = [
            models.Index(
                models.F("user"), models.F("at").desc(), name="ix_account_event_user_at"
            ),
        ]

    def __str__(self) -> str:
        return f"{self.action} of {self.user_id} at {self.at:%Y-%m-%d %H:%M:%S}"


class RecoveryProof(models.Model):
    """Issued by the operator to a person kept out by wrong passwords on their email:
    with it and their password, a login skips the per-email count (docs/adr/0016)."""

    user = models.ForeignKey(
        User,
        on_delete=models.DB_CASCADE,
        related_name="recovery_proofs",
        db_index=False,
    )
    proof_hash = FixedCharField(max_length=64)
    issued_by = models.CharField(max_length=100)
    ran_by = models.CharField(max_length=100)
    created_at = models.DateTimeField()
    expires_at = models.DateTimeField()
    attempts = models.SmallIntegerField(default=0)
    used_at = models.DateTimeField(null=True, blank=True)
    ended_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        db_table = "recovery_proofs"
        constraints = [
            models.UniqueConstraint(
                fields=["proof_hash"], name="uq_recovery_proof_hash"
            ),
            models.UniqueConstraint(
                fields=["user"],
                condition=Q(used_at__isnull=True, ended_at__isnull=True),
                name="uq_recovery_proof_live_per_user",
            ),
            models.CheckConstraint(
                condition=Q(attempts__gte=0, attempts__lte=RECOVERY_PROOF_ATTEMPTS),
                name="ck_recovery_proof_attempts",
            ),
            models.CheckConstraint(
                condition=Q(used_at__isnull=True) | Q(ended_at__isnull=True),
                name="ck_recovery_proof_used_or_ended",
            ),
        ]

    def __str__(self) -> str:
        return f"recovery proof {self.pk} of {self.user_id}"


class PasswordReset(models.Model):
    """The live password-reset link of an account, by its token's hash: one per
    account, gone once used."""

    user = models.ForeignKey(
        User,
        on_delete=models.DB_CASCADE,
        related_name="password_resets",
        db_index=False,
    )
    token_hash = FixedCharField(max_length=64)
    created_at = models.DateTimeField()
    expires_at = models.DateTimeField()

    class Meta:
        db_table = "password_resets"
        constraints = [
            models.UniqueConstraint(fields=["user"], name="uq_password_reset_user"),
            models.UniqueConstraint(
                fields=["token_hash"], name="uq_password_reset_token_hash"
            ),
        ]

    def __str__(self) -> str:
        return f"password reset {self.pk} of {self.user_id}"


class MfaFactor(models.Model):
    """An account's authenticator app: pending until a code from it is confirmed.
    The TOTP secret is stored sealed (core.encryption); `last_step` is the newest
    time step a code was accepted for, so none is accepted twice (docs/adr/0056)."""

    ENCRYPTED: ClassVar[EncryptedColumns] = EncryptedColumns(
        ciphertext="secret_ciphertext", key_id="key_id"
    )

    user = models.ForeignKey(
        User, on_delete=models.DB_CASCADE, related_name="mfa_factors", db_index=False
    )
    secret_ciphertext = models.BinaryField()
    key_id = models.CharField(max_length=16)
    confirmed_at = models.DateTimeField(null=True, blank=True)
    last_step = models.BigIntegerField(db_default=0)
    created_at = models.DateTimeField()

    class Meta:
        db_table = "mfa_factors"
        constraints = [
            models.UniqueConstraint(
                fields=["user"],
                condition=Q(confirmed_at__isnull=False),
                name="uq_mfa_factor_confirmed_per_user",
            ),
            models.UniqueConstraint(
                fields=["user"],
                condition=Q(confirmed_at__isnull=True),
                name="uq_mfa_factor_pending_per_user",
            ),
            models.CheckConstraint(
                condition=Q(last_step__gte=0), name="ck_mfa_factor_last_step"
            ),
        ]

    def __str__(self) -> str:
        return f"second factor {self.pk} of {self.user_id}"


class MfaRecoveryCode(models.Model):
    """One single-use recovery code of an account, by its SHA-256."""

    user = models.ForeignKey(
        User,
        on_delete=models.DB_CASCADE,
        related_name="mfa_recovery_codes",
        db_index=False,
    )
    code_hash = FixedCharField(max_length=64)
    used_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField()

    class Meta:
        db_table = "mfa_recovery_codes"
        constraints = [
            models.UniqueConstraint(
                fields=["user", "code_hash"], name="uq_mfa_recovery_code_user_hash"
            ),
        ]

    def __str__(self) -> str:
        return f"recovery code {self.pk} of {self.user_id}"
