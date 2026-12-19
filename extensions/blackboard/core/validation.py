"""Strict stdlib validators mirroring the agent-blackboard JSON Schemas.

Runtime code depends only on the Python standard library. The validators are
intentionally explicit so the board rejects unknown fields, malformed paths,
invalid timestamps, and inconsistent verdicts before writing anything to disk.
"""

from __future__ import annotations

import copy
import datetime as _dt
import fnmatch
import hashlib
import json
import os
import posixpath
import re
from pathlib import Path
from typing import Any

from .errors import ValidationError

STATES = (
    "SPEC_READY",
    "IN_PROGRESS",
    "GATE_CHECKING",
    "VERIFYING",
    "DONE",
    "BLOCKED_FOR_HUMAN",
)
TERMINAL_STATES = ("DONE", "BLOCKED_FOR_HUMAN")

SPEC_SCHEMA_VERSION = "1.1.0"
OBJECT_SCHEMA_VERSION = "1.0.0"

ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{2,63}$")
ATTEMPT_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{2,127}$")
CHECK_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
GIT_SHA_RE = re.compile(r"^(?:[0-9a-f]{40}|[0-9a-f]{64})$")
SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
TIMESTAMP_RE = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z$")
DRIVE_RE = re.compile(r"^[A-Za-z]:")

RESERVED_CHECK_IDS = frozenset({"baseline-integrity", "frozen-boundaries"})

HISTORY_EVENTS = (
    "CREATE",
    "SPEC_UPDATED",
    "DISPATCH",
    "SUBMIT_ARTIFACT",
    "ARTIFACT_REVISED",
    "GATE_PASS",
    "GATE_FAIL",
    "GATE_UNDECIDABLE",
    "VERIFY_PASS",
    "VERIFY_FAIL",
    "VERIFY_UNDECIDABLE",
    "ESCALATE",
    "NOTIFY_ACK",
    "CHILD_BLOCKED",
)

EXIT_RESULT_MAP = {0: "PASS", 1: "BLOCK", 2: "UNDECIDABLE"}


def canonical_json(obj: Any) -> str:
    """Canonical UTF-8 JSON text with sorted keys, compact separators, LF."""
    return json.dumps(obj, ensure_ascii=False, sort_keys=True, separators=(",", ":")) + "\n"


def canonical_bytes(obj: Any) -> bytes:
    return canonical_json(obj).encode("utf-8")


def sha256_hex(data: bytes | str) -> str:
    if isinstance(data, str):
        data = data.encode("utf-8")
    return hashlib.sha256(data).hexdigest()


def _fail(field: str, message: str) -> None:
    raise ValidationError(f"{field}: {message}")


def _is_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _require_dict(value: Any, field: str) -> dict:
    if not isinstance(value, dict):
        _fail(field, "must be an object")
    return value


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


def _valid_str(value: Any, field: str, min_len: int, max_len: int) -> str:
    if not isinstance(value, str):
        _fail(field, "must be a string")
    if len(value) < min_len or len(value) > max_len:
        _fail(field, f"length must be between {min_len} and {max_len}")
    return value


def _valid_int(value: Any, field: str, minimum: int, maximum: int | None = None) -> int:
    if not _is_int(value):
        _fail(field, "must be an integer")
    if value < minimum or (maximum is not None and value > maximum):
        if maximum is None:
            _fail(field, f"must be >= {minimum}")
        _fail(field, f"must be between {minimum} and {maximum}")
    return value


def validate_timestamp(value: Any, field: str = "timestamp") -> str:
    """Validate a strict UTC RFC 3339 timestamp: YYYY-MM-DDTHH:MM:SSZ."""
    if not isinstance(value, str) or not TIMESTAMP_RE.match(value):
        _fail(field, "must be a UTC timestamp formatted YYYY-MM-DDTHH:MM:SSZ")
    try:
        _dt.datetime.strptime(value, "%Y-%m-%dT%H:%M:%SZ")
    except ValueError:
        _fail(field, "is not a real calendar timestamp")
    return value


