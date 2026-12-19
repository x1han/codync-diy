"""Deterministic circuit breaker for consecutive failed rounds."""

from __future__ import annotations

from .errors import ValidationError


def decide(failed_rounds: int, max_failed_rounds: int) -> str:
    """Return RETRY while failed_rounds < max_failed_rounds, else BLOCK."""
    if not isinstance(failed_rounds, int) or isinstance(failed_rounds, bool):
        raise ValidationError("failed_rounds must be an integer")
    if not isinstance(max_failed_rounds, int) or isinstance(max_failed_rounds, bool):
        raise ValidationError("max_failed_rounds must be an integer")
    if failed_rounds < 0:
        raise ValidationError("failed_rounds must be >= 0")
    if max_failed_rounds < 1 or max_failed_rounds > 10:
        raise ValidationError("max_failed_rounds must be between 1 and 10")
    if failed_rounds < max_failed_rounds:
        return "RETRY"
    return "BLOCK"
