"""Exception types for the agent-blackboard core."""


class BoardError(Exception):
    """Base class for all board errors."""


class ValidationError(BoardError, ValueError):
    """Input or persisted object failed schema/semantic validation."""


class InvalidTransition(BoardError):
    """A state-machine transition is not allowed from the current state."""


class IntegrityError(BoardError):
    """Persisted board data is missing, tampered, or inconsistent."""


class LockTimeout(BoardError, TimeoutError):
    """Could not acquire a board lock within the configured timeout."""


class AuthorizationError(BoardError):
    """Actor is not authorized for the requested collaboration action."""
