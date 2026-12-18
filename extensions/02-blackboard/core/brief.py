"""Deterministic human-readable notification briefs."""

from __future__ import annotations

MAX_BRIEF_LENGTH = 150


def _normalize(value: object) -> str:
    if value is None:
        return ""
    return " ".join(str(value).split())


def format_brief(state: str, task_id: str, reason: str | None = None) -> str:
    """Build a neutral, whitespace-normalized brief capped at 150 code points."""
    state_text = _normalize(state)
    task_text = _normalize(task_id)
    reason_text = _normalize(reason)
    if reason_text:
        text = f"Task {task_text} {state_text}: {reason_text}"
    else:
        text = f"Task {task_text} {state_text}"
    text = " ".join(text.split())
    if len(text) > MAX_BRIEF_LENGTH:
        text = text[: MAX_BRIEF_LENGTH - 3] + "…"
    return text
