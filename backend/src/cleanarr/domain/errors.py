"""Domain-level exceptions."""


class CleanArrError(Exception):
    """Base CleanArr exception."""


class ExternalServiceError(CleanArrError):
    """Raised when a downstream service cannot be used."""

    def __init__(self, system: str, message: str, *, status_code: int | None = None) -> None:
        super().__init__(message)
        self.system = system
        self.message = message
        self.status_code = status_code


class ResourceNotFoundError(ExternalServiceError):
    """Raised when a downstream resource is absent."""


class JellyfinDeleteResponseLost(ExternalServiceError):
    """Jellyfin may have received DELETE before the transport failed."""

    def __init__(self, outcome: str, *, status_code: int | None = None) -> None:
        super().__init__("jellyfin", "The Jellyfin DELETE response was lost.", status_code=status_code)
        self.outcome = outcome


class AuthenticationError(ExternalServiceError):
    """Raised when a downstream service rejects credentials."""
