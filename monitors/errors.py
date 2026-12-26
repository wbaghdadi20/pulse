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


class FilterTooSlow(UnavailableError):
    """?routed= took report_time.DEADLINE_S."""

    def __init__(self) -> None:
        super().__init__(
            "Matching the monitors with the alert routes took too long. Ask for one "
            "team (`team`).",
            60,
        )


class RouteNotFound(NotFoundError):
    def __init__(self, pk: int) -> None:
        super().__init__(f"Route {pk} not found.")
        self.pk = pk


class UnknownTag(InvalidInputError):
    """A tag named in a body: another organization's and an unknown id read the same."""

    def __init__(self) -> None:
        super().__init__(
            "No tag of this organization has one of these ids.", field="tag_ids"
        )


class UnknownMonitor(InvalidInputError):
    """A monitor named in a body: another organization's, a deleted one's and an
    unknown id read the same."""

    def __init__(self) -> None:
        super().__init__(
            "No monitor of this organization has this id.", field="monitor_id"
        )


class UnknownDestination(InvalidInputError):
    """As UnknownMonitor; one of another layer too."""

    def __init__(self) -> None:
        super().__init__(
            "No destination of this organization has this id.", field="destination_id"
        )


class RouteLostItsTarget(InvalidInputError):
    """A purge removed the monitor the route named. Enabled as it is, it would send
    every monitor's alerts there: whoever enables it says which monitor's it sends."""

    def __init__(self) -> None:
        super().__init__(
            "Pulse switched this route off because the monitor it named was purged. "
            "To enable it, send the monitor_id it is for, or null for every monitor.",
            field="monitor_id",
        )


class TagNotFound(NotFoundError):
    def __init__(self, pk: int) -> None:
        super().__init__(f"Tag {pk} not found.")
        self.pk = pk


class TagNameTaken(ConflictError):
    def __init__(self, name: str) -> None:
        super().__init__(f'A tag named "{name}" exists.', code="name_taken")
        self.name = name


class TagInUse(ConflictError):
    """Without the tag, a route that filters on nothing else would match every
    monitor."""

    def __init__(self, routes: list[int]) -> None:
        super().__init__(
            "Alert routes filter on this tag. Take it off them first.",
            code="tag_in_use",
            routes=routes,
        )


class DaysNotStoredYet(UnavailableError):
    """More days of a report's period than report_sums.LIVE_DAYS are not stored
    yet: after the upgrade, or after the hourly job stopped."""

    def __init__(self) -> None:
        super().__init__(
            "Some days of this period are not stored yet: the hourly roll-up stores "
            "31 a run. Try again after the next run.",
            900,
        )
