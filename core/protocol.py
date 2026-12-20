"""Shared exit-code, brief, and review-marker protocol helpers."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any

EXIT_OK = 0
EXIT_BLOCK = 1
EXIT_UNDECIDABLE = 2
EXIT_RESULT_MAP = {0: "PASS", 1: "BLOCK", 2: "UNDECIDABLE"}
RESULT_EXIT_MAP = {value: key for key, value in EXIT_RESULT_MAP.items()}

MAX_BRIEF_LENGTH = 150
SELF_REVIEW_MARKER = "lens-self-review"


class ProtocolError(ValueError):
    """A deterministic protocol/formatting failure."""


def _normalize(value: object) -> str:
    if value is None:
        return ""
    return " ".join(str(value).split())


def short_sha(value: Any, length: int = 8) -> str:
    """Return a short lowercase SHA prefix, or a compact non-empty token."""
    if value is None:
        return ""
    text = str(value).strip().lower()
    if not text:
        return ""
    return text[: max(1, min(length, len(text)))]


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
    if (
        not isinstance(max_chars, int)
        or isinstance(max_chars, bool)
        or max_chars < 1
        or max_chars > MAX_BRIEF_LENGTH
    ):
        raise ProtocolError(
            f"max_chars must be an integer between 1 and {MAX_BRIEF_LENGTH}"
        )
    state_text = _normalize(state)
    task_text = _normalize(task_id)
    reason_text = _normalize(reason)
    title_text = _normalize(title)
    sha_text = short_sha(commit_sha)
    frame = f"Task {task_text} {state_text}"
    if title_text:
        frame += f" [{title_text}]"
    if sha_text:
        frame += f" sha={sha_text}"
    if reason_text:
        text = f"{frame}: {reason_text}"
    else:
        text = frame
    text = " ".join(text.split())
    if len(text) > max_chars:
        if max_chars == MAX_BRIEF_LENGTH:
            text = text[: MAX_BRIEF_LENGTH - 3] + "…"
        elif max_chars == 1:
            text = text[:1]
        else:
            text = text[: max_chars - 1] + "…"
    return text


def format_done_frame(
    task_id: str,
    *,
    title: str | None = None,
    commit_sha: str | None = None,
    reason: str | None = None,
    max_chars: int = MAX_BRIEF_LENGTH,
) -> str:
    return format_brief(
        "DONE",
        task_id,
        reason,
        title=title,
        commit_sha=commit_sha,
        max_chars=max_chars,
    )


def envelope(
    status: str,
    checks: list[dict] | None = None,
    *,
    schema: str = "codync-diy/result/v1",
    **extra: Any,
) -> dict:
    """Build a structured 0/1/2 result envelope."""
    if status not in RESULT_EXIT_MAP:
        raise ProtocolError(f"status must be one of {sorted(RESULT_EXIT_MAP)}")
    body = {"schema": schema, "status": status, "checks": list(checks or [])}
    body.update(extra)
    return body


def exit_code_for_status(status: str) -> int:
    try:
        return RESULT_EXIT_MAP[status]
    except KeyError as exc:
        raise ProtocolError(f"unknown status {status!r}") from exc


def has_lens_self_review_marker(output: Any) -> bool:
    """True only for a synthetic exit-2 self-review abstention output."""
    if not isinstance(output, dict) or output.get("exit_code") != EXIT_UNDECIDABLE:
        return False
    defects = output.get("defects")
    if not isinstance(defects, list):
        return False
    return any(
        isinstance(defect, dict) and defect.get("rule_id") == SELF_REVIEW_MARKER
        for defect in defects
    )


def verify_lens_self_review_exit2(entry: Any, task_dir: str | Path) -> bool:
    """Verify the persisted lens output behind a bundle exit-2 self-review entry."""
    if not isinstance(entry, dict) or entry.get("exit_code") != EXIT_UNDECIDABLE:
        return False
    handle = entry.get("output")
    if not isinstance(handle, dict):
        return False
    rel_path = handle.get("path")
    expected_sha = handle.get("sha256")
    if not isinstance(rel_path, str) or not isinstance(expected_sha, str):
        return False
    base = Path(task_dir).resolve()
    try:
        target = (base / rel_path).resolve()
        target.relative_to(base)
    except (OSError, ValueError):
        return False
    if not target.is_file():
        return False
    try:
        raw = target.read_bytes()
    except OSError:
        return False
    if hashlib.sha256(raw).hexdigest() != expected_sha.lower():
        return False
    try:
        output = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return False
    return has_lens_self_review_marker(output)


__all__ = [
    "EXIT_OK",
    "EXIT_BLOCK",
    "EXIT_UNDECIDABLE",
    "EXIT_RESULT_MAP",
    "RESULT_EXIT_MAP",
    "MAX_BRIEF_LENGTH",
    "SELF_REVIEW_MARKER",
    "ProtocolError",
    "short_sha",
    "format_brief",
    "format_done_frame",
    "envelope",
    "exit_code_for_status",
    "has_lens_self_review_marker",
    "verify_lens_self_review_exit2",
]