def validate_id(value: Any, field: str = "id") -> str:
    if not isinstance(value, str) or not ID_RE.match(value):
        _fail(field, "must match ^[A-Za-z0-9][A-Za-z0-9._-]{2,63}$")
    if value in (".", ".."):
        _fail(field, "invalid identifier")
    return value


def validate_sha256(value: Any, field: str = "sha256") -> str:
    if not isinstance(value, str) or not SHA256_RE.match(value):
        _fail(field, "must be a lowercase 64-character hex sha256")
    return value


def validate_git_sha(value: Any, field: str = "commit") -> str:
    if not isinstance(value, str) or not GIT_SHA_RE.match(value):
        _fail(field, "must be a 40 or 64 character lowercase hex git object id")
    return value


def _validate_relative_path(path: Any, field: str, *, allow_dot: bool = False) -> str:
    if not isinstance(path, str) or path == "":
        _fail(field, "must be a non-empty string")
    if "\x00" in path:
        _fail(field, "must not contain NUL")
    if allow_dot and path == ".":
        return path
    if path.startswith("/"):
        _fail(field, "must be a relative POSIX path (no leading '/')")
    if "\\" in path:
        _fail(field, "must not contain backslashes")
    if DRIVE_RE.match(path):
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


def validate_repo_path(path: Any, field: str = "path", *, allow_dot: bool = False) -> str:
    return _validate_relative_path(path, field, allow_dot=allow_dot)


def validate_glob_pattern(pattern: Any, field: str = "glob") -> str:
    if not isinstance(pattern, str) or pattern == "":
        _fail(field, "must be a non-empty string")
    if len(pattern) > 500:
        _fail(field, "must be at most 500 characters")
    if "\x00" in pattern:
        _fail(field, "must not contain NUL")
    if pattern.startswith("/"):
        _fail(field, "must be a relative POSIX pattern")
    if "\\" in pattern:
        _fail(field, "must not contain backslashes")
    if DRIVE_RE.match(pattern):
        _fail(field, "must not contain a drive prefix")
    parts = pattern.split("/")
    for part in parts:
        if part in ("", ".", ".."):
            _fail(field, "must not contain empty, '.' or '..' segments")
        # Validate character classes are closed and non-empty.
        i = 0
        while i < len(part):
            if part[i] == "[":
                j = part.find("]", i + 1)
                if j == -1 or j == i + 1:
                    _fail(field, "contains an invalid character class")
                i = j + 1
            else:
                i += 1
    return pattern


def glob_match(pattern: str, path: str) -> bool:
    """Case-sensitive segment glob: '**' crosses segments, others fnmatchcase."""
    pat_segments = pattern.split("/")
    path_segments = path.split("/")
    memo: dict[tuple[int, int], bool] = {}

    def _match(i: int, j: int) -> bool:
        key = (i, j)
        if key in memo:
            return memo[key]
        if i == len(pat_segments):
            result = j == len(path_segments)
        elif pat_segments[i] == "**":
            result = _match(i + 1, j) or (
                j < len(path_segments) and _match(i, j + 1)
            )
        else:
            result = (
                j < len(path_segments)
                and fnmatch.fnmatchcase(path_segments[j], pat_segments[i])
                and _match(i + 1, j + 1)
            )
        memo[key] = result
        return result

    return _match(0, 0)


def normalize_spec(spec: dict) -> dict:
    """Return a copy of a Spec with documented defaults filled in."""
    out = copy.deepcopy(_require_dict(spec, "spec"))
    if "max_failed_rounds" not in out:
        out["max_failed_rounds"] = 2
    if "gate_git_metadata" not in out:
        out["gate_git_metadata"] = False
    commands = out.get("acceptance_commands")
    if isinstance(commands, list):
        for command in commands:
            if isinstance(command, dict):
                command.setdefault("cwd", ".")
                command.setdefault("timeout_seconds", 600)
    return out


