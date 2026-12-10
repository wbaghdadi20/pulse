"""Marking an API operation deprecated: the schema says so, and its answers carry
Deprecation (RFC 9745), Sunset (RFC 8594) and a Link to the notice (docs/adr/0041)."""

from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from typing import Any

from django.utils.http import http_date
from drf_spectacular.utils import extend_schema

# The API compatibility promise (README, API, Compatibility).
MIN_NOTICE = timedelta(days=90)
ATTRIBUTE = "pulse_deprecation"


@dataclass(frozen=True)
class Deprecation:
    since: date
    sunset: date
    link: str

    def __post_init__(self) -> None:
        if self.sunset < self.since + MIN_NOTICE:
            raise ValueError(
                f"sunset {self.sunset} is less than {MIN_NOTICE.days} days after "
                f"{self.since}: clients are promised at least that much notice"
            )

    def headers(self) -> dict[str, str]:
        return {
            # A Structured Field Date (RFC 9651 3.3.7): @ and the Unix seconds.
            "Deprecation": f"@{_midnight(self.since)}",
            "Sunset": http_date(_midnight(self.sunset)),
            "Link": f'<{self.link}>; rel="deprecation"',
        }


def deprecated[F: Callable[..., Any]](
    *, since: date, sunset: date, link: str
) -> Callable[[F], F]:
    """For an APIView's method, above or below its own extend_schema."""
    notice = Deprecation(since, sunset, link)
    schema = extend_schema(deprecated=True, extensions={"x-sunset": sunset.isoformat()})

    def mark(method: F) -> F:
        marked = schema(method)
        setattr(marked, ATTRIBUTE, notice)
        return marked

    return mark


def _midnight(day: date) -> int:
    return int(datetime(day.year, day.month, day.day, tzinfo=UTC).timestamp())
