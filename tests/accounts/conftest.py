"""Bob, an account with a known password, and the per-email limit's clock. A module that
defines its own `bob` or `clock` uses its own."""

from collections.abc import Callable

import pytest

from accounts import services
from accounts.models import User

PASSWORD = "a long passphrase only Bob knows"
# 30 s into a clock minute.
MINUTE = 1_800_000_000 - 1_800_000_000 % 60
T = MINUTE + 30


@pytest.fixture
def bob() -> User:
    return User.objects.create_user("bob@example.com", PASSWORD)


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> Callable[[float], None]:
    """Pins the per-email limit's clock at T; call it to move it."""

    def at(moment: float) -> None:
        monkeypatch.setattr(services, "attempts_clock", lambda: moment)

    at(T)
    return at
