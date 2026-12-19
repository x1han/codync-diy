"""Per-task collaboration control: commander handoff, cancellation, processes.

The control document lives beside the board task state under
``tasks/<task_id>/control.json`` with a durable marker at
``tasks/<task_id>/collab/marker.json`` (written before ``control.json``) and a
hash-chained append-only ``control-history.jsonl``. Any task mutation under a
collab control requires the current commander (or terminal commander for the
terminal notification acknowledgement), enforced by ``Board``.
"""

from __future__ import annotations

import copy
import json
import os
import signal
import time
from pathlib import Path
from typing import Any

from .board import atomic_write_bytes
from .errors import (
    AuthorizationError,
    BoardError,
    IntegrityError,
    InvalidTransition,
    ValidationError,
)
from .team_profile import (
    authorize_action,
    default_commander,
    role_of,
    validate_team_profile,
)
from .validation import (
    STATES,
    TERMINAL_STATES,
    canonical_bytes,
    sha256_hex,
    validate_id,
    validate_timestamp,
)

CONTROL_SCHEMA_VERSION = "1.0.0"
CONTROL_STATUSES = ("ACTIVE", "CANCELLED", "DONE", "BLOCKED_FOR_HUMAN")
MARKER_RELPATH = "collab/marker.json"
CONTROL_FILENAME = "control.json"
CONTROL_HISTORY_FILENAME = "control-history.jsonl"
CANCELLED_FILENAME = "cancelled.json"
PROCESS_TOKEN_ENV = "AGENT_BLACKBOARD_PROCESS_TOKEN"
ZERO_HASH = "0" * 64


def marker_path(task_dir: str | os.PathLike) -> Path:
    return Path(task_dir) / MARKER_RELPATH


def control_path(task_dir: str | os.PathLike) -> Path:
    return Path(task_dir) / CONTROL_FILENAME


def control_history_path(task_dir: str | os.PathLike) -> Path:
    return Path(task_dir) / CONTROL_HISTORY_FILENAME


def _is_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _fail(field: str, message: str) -> None:
    raise ValidationError(f"{field}: {message}")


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


def validate_control(control: Any, *, task_id: str | None = None) -> dict:
    if not isinstance(control, dict):
        _fail("control", "must be an object")
    _check_keys(
        control,
        "control",
        required=(
            "schema_version",
            "task_id",
            "commander_id",
            "status",
            "boss_active",
            "superseded_by",
            "supersedes",
            "failed_rounds",
            "max_failed_rounds",
            "active_processes",
            "handoffs",
            "read_only_bots",
            "terminal_commander_id",
            "terminal_event_id",
            "terminal_notified",
            "history_seq",
            "board_state",
            "created_at",
            "updated_at",
        ),
    )
    if control["schema_version"] != CONTROL_SCHEMA_VERSION:
        _fail("control.schema_version", f"must be {CONTROL_SCHEMA_VERSION!r}")
    validate_id(control["task_id"], "control.task_id")
    if task_id is not None and control["task_id"] != task_id:
        _fail("control.task_id", "does not match the task directory")
    _nonempty_str(control["commander_id"], "control.commander_id", 200)
    if control["status"] not in CONTROL_STATUSES:
        _fail("control.status", "unknown control status")
    if not isinstance(control["boss_active"], bool):
        _fail("control.boss_active", "must be a boolean")
    for key in ("superseded_by", "supersedes"):
        value = control[key]
        if value is not None:
            validate_id(value, f"control.{key}")
    if not _is_int(control["failed_rounds"]) or control["failed_rounds"] < 0:
        _fail("control.failed_rounds", "must be an integer >= 0")
    max_rounds = control["max_failed_rounds"]
    if not _is_int(max_rounds) or max_rounds < 1 or max_rounds > 10:
        _fail("control.max_failed_rounds", "must be an integer between 1 and 10")

    processes = control["active_processes"]
    if not isinstance(processes, list):
        _fail("control.active_processes", "must be an array")
    for idx, ref in enumerate(processes):
        field = f"control.active_processes[{idx}]"
        if not isinstance(ref, dict):
            _fail(field, "must be an object")
        _check_keys(
            ref,
            field,
            required=("pid", "pgid", "start_time", "token", "leader_exited"),
        )
        if not _is_int(ref["pid"]) or ref["pid"] < 1:
            _fail(f"{field}.pid", "must be an integer >= 1")
        if ref["pgid"] is not None and (
            not _is_int(ref["pgid"]) or ref["pgid"] < 1
        ):
            _fail(f"{field}.pgid", "must be null or an integer >= 1")
        if ref["start_time"] is not None and not _is_int(ref["start_time"]):
            _fail(f"{field}.start_time", "must be null or an integer")
        if ref["token"] is not None:
            _nonempty_str(ref["token"], f"{field}.token", 256)
        if not isinstance(ref["leader_exited"], bool):
            _fail(f"{field}.leader_exited", "must be a boolean")

    handoffs = control["handoffs"]
    if not isinstance(handoffs, list):
        _fail("control.handoffs", "must be an array")
    for idx, handoff in enumerate(handoffs):
        field = f"control.handoffs[{idx}]"
        if not isinstance(handoff, dict):
            _fail(field, "must be an object")
        _check_keys(handoff, field, required=("from", "to", "reason", "at"))
        _nonempty_str(handoff["from"], f"{field}.from", 200)
        _nonempty_str(handoff["to"], f"{field}.to", 200)
        if handoff["reason"] is not None:
            _nonempty_str(handoff["reason"], f"{field}.reason", 4000)
        validate_timestamp(handoff["at"], f"{field}.at")

    read_only = control["read_only_bots"]
    if not isinstance(read_only, list):
        _fail("control.read_only_bots", "must be an array")
    seen_bots: set[str] = set()
    for idx, bot in enumerate(read_only):
        _nonempty_str(bot, f"control.read_only_bots[{idx}]", 200)
        if bot in seen_bots:
            _fail("control.read_only_bots", "items must be unique")
        seen_bots.add(bot)

    for key in ("terminal_commander_id", "terminal_event_id"):
        value = control[key]
        if value is not None:
            _nonempty_str(value, f"control.{key}", 200)
    if not isinstance(control["terminal_notified"], bool):
        _fail("control.terminal_notified", "must be a boolean")
    if not _is_int(control["history_seq"]) or control["history_seq"] < 0:
        _fail("control.history_seq", "must be an integer >= 0")
    if control["board_state"] is not None and control["board_state"] not in STATES:
        _fail("control.board_state", "must be null or a board state")
    validate_timestamp(control["created_at"], "control.created_at")
    validate_timestamp(control["updated_at"], "control.updated_at")
    return control


def _load_marker_optional(task_dir: Path) -> dict | None:
    path = marker_path(task_dir)
    if not path.is_file():
        return None
    try:
        marker = json.loads(path.read_text(encoding="utf-8"))
    except Exception as exc:
        raise IntegrityError(f"collab marker is not valid JSON: {exc}") from exc
    if not isinstance(marker, dict):
        raise IntegrityError("collab marker is not an object")
    if marker.get("schema_version") != CONTROL_SCHEMA_VERSION:
        raise IntegrityError("collab marker schema_version mismatch")
    try:
        validate_id(marker.get("task_id"), "collab_marker.task_id")
    except ValidationError as exc:
        raise IntegrityError(f"invalid collab marker: {exc}") from exc
    if marker["task_id"] != task_dir.name:
        raise IntegrityError(
            "collab marker task_id does not match the task directory"
        )
    try:
        validate_timestamp(marker.get("created_at"), "collab_marker.created_at")
    except ValidationError as exc:
        raise IntegrityError(f"invalid collab marker: {exc}") from exc
    return marker


