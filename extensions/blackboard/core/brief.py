"""Deterministic human-readable notification briefs."""

from __future__ import annotations

from .errors import ValidationError

MAX_BRIEF_LENGTH = 150


def _normalize(value: object) -> str:
    if value is None:
        return ""
    return " ".join(str(value).split())


def format_brief(
    state: str,
    task_id: str,
    reason: str | None = None,
    *,
    max_chars: int = MAX_BRIEF_LENGTH,
) -> str:
    """Build a neutral, whitespace-normalized brief capped at max_chars code points."""
    if (
        not isinstance(max_chars, int)
        or isinstance(max_chars, bool)
        or max_chars < 1
        or max_chars > MAX_BRIEF_LENGTH
    ):
        raise ValidationError(
            f"max_chars must be an integer between 1 and {MAX_BRIEF_LENGTH}"
        )
    state_text = _normalize(state)
    task_text = _normalize(task_id)
    reason_text = _normalize(reason)
    if reason_text:
        text = f"Task {task_text} {state_text}: {reason_text}"
    else:
        text = f"Task {task_text} {state_text}"
    text = " ".join(text.split())
    if len(text) > max_chars:
        if max_chars == MAX_BRIEF_LENGTH:
            text = text[: MAX_BRIEF_LENGTH - 3] + "…"
        elif max_chars == 1:
            text = text[:1]
        else:
            text = text[: max_chars - 1] + "…"
    return text
