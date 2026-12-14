"""What the database holds for password-reset links, whatever code writes them."""

from datetime import timedelta

import pytest
from django.db import IntegrityError, transaction
from django.utils import timezone

from accounts.models import PasswordReset, User
from core.db import delete_at_once, violated_constraint

pytestmark = pytest.mark.django_db

HASH = "a" * 64


def link_for(user: User, token_hash: str = HASH) -> PasswordReset:
    now = timezone.now()
    return PasswordReset.objects.create(
        user=user,
        token_hash=token_hash,
        created_at=now,
        expires_at=now + timedelta(minutes=30),
    )


def test_an_account_has_one_live_link_at_most(bob):
    link_for(bob)

    with pytest.raises(IntegrityError) as raised, transaction.atomic():
        link_for(bob, "b" * 64)

    assert violated_constraint(raised.value) == "uq_password_reset_user"


def test_two_accounts_never_share_a_token(bob):
    carol = User.objects.create_user("carol@example.com", "another long passphrase")
    link_for(bob)

    with pytest.raises(IntegrityError) as raised, transaction.atomic():
        link_for(carol)

    assert violated_constraint(raised.value) == "uq_password_reset_token_hash"


def test_deleting_an_account_deletes_its_link_in_the_database(bob):
    link_for(bob)
    delete_at_once(User.objects.filter(pk=bob.pk))

    assert not PasswordReset.objects.exists()