def _read_fence_optional(task_dir: Path) -> dict | None:
    path = task_dir / CANCELLED_FILENAME
    if not path.is_file():
        return None
    try:
        info = json.loads(path.read_text(encoding="utf-8"))
    except Exception as exc:
        raise IntegrityError(f"cancellation fence is corrupt: {exc}") from exc
    if not isinstance(info, dict):
        raise IntegrityError("cancellation fence is not an object")
    return info


def _terminate_tracked_processes(control: dict) -> None:
    if not isinstance(control, dict):
        return
    refs = control.get("active_processes")
    if not isinstance(refs, list):
        return
    for ref in refs:
        try:
            terminate_process_tree(ref)
        except Exception:
            pass


def _repair_control_history_gap_locked(
    task_dir: Path, control: dict
) -> tuple[int, str]:
    last_seq, prev_hash, _ = _read_control_history_locked(task_dir)
    if control["history_seq"] == last_seq:
        return last_seq, prev_hash
    if control["history_seq"] == last_seq + 1:
        # A prior control update was durable before the process crashed; the
        # matching history line is missing. Record a recovery entry at the
        # control's sequence number instead of bricking the task.
        at = control["updated_at"]
        if not isinstance(at, str):
            at = validate_timestamp(at, "control.updated_at")
        entry_hash = _append_control_history_locked(
            task_dir,
            control["history_seq"],
            prev_hash,
            "RECOVERED",
            {
                "task_id": control["task_id"],
                "status": control["status"],
                "recovered": True,
            },
            at,
        )
        return control["history_seq"], entry_hash
    if last_seq == control["history_seq"] + 1:
        # Legacy/crash gap: the history line was durable before control.json
        # was updated. Accept the durable history sequence and advance the
        # control document instead of bricking a recoverable task.
        return last_seq, prev_hash
    raise IntegrityError(
        "control history_seq does not match control-history.jsonl"
    )


def _reconcile_control_history_ahead_locked(
    task_dir: Path, control: dict, last_seq: int, last_at: str | None
) -> dict:
    if last_seq != control["history_seq"] + 1:
        return control
    updated = copy.deepcopy(control)
    updated["history_seq"] = last_seq
    if last_at is not None:
        updated["updated_at"] = last_at
    try:
        validate_control(updated)
    except ValidationError as exc:
        raise IntegrityError(f"invalid reconciled control.json: {exc}") from exc
    atomic_write_bytes(control_path(task_dir), canonical_bytes(updated))
    return updated


def load_control_optional(
    task_dir: str | os.PathLike, *, reconcile: bool = False
) -> dict | None:
    """Load control.json if collaboration state exists; fail closed otherwise.

    The default is a pure read: no control/history files are written, no
    processes are terminated, and no repair is attempted. Callers that own a
    control mutation or an explicit control read pass ``reconcile=True`` to
    repair history gaps, apply cancellation fences, and terminate tracked
    process trees.
    """
    tdir = Path(task_dir)
    marker = _load_marker_optional(tdir)
    cpath = control_path(tdir)
    hpath = control_history_path(tdir)
    if marker is None and not cpath.is_file():
        if hpath.is_file():
            raise IntegrityError("control history exists without control.json")
        return None
    if marker is not None and not cpath.is_file():
        raise IntegrityError("collab marker exists without control.json")
    if marker is None and cpath.is_file():
        raise IntegrityError("control.json exists without collab marker")
    try:
        control = json.loads(cpath.read_text(encoding="utf-8"))
    except Exception as exc:
        raise IntegrityError(f"control.json is not valid JSON: {exc}") from exc
    try:
        validate_control(control)
    except ValidationError as exc:
        raise IntegrityError(f"invalid control.json: {exc}") from exc
    assert marker is not None
    if control["task_id"] != tdir.name:
        raise IntegrityError(
            "control.json task_id does not match the task directory"
        )
    last_seq, _, last_at = _read_control_history_locked(tdir)
    if last_seq == control["history_seq"] + 1:
        if reconcile:
            control = _reconcile_control_history_ahead_locked(
                tdir, control, last_seq, last_at
            )
    elif control["history_seq"] not in (last_seq, last_seq + 1):
        raise IntegrityError(
            "control history_seq does not match control-history.jsonl"
        )
    if not reconcile:
        _read_fence_optional(tdir)
        return control
    if control["history_seq"] == last_seq + 1:
        _repair_control_history_gap_locked(tdir, control)
    fence = _read_fence_optional(tdir)
    if fence is not None and control["status"] != "CANCELLED":
        updated = copy.deepcopy(control)
        _terminate_tracked_processes(updated)
        updated["status"] = "CANCELLED"
        if fence.get("superseded_by") is not None:
            updated["superseded_by"] = fence["superseded_by"]
        updated["active_processes"] = []
        fence_at = fence.get("at")
        if not isinstance(fence_at, str):
            fence_at = updated["updated_at"]
        _record_control_event_locked(
            tdir,
            updated,
            "RECONCILED",
            {
                "fence": True,
                "reason": fence.get("reason"),
                "superseded_by": updated["superseded_by"],
            },
            fence_at,
        )
        return updated
    if control["status"] == "CANCELLED" and control.get("active_processes"):
        updated = copy.deepcopy(control)
        _terminate_tracked_processes(updated)
        updated["active_processes"] = []
        _record_control_event_locked(
            tdir,
            updated,
            "RECONCILED",
            {
                "fence": fence is not None,
                "reason": fence.get("reason") if fence else None,
                "superseded_by": updated["superseded_by"],
                "processes_terminated": True,
            },
            updated["updated_at"],
        )
        return updated
    return control


def reconcile_control_optional(task_dir: str | os.PathLike) -> dict | None:
    """Load and reconcile control state (repairs gaps, fences, processes)."""
    return load_control_optional(task_dir, reconcile=True)