def validate_spec(spec: Any) -> dict:
    spec = _require_dict(spec, "spec")
    _check_keys(
        spec,
        "spec",
        required=(
            "schema_version",
            "task_id",
            "title",
            "objective",
            "workspace",
            "frozen_boundaries",
            "acceptance_commands",
            "created_at",
        ),
        optional=(
            "verification",
            "max_failed_rounds",
            "parent_task_id",
            "child_task_ids",
            "gate_git_metadata",
        ),
    )
    if spec["schema_version"] != SPEC_SCHEMA_VERSION:
        _fail("spec.schema_version", f"must be {SPEC_SCHEMA_VERSION!r}")
    validate_id(spec["task_id"], "spec.task_id")
    _valid_str(spec["title"], "spec.title", 1, 200)
    _valid_str(spec["objective"], "spec.objective", 1, 20000)

    workspace = _require_dict(spec["workspace"], "spec.workspace")
    _check_keys(workspace, "spec.workspace", required=("repo_root", "base_commit"))
    _valid_str(workspace["repo_root"], "spec.workspace.repo_root", 1, 1000)
    validate_git_sha(workspace["base_commit"], "spec.workspace.base_commit")

    frozen = _require_dict(spec["frozen_boundaries"], "spec.frozen_boundaries")
    _check_keys(
        frozen,
        "spec.frozen_boundaries",
        required=("paths",),
        optional=("notes",),
    )
    paths = frozen["paths"]
    if not isinstance(paths, list):
        _fail("spec.frozen_boundaries.paths", "must be an array")
    if len(paths) > 500:
        _fail("spec.frozen_boundaries.paths", "must have at most 500 items")
    seen_paths: set[str] = set()
    for idx, item in enumerate(paths):
        validate_glob_pattern(item, f"spec.frozen_boundaries.paths[{idx}]")
        if item in seen_paths:
            _fail("spec.frozen_boundaries.paths", "items must be unique")
        seen_paths.add(item)
    if "notes" in frozen:
        _valid_str(frozen["notes"], "spec.frozen_boundaries.notes", 1, 4000)

    commands = spec["acceptance_commands"]
    if not isinstance(commands, list):
        _fail("spec.acceptance_commands", "must be an array")
    if len(commands) < 1 or len(commands) > 32:
        _fail("spec.acceptance_commands", "must contain between 1 and 32 items")
    seen_check_ids: set[str] = set()
    for idx, command in enumerate(commands):
        field = f"spec.acceptance_commands[{idx}]"
        command = _require_dict(command, field)
        _check_keys(
            command,
            field,
            required=("id", "command"),
            optional=("cwd", "timeout_seconds"),
        )
        cid = command["id"]
        if not isinstance(cid, str) or not CHECK_ID_RE.match(cid):
            _fail(f"{field}.id", "must match ^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
        if cid in RESERVED_CHECK_IDS:
            _fail(f"{field}.id", "uses a reserved synthetic check id")
        if cid in seen_check_ids:
            _fail(f"{field}.id", "must be unique within the Spec")
        seen_check_ids.add(cid)
        _valid_str(command["command"], f"{field}.command", 1, 4000)
        if "cwd" in command:
            validate_repo_path(command["cwd"], f"{field}.cwd", allow_dot=True)
        if "timeout_seconds" in command:
            _valid_int(command["timeout_seconds"], f"{field}.timeout_seconds", 1, 3600)

    if "verification" in spec:
        verification = _require_dict(spec["verification"], "spec.verification")
        _check_keys(
            verification,
            "spec.verification",
            required=(),
            optional=("instructions", "focus"),
        )
        if "instructions" in verification:
            _valid_str(
                verification["instructions"], "spec.verification.instructions", 1, 4000
            )
        if "focus" in verification:
            focus = verification["focus"]
            if not isinstance(focus, list) or len(focus) > 32:
                _fail("spec.verification.focus", "must be an array of at most 32 items")
            seen_focus: set[str] = set()
            for idx, item in enumerate(focus):
                _valid_str(item, f"spec.verification.focus[{idx}]", 1, 500)
                if item in seen_focus:
                    _fail("spec.verification.focus", "items must be unique")
                seen_focus.add(item)

    if "max_failed_rounds" in spec:
        _valid_int(spec["max_failed_rounds"], "spec.max_failed_rounds", 1, 10)
    if "gate_git_metadata" in spec and not isinstance(spec["gate_git_metadata"], bool):
        _fail("spec.gate_git_metadata", "must be a boolean")

    has_parent = "parent_task_id" in spec
    has_children = "child_task_ids" in spec
    if has_parent and has_children:
        _fail("spec", "parent_task_id and child_task_ids are mutually exclusive")
    if has_parent:
        validate_id(spec["parent_task_id"], "spec.parent_task_id")
    if has_children:
        children = spec["child_task_ids"]
        if not isinstance(children, list) or len(children) < 1 or len(children) > 32:
            _fail("spec.child_task_ids", "must be an array of 1..32 ids")
        seen_children: set[str] = set()
        for idx, child_id in enumerate(children):
            validate_id(child_id, f"spec.child_task_ids[{idx}]")
            if child_id in seen_children:
                _fail("spec.child_task_ids", "items must be unique")
            seen_children.add(child_id)
            if has_parent and child_id == spec["parent_task_id"]:
                _fail("spec.child_task_ids", "a task cannot reference itself")

    validate_timestamp(spec["created_at"], "spec.created_at")
    return spec


def validate_artifact(artifact: Any) -> dict:
    artifact = _require_dict(artifact, "artifact")
    _check_keys(
        artifact,
        "artifact",
        required=(
            "schema_version",
            "artifact_id",
            "task_id",
            "round",
            "producer",
            "workspace",
            "changed_files",
            "summary",
            "created_at",
        ),
        optional=("artifacts",),
    )
    if artifact["schema_version"] != OBJECT_SCHEMA_VERSION:
        _fail("artifact.schema_version", f"must be {OBJECT_SCHEMA_VERSION!r}")
    validate_id(artifact["artifact_id"], "artifact.artifact_id")
    validate_id(artifact["task_id"], "artifact.task_id")
    _valid_int(artifact["round"], "artifact.round", 1)
    _valid_str(artifact["producer"], "artifact.producer", 1, 200)

    workspace = _require_dict(artifact["workspace"], "artifact.workspace")
    _check_keys(
        workspace,
        "artifact.workspace",
        required=("repo_root", "base_commit", "branch", "commit_sha"),
    )
    _valid_str(workspace["repo_root"], "artifact.workspace.repo_root", 1, 1000)
    validate_git_sha(workspace["base_commit"], "artifact.workspace.base_commit")
    _valid_str(workspace["branch"], "artifact.workspace.branch", 1, 255)
    validate_git_sha(workspace["commit_sha"], "artifact.workspace.commit_sha")
    if workspace["commit_sha"] == workspace["base_commit"]:
        _fail("artifact.workspace.commit_sha", "must differ from base_commit")

    changed = artifact["changed_files"]
    if not isinstance(changed, list):
        _fail("artifact.changed_files", "must be an array")
    if len(changed) > 5000:
        _fail("artifact.changed_files", "must have at most 5000 items")
    seen_paths: set[str] = set()
    for idx, entry in enumerate(changed):
        field = f"artifact.changed_files[{idx}]"
        entry = _require_dict(entry, field)
        _check_keys(
            entry,
            field,
            required=("path", "change_type"),
            optional=("old_path",),
        )
        validate_repo_path(entry["path"], f"{field}.path")
        change_type = entry["change_type"]
        if change_type not in ("added", "modified", "deleted", "renamed"):
            _fail(f"{field}.change_type", "must be added, modified, deleted or renamed")
        if change_type == "renamed":
            if "old_path" not in entry:
                _fail(f"{field}.old_path", "is required for renamed files")
            validate_repo_path(entry["old_path"], f"{field}.old_path")
        elif "old_path" in entry:
            _fail(f"{field}.old_path", "is only allowed for renamed files")
        key = entry["path"].casefold() if os.name == "nt" else entry["path"]
        if key in seen_paths:
            _fail("artifact.changed_files", "path entries must be unique")
        seen_paths.add(key)

    _valid_str(artifact["summary"], "artifact.summary", 1, 2000)

    if "artifacts" in artifact:
        handles = artifact["artifacts"]
        if not isinstance(handles, list) or len(handles) > 128:
            _fail("artifact.artifacts", "must be an array of at most 128 items")
        for idx, handle in enumerate(handles):
            field = f"artifact.artifacts[{idx}]"
            handle = _require_dict(handle, field)
            _check_keys(
                handle,
                field,
                required=("path", "sha256"),
                optional=("description",),
            )
            validate_repo_path(handle["path"], f"{field}.path")
            validate_sha256(handle["sha256"], f"{field}.sha256")
            if "description" in handle:
                _valid_str(handle["description"], f"{field}.description", 1, 500)

    validate_timestamp(artifact["created_at"], "artifact.created_at")
    return artifact


def validate_verdict(verdict: Any) -> dict:
    verdict = _require_dict(verdict, "verdict")
    _check_keys(
        verdict,
        "verdict",
        required=(
            "schema_version",
            "verdict_id",
            "task_id",
            "artifact_id",
            "attempt_id",
            "round",
            "stage",
            "exit_code",
            "result",
            "reason",
            "produced_by",
            "created_at",
            "checks",
        ),
        optional=("producer_session_id",),
    )
    if verdict["schema_version"] != OBJECT_SCHEMA_VERSION:
        _fail("verdict.schema_version", f"must be {OBJECT_SCHEMA_VERSION!r}")
    validate_id(verdict["verdict_id"], "verdict.verdict_id")
    validate_id(verdict["task_id"], "verdict.task_id")
    validate_id(verdict["artifact_id"], "verdict.artifact_id")
    attempt_id = verdict["attempt_id"]
    if not isinstance(attempt_id, str) or not ATTEMPT_RE.match(attempt_id):
        _fail(
            "verdict.attempt_id",
            "must match ^[A-Za-z0-9][A-Za-z0-9._:-]{2,127}$",
        )
    _valid_int(verdict["round"], "verdict.round", 1)
    stage = verdict["stage"]
    if stage not in ("gate", "verify"):
        _fail("verdict.stage", "must be gate or verify")
    exit_code = verdict["exit_code"]
    if not _is_int(exit_code) or exit_code not in (0, 1, 2):
        _fail("verdict.exit_code", "must be 0, 1 or 2")
    expected_result = EXIT_RESULT_MAP[exit_code]
    if verdict["result"] != expected_result:
        _fail("verdict.result", f"must be {expected_result!r} for exit_code {exit_code}")
    _valid_str(verdict["reason"], "verdict.reason", 1, 4000)
    produced_by = verdict["produced_by"]
    if produced_by not in ("gate_runner", "independent_subagent"):
        _fail("verdict.produced_by", "must be gate_runner or independent_subagent")
    if "producer_session_id" in verdict:
        _valid_str(verdict["producer_session_id"], "verdict.producer_session_id", 1, 200)
    if stage == "gate":
        if produced_by != "gate_runner":
            _fail("verdict.produced_by", "gate verdicts must be produced_by gate_runner")
    else:
        if produced_by != "independent_subagent":
            _fail(
                "verdict.produced_by",
                "verify verdicts must be produced_by independent_subagent",
            )
        if "producer_session_id" not in verdict:
            _fail("verdict.producer_session_id", "is required for verify verdicts")

    checks = verdict["checks"]
    if not isinstance(checks, list) or len(checks) < 1 or len(checks) > 64:
        _fail("verdict.checks", "must be an array of 1..64 items")
    for idx, check in enumerate(checks):
        field = f"verdict.checks[{idx}]"
        check = _require_dict(check, field)
        _check_keys(
            check,
            field,
            required=("id", "exit_code"),
            optional=("raw_exit_code", "duration_ms", "reason", "log"),
        )
        cid = check["id"]
        if not isinstance(cid, str) or len(cid) < 1 or len(cid) > 128:
            _fail(f"{field}.id", "must be a string of 1..128 characters")
        if not _is_int(check["exit_code"]) or check["exit_code"] not in (0, 1, 2):
            _fail(f"{field}.exit_code", "must be 0, 1 or 2")
        if "raw_exit_code" in check:
            _valid_int(check["raw_exit_code"], f"{field}.raw_exit_code", 0, 255)
        if "duration_ms" in check:
            _valid_int(check["duration_ms"], f"{field}.duration_ms", 0, 86400000)
        if "reason" in check:
            _valid_str(check["reason"], f"{field}.reason", 1, 1000)
        if "log" in check:
            log = _require_dict(check["log"], f"{field}.log")
            _check_keys(log, f"{field}.log", required=("path",), optional=("sha256",))
            _valid_str(log["path"], f"{field}.log.path", 1, 1000)
            if "sha256" in log:
                validate_sha256(log["sha256"], f"{field}.log.sha256")

    validate_timestamp(verdict["created_at"], "verdict.created_at")
    return verdict


def validate_state(state: Any) -> dict:
    state = _require_dict(state, "state")
    _check_keys(
        state,
        "state",
        required=(
            "schema_version",
            "task_id",
            "state",
            "seq",
            "round",
            "failed_rounds",
            "max_failed_rounds",
            "spec_sha256",
            "created_at",
            "updated_at",
            "round_started_at",
            "active_attempt_id",
            "active_artifact_id",
            "active_artifact_sha256",
            "last_verdict_id",
            "last_verdict_sha256",
            "finished_at",
            "blocked_reason",
            "notification",
            "parent_task_id",
            "child_task_ids",
        ),
    )
    if state["schema_version"] != OBJECT_SCHEMA_VERSION:
        _fail("state.schema_version", f"must be {OBJECT_SCHEMA_VERSION!r}")
    validate_id(state["task_id"], "state.task_id")
    if state["state"] not in STATES:
        _fail("state.state", "unknown state")
    _valid_int(state["seq"], "state.seq", 1)
    _valid_int(state["round"], "state.round", 0)
    _valid_int(state["failed_rounds"], "state.failed_rounds", 0)
    _valid_int(state["max_failed_rounds"], "state.max_failed_rounds", 1, 10)

    if state["spec_sha256"] is not None:
        validate_sha256(state["spec_sha256"], "state.spec_sha256")
    validate_timestamp(state["created_at"], "state.created_at")
    validate_timestamp(state["updated_at"], "state.updated_at")
    if state["round_started_at"] is not None:
        validate_timestamp(state["round_started_at"], "state.round_started_at")

    if state["active_attempt_id"] is not None:
        if not isinstance(state["active_attempt_id"], str) or not ATTEMPT_RE.match(
            state["active_attempt_id"]
        ):
            _fail(
                "state.active_attempt_id",
                "must match ^[A-Za-z0-9][A-Za-z0-9._:-]{2,127}$",
            )
    if state["active_artifact_id"] is not None:
        validate_id(state["active_artifact_id"], "state.active_artifact_id")
    if state["active_artifact_sha256"] is not None:
        validate_sha256(
            state["active_artifact_sha256"], "state.active_artifact_sha256"
        )
    if (state["active_artifact_id"] is None) != (
        state["active_artifact_sha256"] is None
    ):
        _fail("state.active_artifact", "id and sha256 must both be set or both null")
    if state["last_verdict_id"] is not None:
        validate_id(state["last_verdict_id"], "state.last_verdict_id")
    if state["last_verdict_sha256"] is not None:
        validate_sha256(state["last_verdict_sha256"], "state.last_verdict_sha256")
    if (state["last_verdict_id"] is None) != (state["last_verdict_sha256"] is None):
        _fail("state.last_verdict", "id and sha256 must both be set or both null")
    if state["finished_at"] is not None:
        validate_timestamp(state["finished_at"], "state.finished_at")

    blocked_reason = state["blocked_reason"]
    if blocked_reason is not None:
        _valid_str(blocked_reason, "state.blocked_reason", 1, 4000)

    notification = state["notification"]
    if notification is not None:
        notification = _require_dict(notification, "state.notification")
        _check_keys(
            notification,
            "state.notification",
            required=("pending", "event_id", "state", "created_at"),
        )
        if not isinstance(notification["pending"], bool):
            _fail("state.notification.pending", "must be a boolean")
        _valid_str(notification["event_id"], "state.notification.event_id", 1, 200)
        if notification["state"] not in TERMINAL_STATES:
            _fail("state.notification.state", "must be DONE or BLOCKED_FOR_HUMAN")
        validate_timestamp(notification["created_at"], "state.notification.created_at")

    if state["parent_task_id"] is not None:
        validate_id(state["parent_task_id"], "state.parent_task_id")
    children = state["child_task_ids"]
    if not isinstance(children, list) or len(children) > 32:
        _fail("state.child_task_ids", "must be an array of at most 32 ids")
    seen_children: set[str] = set()
    for idx, child_id in enumerate(children):
        validate_id(child_id, f"state.child_task_ids[{idx}]")
        if child_id in seen_children:
            _fail("state.child_task_ids", "items must be unique")
        seen_children.add(child_id)

    if state["state"] in TERMINAL_STATES:
        if state["finished_at"] is None:
            _fail("state.finished_at", "is required in terminal states")
        if notification is None:
            _fail("state.notification", "is required in terminal states")
        if notification["state"] != state["state"]:
            _fail("state.notification.state", "must match state.state")
        if state["state"] == "DONE" and blocked_reason is not None:
            _fail("state.blocked_reason", "must be null for DONE")
        if state["state"] == "BLOCKED_FOR_HUMAN" and blocked_reason is None:
            _fail("state.blocked_reason", "is required for BLOCKED_FOR_HUMAN")
    else:
        if state["finished_at"] is not None:
            _fail("state.finished_at", "must be null before terminal state")
        if notification is not None:
            _fail("state.notification", "must be null before terminal state")
        if blocked_reason is not None:
            _fail("state.blocked_reason", "must be null before terminal state")
        if state["state"] in ("IN_PROGRESS", "GATE_CHECKING", "VERIFYING") and state["active_attempt_id"] is None:
            _fail("state.active_attempt_id", "is required in active states")
    return state


def validate_history_event(event: Any) -> dict:
    event = _require_dict(event, "history_event")
    _check_keys(
        event,
        "history_event",
        required=(
            "seq",
            "event",
            "from_state",
            "to_state",
            "round",
            "failed_rounds",
            "at",
            "payload",
            "state",
            "prev_hash",
            "entry_hash",
        ),
    )
    _valid_int(event["seq"], "history_event.seq", 1)
    if event["event"] not in HISTORY_EVENTS:
        _fail("history_event.event", "unknown history event")
    if event["from_state"] is not None and event["from_state"] not in STATES:
        _fail("history_event.from_state", "must be null or a known state")
    if event["to_state"] not in STATES:
        _fail("history_event.to_state", "must be a known state")
    _valid_int(event["round"], "history_event.round", 0)
    _valid_int(event["failed_rounds"], "history_event.failed_rounds", 0)
    validate_timestamp(event["at"], "history_event.at")
    _require_dict(event["payload"], "history_event.payload")
    state = validate_state(event["state"])
    validate_sha256(event["prev_hash"], "history_event.prev_hash")
    validate_sha256(event["entry_hash"], "history_event.entry_hash")
    if state["seq"] != event["seq"]:
        _fail("history_event.seq", "must match state.seq")
    if state["state"] != event["to_state"]:
        _fail("history_event.to_state", "must match state.state")
    if state["round"] != event["round"]:
        _fail("history_event.round", "must match state.round")
    if state["failed_rounds"] != event["failed_rounds"]:
        _fail("history_event.failed_rounds", "must match state.failed_rounds")
    return event


def _validate_log_handle(check: dict, idx: int, task_dir: Path) -> None:
    log = check.get("log")
    if log is None:
        return
    path_value = log["path"]
    if not isinstance(path_value, str) or path_value == "":
        _fail(f"verdict.checks[{idx}].log.path", "must be non-empty")
    if (
        "\x00" in path_value
        or path_value.startswith("/")
        or "\\" in path_value
        or DRIVE_RE.match(path_value)
    ):
        _fail(f"verdict.checks[{idx}].log.path", "must be a relative POSIX path")
    segments = path_value.split("/")
    if any(seg in ("", ".", "..") for seg in segments):
        _fail(
            f"verdict.checks[{idx}].log.path",
            "must not contain empty, '.' or '..' segments",
        )
    task_resolved = Path(task_dir).resolve()
    target = (task_resolved / path_value).resolve()
    if target == task_resolved or not target.is_relative_to(task_resolved):
        _fail(f"verdict.checks[{idx}].log.path", "escapes the task directory")
    if "sha256" in log:
        if not target.is_file():
            _fail(f"verdict.checks[{idx}].log.path", "referenced log file does not exist")
        digest = hashlib.sha256(target.read_bytes()).hexdigest()
        if digest != log["sha256"]:
            _fail(f"verdict.checks[{idx}].log.sha256", "does not match log file bytes")


def validate_verdict_aggregate(spec: dict, verdict: dict, task_dir: str | os.PathLike) -> None:
    """Enforce Gate/Verify verdict aggregate consistency against the Spec."""
    validate_verdict(verdict)
    spec = _require_dict(spec, "spec")
    commands = spec.get("acceptance_commands")
    if not isinstance(commands, list) or not commands:
        _fail("spec.acceptance_commands", "must be a non-empty array")
    spec_ids = [cmd.get("id") for cmd in commands if isinstance(cmd, dict)]
    task_dir_path = Path(task_dir)

    checks = verdict["checks"]
    for idx, check in enumerate(checks):
        _validate_log_handle(check, idx, task_dir_path)

    top_exit = verdict["exit_code"]
    stage = verdict["stage"]
    if stage == "gate":
        ids = [check["id"] for check in checks]
        first_nonzero = next(
            (i for i, check in enumerate(checks) if check["exit_code"] != 0), None
        )
        if ids[0] in RESERVED_CHECK_IDS:
            if len(checks) != 1:
                _fail(
                    "verdict.checks",
                    "synthetic gate checks must be the only check in the verdict",
                )
            if top_exit != checks[0]["exit_code"]:
                _fail("verdict.exit_code", "must equal the synthetic check exit_code")
            if checks[0]["exit_code"] not in (1, 2):
                _fail(
                    "verdict.checks[0].exit_code",
                    "synthetic gate checks must report failure exit_code 1 or 2",
                )
            return
        if any(cid in RESERVED_CHECK_IDS for cid in ids):
            _fail(
                "verdict.checks",
                "reserved synthetic check ids may only appear as the sole first check",
            )
        if len(checks) > len(spec_ids) or ids != spec_ids[: len(checks)]:
            _fail(
                "verdict.checks",
                "gate check ids must be a prefix of the Spec acceptance command ids",
            )
        if len(set(ids)) != len(ids):
            _fail("verdict.checks", "gate check ids must not repeat")
        if first_nonzero is None:
            if top_exit != 0:
                _fail("verdict.exit_code", "must be 0 when all checks passed")
            if len(checks) != len(spec_ids):
                _fail(
                    "verdict.checks",
                    "a passing gate verdict must cover all Spec acceptance commands",
                )
        else:
            if any(check["exit_code"] != 0 for check in checks[:first_nonzero]):
                _fail("verdict.checks", "checks before the first failure must exit 0")
            if top_exit != checks[first_nonzero]["exit_code"]:
                _fail(
                    "verdict.exit_code",
                    "must equal the first non-zero check exit_code",
                )
    elif stage == "verify":
        ids = [check["id"] for check in checks]
        if len(set(ids)) != len(ids):
            _fail("verdict.checks", "verify check ids must be unique")
        first_nonzero = next(
            (i for i, check in enumerate(checks) if check["exit_code"] != 0), None
        )
        if first_nonzero is None:
            if top_exit != 0:
                _fail("verdict.exit_code", "must be 0 when all checks passed")
        else:
            if top_exit != checks[first_nonzero]["exit_code"]:
                _fail(
                    "verdict.exit_code",
                    "must equal the first non-zero check exit_code",
                )
            if top_exit == 0:
                _fail("verdict.exit_code", "PASS must not contain non-zero checks")
    else:  # pragma: no cover - validate_verdict already checks stage
        _fail("verdict.stage", "must be gate or verify")
