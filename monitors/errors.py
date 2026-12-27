from core.errors import (
    ConflictError,
    InvalidInputError,
    NotFoundError,
    UnavailableError,
)


class MonitorNotFound(NotFoundError):
    def __init__(self, pk: int) -> None:
        super().__init__(f"Monitor {pk} not found.")
        self.pk = pk


class MonitorNameTaken(ConflictError):
    def __init__(self, name: str) -> None:
        super().__init__(f'A monitor named "{name}" already exists.')
        self.name = name


class TimeoutNotBelowInterval(InvalidInputError):
    def __init__(self, interval_s: int) -> None:
        super().__init__(
            f"Must be less than interval_s ({interval_s} s).", field="timeout_s"
        )


class DegradedNotBelowTimeout(InvalidInputError):
    def __init__(self, timeout_s: int) -> None:
        super().__init__(
            f"Must be below timeout_s × 1000 ({timeout_s * 1000}).",
            field="degraded_latency_ms",
        )


class IncidentAlreadyOpen(ConflictError):
    def __init__(self, monitor_id: int, kind: str) -> None:
        super().__init__(f"Monitor {monitor_id} already has an open {kind} incident.")
        self.monitor_id = monitor_id
        self.kind = kind


class ReportTooSlow(UnavailableError):
    """A reliability report took report_time.DEADLINE_S."""

    def __init__(self) -> None:
        super().__init__(
            "The report took too long to compute. Ask for one team (`team`), or for a "
            "past month.",
            60,
        )


class StatusPageNotReady(UnavailableError):
    """Another request is building it, and there is no page to show meanwhile."""

    def __init__(self) -> None:
        super().__init__("This page is being made. Try again in a moment.", 1)


class DaysNotStoredYet(UnavailableError):
    """More days of a report's period than report_sums.LIVE_DAYS are not stored
    yet: after the upgrade, or after the hourly job stopped."""

    def __init__(self) -> None:
        super().__init__(
            "Some days of this period are not stored yet: the hourly roll-up stores "
            "31 a run. Try again after the next run.",
            900,
        )