def _read_control_history_locked(task_dir: Path) -> tuple[int, str, str | None]:
    path = control_history_path(task_dir)
    if not path.is_file():
        return 0, ZERO_HASH, None
    raw = path.read_bytes()
    if raw == b"":
        return 0, ZERO_HASH, None
    lines = raw.splitlines(keepends=True)
    prev_hash = ZERO_HASH
    last_seq = 0
    last_at: str | None = None
    for idx, line in enumerate(lines):
        if not line.endswith(b"\n"):
            raise IntegrityError(f"control history line {idx + 1} lacks newline")
        try:
            record = json.loads(line[:-1].decode("utf-8"))
        except Exception as exc:
            raise IntegrityError(f"corrupt control history line {idx + 1}") from exc
        if not isinstance(record, dict):
            raise IntegrityError(f"corrupt control history line {idx + 1}")
        try:
            _check_keys(
                record,
                "control_history",
                required=("seq", "event", "at", "payload", "prev_hash", "entry_hash"),
            )
        except ValidationError as exc:
            raise IntegrityError(str(exc)) from exc
        entry_hash = record.get("entry_hash")
        if not isinstance(entry_hash, str):
            raise IntegrityError("control history missing entry_hash")
        body = {key: value for key, value in record.items() if key != "entry_hash"}
        if sha256_hex(canonical_bytes(body)) != entry_hash:
            raise IntegrityError("control history entry_hash mismatch")
        if not _is_int(record["seq"]) or record["seq"] != last_seq + 1:
            raise IntegrityError("control history seq is not contiguous")
        if record["prev_hash"] != prev_hash:
            raise IntegrityError("control history prev_hash chain mismatch")
        if not isinstance(record["event"], str) or record["event"] == "":
            raise IntegrityError("control history event must be a non-empty string")
        if not isinstance(record["payload"], dict):
            raise IntegrityError("control history payload must be an object")
        try:
            validate_timestamp(record["at"], "control_history.at")
        except ValidationError as exc:
            raise IntegrityError(str(exc)) from exc
        last_seq = record["seq"]
        last_at = record["at"]
        prev_hash = entry_hash
    return last_seq, prev_hash, last_at


def _append_control_history_locked(
    task_dir: Path, seq: int, prev_hash: str, event: str, payload: dict, at: str
) -> str:
    body = {
        "seq": seq,
        "event": event,
        "at": at,
        "payload": payload,
        "prev_hash": prev_hash,
    }
    entry_hash = sha256_hex(canonical_bytes(body))
    record = dict(body)
    record["entry_hash"] = entry_hash
    data = canonical_bytes(record)
    path = control_history_path(task_dir)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(str(path), os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o666)
    try:
        view = memoryview(data)
        while view:
            written = os.write(fd, view)
            view = view[written:]
        os.fsync(fd)
    finally:
        os.close(fd)
    return entry_hash


def _restore_raw_file(path: Path, data: bytes | None) -> None:
    if data is None:
        try:
            path.unlink()
        except FileNotFoundError:
            pass
        return
    atomic_write_bytes(path, data)


def _record_control_event_locked(
    task_dir: Path,
    control: dict,
    event: str,
    payload: dict,
    now_str: str,
    *,
    control_first: bool = True,
) -> dict:
    # control.json is the durable primary document; history is appended after
    # it. If the process crashes between the two writes, load/reconcile heals
    # the sequence gap with a RECOVERED entry. Retain the keyword for callers.
    del control_first
    cpath = control_path(task_dir)
    hpath = control_history_path(task_dir)
    old_control_bytes = cpath.read_bytes() if cpath.is_file() else None
    old_history_bytes = hpath.read_bytes() if hpath.is_file() else None
    orig_seq = control["history_seq"]
    orig_updated = control["updated_at"]
    try:
        last_seq, prev_hash = _repair_control_history_gap_locked(
            task_dir, control
        )
        seq = last_seq + 1
        control["history_seq"] = seq
        control["updated_at"] = now_str
        validate_control(control)
        atomic_write_bytes(cpath, canonical_bytes(control))
        _append_control_history_locked(
            task_dir, seq, prev_hash, event, payload, now_str
        )
    except Exception:
        control["history_seq"] = orig_seq
        control["updated_at"] = orig_updated
        try:
            _restore_raw_file(cpath, old_control_bytes)
            _restore_raw_file(hpath, old_history_bytes)
        except Exception:
            pass
        raise
    return control


def mirror_board_state_locked(
    task_dir: str | os.PathLike, state: dict, event: str, now_str: str
) -> bool:
    """Mirror board state into an existing collab control.json (under task lock)."""
    tdir = Path(task_dir)
    control = load_control_optional(tdir, reconcile=True)
    if control is None:
        return False
    if control["status"] == "CANCELLED":
        return False
    updated = copy.deepcopy(control)
    changed = False
    board_name = state["state"]
    if updated["failed_rounds"] != state["failed_rounds"]:
        updated["failed_rounds"] = state["failed_rounds"]
        changed = True
    if updated["max_failed_rounds"] != state["max_failed_rounds"]:
        updated["max_failed_rounds"] = state["max_failed_rounds"]
        changed = True
    if updated["board_state"] != board_name:
        updated["board_state"] = board_name
        changed = True
    mirror_event: str | None = None
    notification = state.get("notification") or {}
    if board_name in TERMINAL_STATES and updated["status"] == "ACTIVE":
        updated["status"] = board_name
        updated["terminal_commander_id"] = updated["commander_id"]
        updated["terminal_event_id"] = notification.get("event_id")
        updated["terminal_notified"] = False
        changed = True
        mirror_event = "BOARD_TERMINAL"
    elif updated["status"] in TERMINAL_STATES:
        if board_name in TERMINAL_STATES and updated["status"] != board_name:
            raise IntegrityError(
                "control terminal status does not match board terminal state"
            )
        if updated["terminal_commander_id"] is None:
            updated["terminal_commander_id"] = updated["commander_id"]
            changed = True
            mirror_event = "BOARD_TERMINAL"
        if updated["terminal_event_id"] is None and notification.get("event_id"):
            updated["terminal_event_id"] = notification.get("event_id")
            changed = True
            mirror_event = "BOARD_TERMINAL"
        if (
            notification.get("pending") is False
            and notification.get("event_id") == updated.get("terminal_event_id")
            and not updated["terminal_notified"]
        ):
            updated["terminal_notified"] = True
            changed = True
            mirror_event = "BOARD_NOTIFIED"
    if not changed:
        return False
    if mirror_event is None:
        mirror_event = "BOARD_SYNC"
    payload = {
        "board_event": event,
        "board_state": board_name,
        "failed_rounds": updated["failed_rounds"],
        "max_failed_rounds": updated["max_failed_rounds"],
        "status": updated["status"],
        "terminal_event_id": updated["terminal_event_id"],
        "terminal_notified": updated["terminal_notified"],
    }
    _record_control_event_locked(tdir, updated, mirror_event, payload, now_str)
    return True


def _fence_message(task_dir: Path) -> str | None:
    fence = task_dir / CANCELLED_FILENAME
    if not fence.is_file():
        return None
    try:
        info = json.loads(fence.read_text(encoding="utf-8"))
    except Exception:
        return "task is cancelled: corrupt cancellation fence"
    if not isinstance(info, dict):
        return "task is cancelled: corrupt cancellation fence"
    reason = info.get("reason") or "cancelled"
    superseded_by = info.get("superseded_by")
    if superseded_by:
        return f"task is cancelled: {reason} (superseded by {superseded_by})"
    return f"task is cancelled: {reason}"


def _raise_if_cancelled(task_dir: Path, control: dict | None = None) -> None:
    message = _fence_message(task_dir)
    if message is not None:
        raise InvalidTransition(message)
    if control is not None and control.get("status") == "CANCELLED":
        raise InvalidTransition("task is cancelled: control status is CANCELLED")


def terminal_commander(control: dict) -> str:
    return control.get("terminal_commander_id") or control["commander_id"]


