from core.errors import ConflictError, InvalidInputError, NotFoundError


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
