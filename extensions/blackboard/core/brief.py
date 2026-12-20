"""Deterministic human-readable notification briefs.

Compatibility facade over the repository-root ``core/protocol.py``.
"""

from __future__ import annotations

from .errors import ValidationError
from .protocol import (
    MAX_BRIEF_LENGTH,
    ProtocolError as _ProtocolError,
    format_brief as _shared_format_brief,
)


def format_brief(
    state: str,
    task_id: str,
    reason: str | None = None,
    *,
    title: str | None = None,
    commit_sha: str | None = None,
    max_chars: int = MAX_BRIEF_LENGTH,
) -> str:
    """Build a neutral, whitespace-normalized brief capped at max_chars."""
    try:
        return _shared_format_brief(
            state,
            task_id,
            reason,
            title=title,
            commit_sha=commit_sha,
            max_chars=max_chars,
        )
    except _ProtocolError as exc:
        raise ValidationError(str(exc)) from exc


__all__ = ["MAX_BRIEF_LENGTH", "format_brief"]