class TaskControlStore:
    """Board-coupled collaboration control persistence."""

    def __init__(self, board: Any, clock: Any = None) -> None:
        self.board = board
        self.clock = clock

    def _now(self, now: str | None = None) -> str:
        if now is not None:
            validate_timestamp(now, "now")
            return now
        if self.clock is not None:
            value = self.clock() if callable(self.clock) else self.clock
            return validate_timestamp(value, "clock")
        return self.board._now(None)

    def _load_existing_locked(self, task_id: str) -> tuple[Path, dict]:
        task_dir = self.board.task_dir(task_id)
        if not task_dir.is_dir():
            raise BoardError(f"task not found: {task_id}")
        control = load_control_optional(task_dir, reconcile=True)
        if control is None:
            raise IntegrityError(f"task control is not initialized: {task_id}")
        if control["task_id"] != task_id:
            raise IntegrityError("control task_id mismatch")
        return task_dir, control

    # ------------------------------------------------------------------ lifecycle

    def initialize(
        self,
        task_id: str,
        *,
        commander_id: str | None = None,
        profile: dict | None = None,
        boss_active: bool = True,
        now: str | None = None,
    ) -> dict:
        validate_id(task_id, "task_id")
        if not isinstance(boss_active, bool):
            raise ValidationError("boss_active must be a boolean")
        runtime = validate_team_profile(profile) if profile is not None else None
        now_str = self._now(now)
        with self.board._acquire_task_locks(task_id):
            task_dir = self.board.task_dir(task_id)
            if not task_dir.is_dir():
                raise BoardError(f"task not found: {task_id}")
            existing = load_control_optional(task_dir, reconcile=True)
            _raise_if_cancelled(task_dir, existing)
            if existing is not None:
                if existing["task_id"] != task_id:
                    raise IntegrityError("control task_id mismatch")
                if commander_id is not None and commander_id != existing["commander_id"]:
                    raise AuthorizationError(
                        f"task control already initialized for {existing['commander_id']}"
                    )
                return copy.deepcopy(existing)
            if control_history_path(task_dir).is_file():
                raise IntegrityError("control history exists without control.json")
            loaded = self.board._load_locked(task_id)
            board_state = loaded["state"]
            if profile is not None:
                commander = (
                    commander_id
                    if commander_id is not None
                    else default_commander(profile)
                )
                role = role_of(profile, commander)
                if role not in ("admin", "lead"):
                    raise AuthorizationError(
                        f"commander {commander!r} is not profile admin or lead"
                    )
                if role == "admin" and runtime["governance"].get("lead") is not None:
                    raise AuthorizationError(
                        "admin cannot be commander while an active lead exists "
                        "without an atomic handoff"
                    )
            else:
                if not isinstance(commander_id, str) or commander_id.strip() == "":
                    raise ValidationError(
                        "commander_id is required when profile is not provided"
                    )
                commander = commander_id
            control = {
                "schema_version": CONTROL_SCHEMA_VERSION,
                "task_id": task_id,
                "commander_id": commander,
                "status": "ACTIVE",
                "boss_active": boss_active,
                "superseded_by": None,
                "supersedes": None,
                "failed_rounds": board_state["failed_rounds"],
                "max_failed_rounds": board_state["max_failed_rounds"],
                "active_processes": [],
                "handoffs": [],
                "read_only_bots": [],
                "terminal_commander_id": None,
                "terminal_event_id": None,
                "terminal_notified": False,
                "history_seq": 0,
                "board_state": board_state["state"],
                "created_at": now_str,
                "updated_at": now_str,
            }
            validate_control(control)
            marker = {
                "schema_version": CONTROL_SCHEMA_VERSION,
                "task_id": task_id,
                "created_at": now_str,
            }
            atomic_write_bytes(marker_path(task_dir), canonical_bytes(marker))
            _record_control_event_locked(
                task_dir,
                control,
                "INITIALIZED",
                {
                    "commander_id": commander,
                    "boss_active": boss_active,
                    "board_state": board_state["state"],
                },
                now_str,
            )
            return copy.deepcopy(control)

    def exists(self, task_id: str) -> bool:
        validate_id(task_id, "task_id")
        task_dir = self.board.task_dir(task_id)
        return marker_path(task_dir).is_file() or control_path(task_dir).is_file()

    def get(self, task_id: str) -> dict:
        validate_id(task_id, "task_id")
        with self.board._acquire_task_locks(task_id):
            task_dir, control = self._load_existing_locked(task_id)
            now_str = self._now(None)
            board_state = self.board._load_locked(task_id)["state"]
            control = self._reconcile_locked(
                task_dir, control, board_state, now_str
            )
            return copy.deepcopy(control)

    def reconcile(self, task_id: str) -> dict:
        return self.get(task_id)

    def _reconcile_locked(
        self, task_dir: Path, control: dict, board_state: dict, now_str: str
    ) -> dict:
        fence = _read_fence_optional(task_dir)
        if fence is not None and control["status"] != "CANCELLED":
            updated = copy.deepcopy(control)
            _terminate_tracked_processes(updated)
            updated["status"] = "CANCELLED"
            if fence.get("superseded_by") is not None:
                updated["superseded_by"] = fence["superseded_by"]
            updated["active_processes"] = []
            _record_control_event_locked(
                task_dir,
                updated,
                "RECONCILED",
                {
                    "fence": True,
                    "reason": fence.get("reason"),
                    "superseded_by": updated["superseded_by"],
                },
                now_str,
            )
            return updated
        if control["status"] == "CANCELLED":
            if control.get("active_processes"):
                updated = copy.deepcopy(control)
                _terminate_tracked_processes(updated)
                updated["active_processes"] = []
                _record_control_event_locked(
                    task_dir,
                    updated,
                    "RECONCILED",
                    {
                        "fence": fence is not None,
                        "reason": fence.get("reason") if fence else None,
                        "superseded_by": updated["superseded_by"],
                        "processes_terminated": True,
                    },
                    now_str,
                )
                return updated
            return control
        updated = copy.deepcopy(control)
        changed = False
        board_name = board_state["state"]
        if updated["failed_rounds"] != board_state["failed_rounds"]:
            updated["failed_rounds"] = board_state["failed_rounds"]
            changed = True
        if updated["max_failed_rounds"] != board_state["max_failed_rounds"]:
            updated["max_failed_rounds"] = board_state["max_failed_rounds"]
            changed = True
        if updated["board_state"] != board_name:
            updated["board_state"] = board_name
            changed = True
        event: str | None = None
        notification = board_state.get("notification") or {}
        if board_name in TERMINAL_STATES:
            if updated["status"] == "ACTIVE":
                updated["status"] = board_name
                updated["terminal_commander_id"] = updated["commander_id"]
                updated["terminal_event_id"] = notification.get("event_id")
                updated["terminal_notified"] = False
                changed = True
                event = "RECONCILED"
            elif updated["status"] != board_name:
                raise IntegrityError(
                    "control terminal status does not match board terminal state"
                )
            else:
                if updated["terminal_commander_id"] is None:
                    updated["terminal_commander_id"] = updated["commander_id"]
                    changed = True
                    event = "RECONCILED"
                if updated["terminal_event_id"] is None and notification.get("event_id"):
                    updated["terminal_event_id"] = notification.get("event_id")
                    changed = True
                    event = "RECONCILED"
                elif (
                    notification.get("event_id")
                    and updated["terminal_event_id"]
                    != notification.get("event_id")
                ):
                    raise IntegrityError(
                        "control terminal_event_id does not match board notification"
                    )
                if notification.get("pending") is False and not updated["terminal_notified"]:
                    updated["terminal_notified"] = True
                    changed = True
                    event = "RECONCILED"
        else:
            if updated["status"] in TERMINAL_STATES:
                raise IntegrityError(
                    "control is terminal but board state is not terminal"
                )
        if changed:
            if event is None:
                event = "SYNCED"
            self._append_event_validated(
                task_dir,
                updated,
                event,
                {
                    "board_state": board_name,
                    "failed_rounds": updated["failed_rounds"],
                    "max_failed_rounds": updated["max_failed_rounds"],
                    "status": updated["status"],
                    "terminal_event_id": updated["terminal_event_id"],
                    "terminal_notified": updated["terminal_notified"],
                },
                now_str,
            )
        return updated

    def _append_event_validated(
        self,
        task_dir: Path,
        control: dict,
        event: str,
        payload: dict,
        now_str: str,
    ) -> dict:
        return _record_control_event_locked(task_dir, control, event, payload, now_str)

    def sync_from_board(self, task_id: str, board_state: dict) -> dict | None:
        validate_id(task_id, "task_id")
        if not isinstance(board_state, dict):
            raise ValidationError("board_state must be an object")
        if board_state.get("state") not in STATES:
            raise ValidationError("board_state.state must be a known board state")
        now_str = self._now(None)
        with self.board._acquire_task_locks(task_id):
            task_dir = self.board.task_dir(task_id)
            if not task_dir.is_dir():
                raise BoardError(f"task not found: {task_id}")
            control = load_control_optional(task_dir, reconcile=True)
            if control is None:
                return None
            updated = self._reconcile_locked(
                task_dir, control, board_state, now_str
            )
            return copy.deepcopy(updated)

    # ------------------------------------------------------------------ governance

    def set_boss_active(
        self,
        task_id: str,
        active: bool,
        actor_id: str,
        profile: dict | None = None,
        now: str | None = None,
    ) -> dict:
        validate_id(task_id, "task_id")
        if not isinstance(active, bool):
            raise ValidationError("active must be a boolean")
        if profile is not None:
            validate_team_profile(profile)
        now_str = self._now(now)
        with self.board._acquire_task_locks(task_id):
            task_dir, control = self._load_existing_locked(task_id)
            _raise_if_cancelled(task_dir, control)
            if not isinstance(actor_id, str) or actor_id == "":
                raise AuthorizationError("actor_id must be a non-empty string")
            role = role_of(profile, actor_id) if profile is not None else None
            allowed = actor_id == control["commander_id"] or (
                profile is not None and role == "admin"
            )
            if not allowed:
                raise AuthorizationError(
                    f"actor {actor_id} may not change boss_active; "
                    "requires admin or current commander"
                )
            if control["boss_active"] == active:
                return copy.deepcopy(control)
            updated = copy.deepcopy(control)
            updated["boss_active"] = active
            _record_control_event_locked(
                task_dir,
                updated,
                "BOSS_ACTIVE",
                {"active": active, "actor_id": actor_id},
                now_str,
            )
            return copy.deepcopy(updated)

    def handoff_commander(
        self,
        task_id: str,
        from_id: str,
        to_id: str,
        *,
        profile: dict,
        reason: str | None = None,
        now: str | None = None,
    ) -> dict:
        validate_id(task_id, "task_id")
        validate_team_profile(profile)
        if not isinstance(from_id, str) or from_id == "":
            raise ValidationError("from_id must be a non-empty string")
        if not isinstance(to_id, str) or to_id == "":
            raise ValidationError("to_id must be a non-empty string")
        if from_id == to_id:
            raise ValidationError("to_id must differ from from_id")
        if reason is not None:
            if not isinstance(reason, str) or reason.strip() == "":
                raise ValidationError("reason must be a non-empty string or null")
            if len(reason) > 4000:
                raise ValidationError("reason must be at most 4000 characters")
        now_str = self._now(now)
        with self.board._acquire_task_locks(task_id):
            task_dir, control = self._load_existing_locked(task_id)
            _raise_if_cancelled(task_dir, control)
            if control["status"] != "ACTIVE":
                raise InvalidTransition(
                    f"handoff requires ACTIVE control, not {control['status']}"
                )
            if control["commander_id"] == to_id:
                last = control["handoffs"][-1] if control["handoffs"] else None
                if (
                    isinstance(last, dict)
                    and last.get("from") == from_id
                    and last.get("to") == to_id
                    and last.get("reason") == reason
                ):
                    return copy.deepcopy(control)
                raise InvalidTransition(
                    "task commander already changed; handoff is not idempotent"
                )
            if control["commander_id"] != from_id:
                raise AuthorizationError(
                    f"from_id {from_id!r} is not the current commander "
                    f"{control['commander_id']!r}"
                )
            if to_id in control["read_only_bots"]:
                raise InvalidTransition(
                    f"{to_id!r} handed off command and is read-only for this task"
                )
            if role_of(profile, to_id) not in ("admin", "lead"):
                raise AuthorizationError("target commander must be profile admin or lead")
            if role_of(profile, from_id) not in ("admin", "lead"):
                raise AuthorizationError(
                    "current commander must be profile admin or lead"
                )
            updated = copy.deepcopy(control)
            updated["commander_id"] = to_id
            if from_id not in updated["read_only_bots"]:
                updated["read_only_bots"].append(from_id)
            updated["handoffs"].append(
                {"from": from_id, "to": to_id, "reason": reason, "at": now_str}
            )
            _record_control_event_locked(
                task_dir,
                updated,
                "HANDOFF",
                {"from": from_id, "to": to_id, "reason": reason},
                now_str,
            )
            return copy.deepcopy(updated)

    def supersede_task(
        self,
        old_id: str,
        new_id: str,
        *,
        profile: dict | None = None,
        commander_id: str | None = None,
        now: str | None = None,
    ) -> dict:
        validate_id(old_id, "old_id")
        validate_id(new_id, "new_id")
        if old_id == new_id:
            raise ValidationError("old_id and new_id must differ")
        runtime = validate_team_profile(profile) if profile is not None else None
        now_str = self._now(now)
        with self.board._acquire_tasks_locks([old_id, new_id]):
            old_dir = self.board.task_dir(old_id)
            if not old_dir.is_dir():
                raise BoardError(f"task not found: {old_id}")
            old_control = load_control_optional(old_dir, reconcile=True)
            if old_control is None:
                raise IntegrityError(f"task control is not initialized: {old_id}")
            if old_control["task_id"] != old_id:
                raise IntegrityError("old task control task_id mismatch")
            if profile is not None:
                actor = (
                    commander_id
                    if commander_id is not None
                    else runtime["governance"]["admin"]
                )
                authorize_action(profile, actor, "supersede", old_control)
            if old_control["status"] not in ("ACTIVE", "CANCELLED"):
                raise InvalidTransition(
                    f"cannot supersede task in status {old_control['status']}"
                )
            if (
                old_control["status"] == "CANCELLED"
                and old_control["superseded_by"] != new_id
            ):
                raise InvalidTransition(
                    f"task {old_id} was already superseded by "
                    f"{old_control['superseded_by']}"
                )
            new_dir = self.board.task_dir(new_id)
            existing_new: dict | None = None
            if new_dir.is_dir():
                marker_exists = marker_path(new_dir).is_file()
                control_exists = control_path(new_dir).is_file()
                if marker_exists and not control_exists:
                    _load_marker_optional(new_dir)
                    if (
                        old_control["status"] == "CANCELLED"
                        and old_control["superseded_by"] == new_id
                        and not control_history_path(new_dir).is_file()
                    ):
                        # Crash after writing the new task's marker but before
                        # its control.json was initialized. The old task is
                        # already committed to this successor, so retry may
                        # rewrite the marker and initialize idempotently.
                        existing_new = None
                    else:
                        raise IntegrityError(
                            "collab marker exists without control.json"
                        )
                else:
                    existing_new = load_control_optional(new_dir, reconcile=True)
                if existing_new is not None:
                    if existing_new["task_id"] != new_id:
                        raise IntegrityError("new task control task_id mismatch")
                    if existing_new["status"] != "ACTIVE":
                        raise InvalidTransition(
                            f"cannot supersede into task in status {existing_new['status']}"
                        )
                    if existing_new["supersedes"] not in (None, old_id):
                        raise InvalidTransition(
                            "new task already supersedes a different task"
                        )

            if old_control["status"] == "CANCELLED":
                updated_old = copy.deepcopy(old_control)
                fence = _read_fence_optional(old_dir)
                if fence is None:
                    self.board._write_cancel_fence_locked(
                        old_dir, "superseded", new_id, now_str
                    )
                else:
                    if fence.get("reason") not in (None, "superseded"):
                        raise InvalidTransition(
                            "task has a different cancellation fence"
                        )
                    if fence.get("superseded_by") not in (None, new_id):
                        raise InvalidTransition(
                            "task cancellation fence names a different successor"
                        )
                    if (
                        fence.get("reason") is None
                        or fence.get("superseded_by") is None
                    ):
                        self.board._write_cancel_fence_locked(
                            old_dir, "superseded", new_id, now_str
                        )
                if updated_old.get("active_processes"):
                    _terminate_tracked_processes(updated_old)
                    updated_old["active_processes"] = []
                    _record_control_event_locked(
                        old_dir,
                        updated_old,
                        "RECONCILED",
                        {
                            "fence": True,
                            "reason": "superseded",
                            "superseded_by": new_id,
                            "processes_terminated": True,
                        },
                        now_str,
                    )
            else:
                fence = _read_fence_optional(old_dir)
                if fence is not None:
                    if fence.get("reason") not in (None, "superseded"):
                        raise InvalidTransition(
                            "task has a different cancellation fence"
                        )
                    if fence.get("superseded_by") not in (None, new_id):
                        raise InvalidTransition(
                            "task cancellation fence names a different successor"
                        )
                # Required supersede order: fence -> terminate -> control -> history.
                self.board._write_cancel_fence_locked(
                    old_dir, "superseded", new_id, now_str
                )
                _terminate_tracked_processes(old_control)
                updated_old = copy.deepcopy(old_control)
                updated_old["status"] = "CANCELLED"
                updated_old["superseded_by"] = new_id
                updated_old["active_processes"] = []
                _record_control_event_locked(
                    old_dir,
                    updated_old,
                    "SUPERSEDED",
                    {
                        "superseded_by": new_id,
                        "previous_status": old_control["status"],
                    },
                    now_str,
                )

            if new_dir.is_dir():
                new_control = existing_new
                if new_control is None:
                    _raise_if_cancelled(new_dir)
                    if marker_path(new_dir).is_file() and not control_path(new_dir).is_file():
                        # Validated orphan marker from an interrupted init.
                        marker_path(new_dir).unlink()
                    loaded = self.board._load_locked(new_id)
                    board_state = loaded["state"]
                    if profile is not None:
                        commander = default_commander(profile)
                    else:
                        commander = updated_old["commander_id"]
                    new_control = {
                        "schema_version": CONTROL_SCHEMA_VERSION,
                        "task_id": new_id,
                        "commander_id": commander,
                        "status": "ACTIVE",
                        "boss_active": old_control["boss_active"],
                        "superseded_by": None,
                        "supersedes": old_id,
                        "failed_rounds": board_state["failed_rounds"],
                        "max_failed_rounds": board_state["max_failed_rounds"],
                        "active_processes": [],
                        "handoffs": [],
                        "read_only_bots": [],
                        "terminal_commander_id": None,
                        "terminal_event_id": None,
                        "terminal_notified": False,
                        "history_seq": 0,
                        "board_state": board_state["state"],
                        "created_at": now_str,
                        "updated_at": now_str,
                    }
                    validate_control(new_control)
                    marker = {
                        "schema_version": CONTROL_SCHEMA_VERSION,
                        "task_id": new_id,
                        "created_at": now_str,
                    }
                    atomic_write_bytes(
                        marker_path(new_dir), canonical_bytes(marker)
                    )
                    _record_control_event_locked(
                        new_dir,
                        new_control,
                        "INITIALIZED",
                        {
                            "commander_id": commander,
                            "boss_active": new_control["boss_active"],
                            "supersedes": old_id,
                            "board_state": board_state["state"],
                        },
                        now_str,
                    )
                elif new_control["supersedes"] != old_id:
                    updated_new = copy.deepcopy(new_control)
                    updated_new["supersedes"] = old_id
                    _record_control_event_locked(
                        new_dir,
                        updated_new,
                        "SUPERSEDE_LINK",
                        {"supersedes": old_id},
                        now_str,
                    )
            return copy.deepcopy(updated_old)

    def authorize_dispatch(
        self, task_id: str, actor_id: str, profile: dict
    ) -> dict:
        validate_id(task_id, "task_id")
        validate_team_profile(profile)
        if not isinstance(actor_id, str) or actor_id == "":
            raise AuthorizationError("actor_id must be a non-empty string")
        with self.board._acquire_task_locks(task_id):
            task_dir, control = self._load_existing_locked(task_id)
            _raise_if_cancelled(task_dir, control)
            if control["status"] != "ACTIVE":
                raise InvalidTransition(
                    f"dispatch requires ACTIVE control, not {control['status']}"
                )
            if actor_id != control["commander_id"]:
                raise AuthorizationError(
                    f"actor {actor_id!r} is not the current commander "
                    f"{control['commander_id']!r}"
                )
            if role_of(profile, actor_id) not in ("admin", "lead"):
                raise AuthorizationError("commander role is not admin or lead")
            authorize_action(profile, actor_id, "dispatch_workers", control)
            return copy.deepcopy(control)

    def terminal_commander(self, task_id: str) -> str:
        validate_id(task_id, "task_id")
        with self.board._acquire_task_locks(task_id):
            _, control = self._load_existing_locked(task_id)
            if control.get("terminal_commander_id"):
                return control["terminal_commander_id"]
            return control["commander_id"]

    # ------------------------------------------------------------------ processes

    def register_process(
        self,
        task_id: str,
        pid: int,
        *,
        pgid: int | None = None,
        start_time: int | None = None,
        token: str | None = None,
    ) -> dict:
        validate_id(task_id, "task_id")
        if not _is_int(pid) or pid < 1:
            raise ValidationError("pid must be an integer >= 1")
        if pgid is not None and (not _is_int(pgid) or pgid < 1):
            raise ValidationError("pgid must be null or an integer >= 1")
        if start_time is not None and not _is_int(start_time):
            raise ValidationError("start_time must be null or an integer")
        if token is not None and (not isinstance(token, str) or token == ""):
            raise ValidationError("token must be null or a non-empty string")
        now_str = self._now(None)
        with self.board._acquire_task_locks(task_id):
            task_dir, control = self._load_existing_locked(task_id)
            _raise_if_cancelled(task_dir, control)
            if control["status"] not in ("ACTIVE", "DONE", "BLOCKED_FOR_HUMAN"):
                raise InvalidTransition(
                    f"cannot register process for control status {control['status']}"
                )
            for ref in control["active_processes"]:
                if ref["pid"] == pid:
                    if (
                        ref["pgid"] == pgid
                        and ref["start_time"] == start_time
                        and ref["token"] == token
                    ):
                        return copy.deepcopy(control)
                    raise IntegrityError(f"pid {pid} is already registered")
            updated = copy.deepcopy(control)
            updated["active_processes"].append(
                {
                    "pid": pid,
                    "pgid": pgid,
                    "start_time": start_time,
                    "token": token,
                    "leader_exited": False,
                }
            )
            _record_control_event_locked(
                task_dir,
                updated,
                "PROCESS_REGISTERED",
                {
                    "pid": pid,
                    "pgid": pgid,
                    "start_time": start_time,
                    "has_token": token is not None,
                },
                now_str,
            )
            return copy.deepcopy(updated)

    def unregister_process(
        self, task_id: str, pid: int, *, now: str | None = None
    ) -> dict:
        validate_id(task_id, "task_id")
        if not _is_int(pid) or pid < 1:
            raise ValidationError("pid must be an integer >= 1")
        now_str = self._now(now)
        with self.board._acquire_task_locks(task_id):
            task_dir, control = self._load_existing_locked(task_id)
            matching = [
                ref for ref in control["active_processes"] if ref["pid"] == pid
            ]
            if not matching:
                return copy.deepcopy(control)
            ref = matching[0]
            updated = copy.deepcopy(control)
            updated["active_processes"] = [
                item for item in updated["active_processes"] if item["pid"] != pid
            ]
            pgid = ref.get("pgid")
            members = process_group_members(pgid) if pgid is not None else []
            if members:
                kept = copy.deepcopy(ref)
                kept["leader_exited"] = True
                updated["active_processes"].append(kept)
                _record_control_event_locked(
                    task_dir,
                    updated,
                    "PROCESS_LEADER_EXITED",
                    {"pid": pid, "pgid": pgid, "live_members": len(members)},
                    now_str,
                )
            else:
                _record_control_event_locked(
                    task_dir,
                    updated,
                    "PROCESS_UNREGISTERED",
                    {"pid": pid, "pgid": pgid},
                    now_str,
                )
            return copy.deepcopy(updated)

    # ------------------------------------------------------------------ notification

    def mark_terminal_notified(
        self,
        task_id: str,
        event_id: str,
        actor_id: str,
        now: str | None = None,
    ) -> dict:
        validate_id(task_id, "task_id")
        if not isinstance(event_id, str) or event_id == "":
            raise ValidationError("event_id must be a non-empty string")
        if not isinstance(actor_id, str) or actor_id == "":
            raise AuthorizationError("actor_id must be a non-empty string")
        now_str = self._now(now)
        with self.board._acquire_task_locks(task_id):
            task_dir, control = self._load_existing_locked(task_id)
            _raise_if_cancelled(task_dir, control)
            if control["status"] not in ("DONE", "BLOCKED_FOR_HUMAN"):
                raise InvalidTransition(
                    "mark_terminal_notified requires terminal control status"
                )
            if control.get("terminal_event_id") != event_id:
                raise ValidationError("event_id does not match the terminal event")
            terminal_actor = (
                control.get("terminal_commander_id") or control["commander_id"]
            )
            if actor_id != terminal_actor:
                raise AuthorizationError(
                    f"actor {actor_id!r} is not the terminal commander "
                    f"{terminal_actor!r}"
                )
            if control["terminal_notified"]:
                return copy.deepcopy(control)
            updated = copy.deepcopy(control)
            updated["terminal_notified"] = True
            _record_control_event_locked(
                task_dir,
                updated,
                "TERMINAL_NOTIFIED",
                {"event_id": event_id, "actor_id": actor_id},
                now_str,
            )
            return copy.deepcopy(updated)

    # ------------------------------------------------------------------ cancellation

    def cancel_task(
        self,
        task_id: str,
        *,
        profile: dict | None = None,
        commander_id: str | None = None,
        reason: str = "cancelled",
        now: str | None = None,
    ) -> dict:
        """Cancel a controlled task: fence -> terminate -> control -> history."""
        validate_id(task_id, "task_id")
        if not isinstance(reason, str) or reason.strip() == "":
            raise ValidationError("cancellation reason must be a non-empty string")
        runtime = validate_team_profile(profile) if profile is not None else None
        now_str = self._now(now)
        with self.board._acquire_task_locks(task_id):
            task_dir = self.board.task_dir(task_id)
            if not task_dir.is_dir():
                raise BoardError(f"task not found: {task_id}")
            preview = load_control_optional(task_dir, reconcile=False)
            if preview is None:
                raise IntegrityError(
                    f"task control is not initialized: {task_id}"
                )
            if profile is not None:
                actor = (
                    commander_id
                    if commander_id is not None
                    else runtime["governance"]["admin"]
                )
                authorize_action(profile, actor, "cancel", preview)
            fence = _read_fence_optional(task_dir)
            if fence is not None:
                if fence.get("superseded_by") is not None:
                    raise InvalidTransition("task is already superseded")
                if fence.get("reason") not in (None, reason):
                    raise InvalidTransition(
                        "task has a different cancellation fence"
                    )
            control = load_control_optional(task_dir, reconcile=True)
            assert control is not None
            if control["status"] not in ("ACTIVE", "CANCELLED"):
                raise InvalidTransition(
                    f"cannot cancel task in status {control['status']}"
                )
            if control["status"] == "CANCELLED":
                if control.get("superseded_by") is not None:
                    raise InvalidTransition("task is already superseded")
                if _read_fence_optional(task_dir) is None:
                    self.board._write_cancel_fence_locked(
                        task_dir, reason, None, now_str
                    )
                return copy.deepcopy(control)
            self.board._write_cancel_fence_locked(
                task_dir, reason, None, now_str
            )
            _terminate_tracked_processes(control)
            updated = copy.deepcopy(control)
            updated["status"] = "CANCELLED"
            updated["active_processes"] = []
            _record_control_event_locked(
                task_dir,
                updated,
                "CANCELLED",
                {"reason": reason},
                now_str,
            )
            return copy.deepcopy(updated)

    def cancel(self, task_id: str, **kwargs: Any) -> dict:
        return self.cancel_task(task_id, **kwargs)


