from core.errors import ConflictError, InvalidInputError, NotFoundError


class TeamNotFound(NotFoundError):
    def __init__(self, pk: int) -> None:
        super().__init__(f"Team {pk} not found.")
        self.pk = pk


class UnknownTeam(InvalidInputError):
    def __init__(self, field: str) -> None:
        super().__init__("No team of this organization has this id.", field=field)


class TeamNameTaken(ConflictError):
    def __init__(self, name: str) -> None:
        super().__init__(f'A team named "{name}" exists.')
        self.name = name


class TeamHasMonitors(ConflictError):
    def __init__(self, count: int) -> None:
        them = "it" if count == 1 else "them"
        monitors = "monitor" if count == 1 else "monitors"
        super().__init__(
            f"This team has {count} {monitors}. Move {them} to another team or to "
            "organization level first."
        )
        self.count = count


class TeamHasKeys(ConflictError):
    def __init__(self, count: int) -> None:
        them = "it" if count == 1 else "them"
        keys = "API key" if count == 1 else "API keys"
        super().__init__(f"This team has {count} {keys} in use. Revoke {them} first.")
        self.count = count


class TeamHasRoutes(ConflictError):
    def __init__(self, count: int) -> None:
        them = "it" if count == 1 else "them"
        routes = "1 route filters" if count == 1 else f"{count} routes filter"
        super().__init__(f"{routes} on this team. Change or delete {them} first.")
        self.count = count


class TeamMemberNotFound(NotFoundError):
    def __init__(self, team_pk: int, membership_pk: int) -> None:
        super().__init__(f"Membership {membership_pk} is not in team {team_pk}.")
        self.team_pk = team_pk
        self.membership_pk = membership_pk


class AlreadyInTeam(ConflictError):
    def __init__(self, email: str) -> None:
        super().__init__(f"{email} is already in this team.")
        self.email = email
