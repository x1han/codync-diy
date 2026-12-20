"""Shared exit-code, brief, and review-marker protocol helpers."""

from __future__ import annotations

import hashlib
import json
import posixpath
import re
from pathlib import Path
from typing import Any

EXIT_OK = 0
EXIT_BLOCK = 1
EXIT_UNDECIDABLE = 2
EXIT_RESULT_MAP = {0: "PASS", 1: "BLOCK", 2: "UNDECIDABLE"}
RESULT_EXIT_MAP = {value: key for key, value in EXIT_RESULT_MAP.items()}

MAX_BRIEF_LENGTH = 150
SELF_REVIEW_MARKER = "lens-self-review"
DEFECT_KEYS = ("file", "line", "rule_id", "summary", "repro_cmd")
LENS_OUTPUT_KEYS = ("role_id", "exit_code", "defects", "patch_diff", "session_id")
_DRIVE_RE = re.compile(r"^[A-Za-z]:")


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


def _is_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _fail(field: str, message: str) -> None:
    raise ProtocolError(f"{field}: {message}")


def _check_keys(
    obj: dict,
    field: str,
    *,
    required: tuple[str, ...],
    optional: tuple[str, ...] = (),
) -> None:
    allowed = set(required) | set(optional)
    unknown = sorted(set(obj.keys()) - allowed)
    if unknown:
        _fail(field, f"unknown field(s): {', '.join(unknown)}")
    missing = [key for key in required if key not in obj]
    if missing:
        _fail(field, f"missing required field(s): {', '.join(missing)}")


def _nonempty_str(value: Any, field: str, max_len: int = 4000) -> str:
    if not isinstance(value, str) or value == "" or value.strip() == "":
        _fail(field, "must be a non-empty string")
    if len(value) > max_len:
        _fail(field, f"must be at most {max_len} characters")
    return value


def _safe_identifier(value: Any, field: str, max_len: int = 200) -> str:
    text = _nonempty_str(value, field, max_len)
    if (
        text in (".", "..")
        or "/" in text
        or "\\" in text
        or any(
            ch.isspace() or ord(ch) < 32 or ord(ch) == 0x7F
            for ch in text
        )
    ):
        _fail(
            field,
            "must be a safe identifier without path separators, whitespace, "
            "or control characters",
        )
    return text


def _validate_relative_path(path: Any, field: str) -> str:
    if not isinstance(path, str) or path == "":
        _fail(field, "must be a non-empty string")
    if "\x00" in path:
        _fail(field, "must not contain NUL")
    if path.startswith("/"):
        _fail(field, "must be a relative POSIX path (no leading '/')")
    if "\\" in path:
        _fail(field, "must not contain backslashes")
    if _DRIVE_RE.match(path):
        _fail(field, "must not contain a drive prefix")
    parts = path.split("/")
    for part in parts:
        if part == "":
            _fail(field, "must not contain empty path segments")
        if part == ".":
            _fail(field, "must not contain '.' path segments")
        if part == "..":
            _fail(field, "must not contain '..' path segments")
    if posixpath.normpath(path) != path:
        _fail(field, "must be a normalized POSIX relative path")
    return path


def validate_defect(defect: Any) -> dict:
    """Validate one lens defect object against the strict defect schema."""
    if not isinstance(defect, dict):
        _fail("defect", "must be an object")
    _check_keys(defect, "defect", required=DEFECT_KEYS)
    _validate_relative_path(defect["file"], "defect.file")
    if not _is_int(defect["line"]) or defect["line"] < 1:
        _fail("defect.line", "must be an integer >= 1")
    _nonempty_str(defect["rule_id"], "defect.rule_id", 200)
    _nonempty_str(defect["summary"], "defect.summary", 2000)
    if not isinstance(defect["repro_cmd"], str):
        _fail("defect.repro_cmd", "must be a string")
    if len(defect["repro_cmd"]) > 2000:
        _fail("defect.repro_cmd", "must be at most 2000 characters")
    return defect


def validate_lens_output(output: Any) -> dict:
    """Validate one complete lens output object against the strict schema."""
    if not isinstance(output, dict):
        _fail("lens_output", "must be an object")
    _check_keys(output, "lens_output", required=LENS_OUTPUT_KEYS)
    _safe_identifier(output["role_id"], "lens_output.role_id", 200)
    exit_code = output["exit_code"]
    if not _is_int(exit_code) or exit_code not in (0, 1, 2):
        _fail("lens_output.exit_code", "must be 0, 1 or 2")
    defects = output["defects"]
    if not isinstance(defects, list) or len(defects) > 1000:
        _fail("lens_output.defects", "must be an array of at most 1000 defects")
    for defect in defects:
        validate_defect(defect)
    if not isinstance(output["patch_diff"], str):
        _fail("lens_output.patch_diff", "must be a string")
    _nonempty_str(output["session_id"], "lens_output.session_id", 200)
    return output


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
    try:
        validate_lens_output(output)
    except ProtocolError:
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
    "DEFECT_KEYS",
    "LENS_OUTPUT_KEYS",
    "ProtocolError",
    "short_sha",
    "format_brief",
    "format_done_frame",
    "envelope",
    "exit_code_for_status",
    "validate_defect",
    "validate_lens_output",
    "has_lens_self_review_marker",
    "verify_lens_self_review_exit2",
]