# ---------------------------------------------------------------------- process tree (POSIX)


def _all_pids() -> list[int]:
    proc = Path("/proc")
    if not proc.is_dir():
        return []
    pids: list[int] = []
    try:
        for entry in proc.iterdir():
            if entry.name.isdigit():
                pids.append(int(entry.name))
    except OSError:
        return []
    return sorted(pids)


def _read_proc_stat(pid: int) -> dict | None:
    if not isinstance(pid, int) or isinstance(pid, bool) or pid <= 0:
        return None
    try:
        raw = Path(f"/proc/{pid}/stat").read_bytes()
    except OSError:
        return None
    try:
        text = raw.decode("utf-8", errors="replace")
    except Exception:
        return None
    idx = text.rfind(")")
    if idx == -1:
        return None
    rest = text[idx + 2 :].split()
    if len(rest) < 20:
        return None
    try:
        return {
            "state": rest[0],
            "ppid": int(rest[1]),
            "pgrp": int(rest[2]),
            "start_time": int(rest[19]),
        }
    except (ValueError, IndexError):
        return None


def process_start_time(pid: int) -> int | None:
    """Read field 22 (starttime) from /proc/<pid>/stat, tolerating odd comm names."""
    info = _read_proc_stat(pid)
    return None if info is None else info["start_time"]


