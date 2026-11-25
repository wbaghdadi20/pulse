import uuid
from datetime import datetime
from typing import ClassVar

from django.contrib.auth.base_user import AbstractBaseUser, BaseUserManager
from django.db import models
from django.db.models import Q
from django.db.models.functions import Lower

from core.db import FixedCharField

# A session's label is the User-Agent it was opened with, cut to this length.
LABEL_MAX_LENGTH = 100


class UserManager(BaseUserManager["User"]):
    @classmethod
    def normalize_email(cls, email: str | None) -> str:
        """Lowercase all of it. Django's version keeps the case of the part before @."""
        return (email or "").strip().lower()

    def create_user(self, email: str, password: str | None = None) -> "User":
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


class Session(models.Model):
    """One login: it lasts until `expires_at`, 30 days after it began and never moved,
    or until it is revoked. Its id is the `sid` claim of every access token it issues."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    # Indexed below for open sessions only.
    user = models.ForeignKey(
        User, on_delete=models.DB_CASCADE, related_name="sessions", db_index=False
    )
    label = models.CharField(max_length=LABEL_MAX_LENGTH, blank=True)
    created_at = models.DateTimeField()
    last_used_at = models.DateTimeField()
    expires_at = models.DateTimeField()
    revoked_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        db_table = "sessions"
        indexes = [
            models.Index(
                fields=["user"],
                condition=Q(revoked_at__isnull=True),
                name="ix_session_user_open",
            ),
        ]

    def __str__(self) -> str:
        return f"session {self.pk} of {self.user_id}"


def session_is_open(session_id: uuid.UUID, now: datetime, through: str = "") -> Q:
    """The session `session_id`, neither revoked nor expired at `now`. `through` is the
    path to it from another model: "user__sessions__" from a membership."""
    return Q(
        **{
            f"{through}id": session_id,
            f"{through}revoked_at__isnull": True,
            f"{through}expires_at__gt": now,
        }
    )


class RefreshToken(models.Model):
    """One refresh token of a session. Only its sha256 is kept; it works once, until
    `expires_at`, and only while its session is open."""

    session = models.ForeignKey(
        Session, on_delete=models.DB_CASCADE, related_name="refresh_tokens"
    )
    token_hash = FixedCharField(max_length=64)
    created_at = models.DateTimeField()
    used_at = models.DateTimeField(null=True, blank=True)
    # The token this one was exchanged for.
    replaced_by = models.ForeignKey(
        "self", null=True, blank=True, on_delete=models.DB_SET_NULL, related_name="+"
    )
    # Its own end, apart from the session's: the earlier of 30 days and the session's.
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
    """Something that happened to an account, kept for its owner to look at."""

    class Action(models.TextChoices):
        LOGIN = "login"
        LOGIN_FAILED = "login_failed"
        LOGOUT = "logout"
        REFRESH_REUSED = "refresh_reused"
        REAUTH = "reauth"
        REAUTH_FAILED = "reauth_failed"

    # Indexed below with `at`.
    user = models.ForeignKey(
        User, on_delete=models.DB_CASCADE, related_name="events", db_index=False
    )
    action = models.CharField(max_length=32, choices=Action.choices)
    # The client's address, inet. None when what reached Pulse was not an address.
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