def process_group_members(pgid: int) -> list[int]:
    """Return live (non-zombie) PIDs whose process group equals pgid."""
    if not isinstance(pgid, int) or isinstance(pgid, bool) or pgid <= 1:
        return []
    members: list[int] = []
    for pid in _all_pids():
        info = _read_proc_stat(pid)
        if (
            info is not None
            and info["pgrp"] == pgid
            and info["state"] not in ("Z", "X")
        ):
            members.append(pid)
    return sorted(members)


def proc_pids_with_env_token(token: str | None) -> list[int]:
    """Return PIDs whose /proc/<pid>/environ contains the exact token pair."""
    if not isinstance(token, str) or token == "":
        return []
    needle = f"{PROCESS_TOKEN_ENV}={token}".encode("utf-8")
    matched: list[int] = []
    for pid in _all_pids():
        try:
            data = Path(f"/proc/{pid}/environ").read_bytes()
        except OSError:
            continue
        if needle in data.split(b"\x00"):
            matched.append(pid)
    return sorted(matched)


def _descendant_pids(pid: int) -> set[int]:
    children: dict[int, list[int]] = {}
    for candidate in _all_pids():
        info = _read_proc_stat(candidate)
        if info is not None:
            children.setdefault(info["ppid"], []).append(candidate)
    result: set[int] = set()
    stack = [pid]
    seen = {pid}
    while stack:
        current = stack.pop()
        for child in children.get(current, []):
            if child not in seen:
                seen.add(child)
                result.add(child)
                stack.append(child)
    return result


def _target_alive(pid: int) -> bool:
    info = _read_proc_stat(pid)
    if info is None:
        return False
    if info["state"] in ("Z", "X"):
        return False
    return True


def process_ref_alive(ref: dict) -> bool:
    """Positive-identity liveness check for a recorded process reference."""
    if not isinstance(ref, dict):
        return False
    pid = ref.get("pid")
    start_time = ref.get("start_time")
    token = ref.get("token")
    if (
        isinstance(pid, int)
        and not isinstance(pid, bool)
        and pid > 1
        and start_time is not None
    ):
        current = process_start_time(pid)
        if current is not None and current == start_time:
            return True
    if isinstance(token, str) and token:
        if proc_pids_with_env_token(token):
            return True
    return False


def terminate_process_tree(ref: dict, grace: float = 0.5) -> list[int]:
    """Terminate a positively identified process tree without ever signaling self/PID 1."""
    if not isinstance(ref, dict):
        return []
    pid = ref.get("pid")
    pgid = ref.get("pgid")
    start_time = ref.get("start_time")
    token = ref.get("token")
    self_pid = os.getpid()
    self_pgrp = os.getpgrp() if hasattr(os, "getpgrp") else None

    def safe_pid(value: Any) -> bool:
        return (
            isinstance(value, int)
            and not isinstance(value, bool)
            and value > 1
            and value != self_pid
        )

    def safe_pgid(value: Any) -> bool:
        return (
            isinstance(value, int)
            and not isinstance(value, bool)
            and value > 1
            and value != self_pgrp
        )

    leader_alive = False
    stale_identity = False
    stat = _read_proc_stat(pid) if safe_pid(pid) else None
    token_pids = {
        p for p in proc_pids_with_env_token(token) if safe_pid(p)
    } if isinstance(token, str) and token else set()
    if start_time is not None and isinstance(pid, int) and pid > 1:
        if stat is not None:
            if stat["start_time"] == start_time:
                leader_alive = True
            else:
                # Same pid, different start time: PID was reused. Do not trust
                # pid or pgid; only positively token-identified processes.
                stale_identity = True
        else:
            # Leader no longer has a /proc entry; scan group/token children.
            stale_identity = False
    elif start_time is None:
        if token and isinstance(pid, int) and pid in token_pids:
            leader_alive = True
        elif not token:
            stale_identity = True

    targets: set[int] = set(token_pids)
    group_pgid: int | None = None
    if not stale_identity:
        if leader_alive and safe_pid(pid):
            targets.add(pid)
            targets |= _descendant_pids(pid)
            if stat is not None and safe_pgid(pgid) and stat["pgrp"] == pgid:
                group_pgid = pgid
                targets |= set(process_group_members(pgid))
        elif start_time is not None and stat is None:
            # Leader exited: find surviving children in the group only when
            # positively identified by the per-run environment token. Never
            # trust a dead leader's numeric pgid alone (it may have been
            # recycled by an unrelated process group).
            if safe_pgid(pgid):
                targets |= set(process_group_members(pgid)) & token_pids
    targets = {p for p in targets if safe_pid(p)}
    if not targets and group_pgid is None:
        return []

    def signal_targets(sig: int) -> None:
        if group_pgid is not None and safe_pgid(group_pgid):
            try:
                os.killpg(group_pgid, sig)
            except OSError:
                pass
        for target in sorted(targets):
            if not safe_pid(target):
                continue
            try:
                os.kill(target, sig)
            except OSError:
                pass

    signal_targets(signal.SIGTERM)
    deadline = time.monotonic() + max(0.0, float(grace))
    while time.monotonic() < deadline:
        alive = any(_target_alive(target) for target in targets)
        if group_pgid is not None and process_group_members(group_pgid):
            alive = True
        if not alive:
            break
        time.sleep(0.02)
    if isinstance(token, str) and token:
        late = {
            p
            for p in proc_pids_with_env_token(token)
            if safe_pid(p) and p not in targets
        }
        targets |= late
    signal_targets(signal.SIGKILL)
    return sorted(targets)


# ---------------------------------------------------------------------- module helpers


def handoff_commander(
    board: Any,
    task_id: str,
    from_id: str,
    to_id: str,
    profile: dict,
    **kwargs: Any,
) -> dict:
    return TaskControlStore(board).handoff_commander(
        task_id, from_id, to_id, profile=profile, **kwargs
    )


def supersede_task(
    board: Any, old_id: str, new_id: str, **kwargs: Any
) -> dict:
    return TaskControlStore(board).supersede_task(old_id, new_id, **kwargs)


def cancel_task(board: Any, task_id: str, **kwargs: Any) -> dict:
    return TaskControlStore(board).cancel_task(task_id, **kwargs)
