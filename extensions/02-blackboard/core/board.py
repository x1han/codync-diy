"""Deterministic filesystem board: shared blackboard state machine for MVP v3."""

from __future__ import annotations

import copy
import datetime as _dt
import errno
import hashlib
import json
import os
import re
import secrets
import shutil
import tempfile
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Callable, Iterator

from .circuit_breaker import decide as breaker_decide
from .errors import BoardError, IntegrityError, InvalidTransition, LockTimeout, ValidationError
from .validation import (
    ATTEMPT_RE,
    ID_RE,
    STATES,
    TERMINAL_STATES,
    canonical_bytes,
    canonical_json,
    normalize_spec,
    sha256_hex,
    validate_artifact,
    validate_history_event,
    validate_id,
    validate_spec,
    validate_state,
    validate_timestamp,
    validate_verdict,
    validate_verdict_aggregate,
)

try:  # POSIX
    import fcntl  # type: ignore
except ImportError:  # pragma: no cover - Windows fallback
    fcntl = None

try:  # Windows best-effort fallback
    import msvcrt  # type: ignore
except ImportError:  # pragma: no cover - POSIX
    msvcrt = None

if fcntl is None and msvcrt is None:  # pragma: no cover
    raise RuntimeError("no supported file locking module available")

ZERO_HASH = "0" * 64


def atomic_write_bytes(path: Path, data: bytes) -> None:
    """Write bytes atomically: temp file + fsync + os.replace."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(
        prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent)
    )
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_name, path)
        try:
            dir_fd = os.open(str(path.parent), os.O_RDONLY)
            try:
                os.fsync(dir_fd)
            finally:
                os.close(dir_fd)
        except OSError:
            pass
    except BaseException:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def _sanitize_project(raw: str) -> str:
    cleaned = "".join(
        ch
        if ch in "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789._-"
        else "-"
        for ch in str(raw)
    )
    if cleaned in ("", ".", "..") or cleaned.startswith(".."):
        return "default"
    return cleaned


def _derived_project_name() -> str:
    cwd = os.path.abspath(os.getcwd())
    base = os.path.basename(cwd.rstrip(os.sep)) or "default"
    sanitized = _sanitize_project(base)
    digest = hashlib.sha256(cwd.encode("utf-8")).hexdigest()[:8]
    return f"{sanitized}-{digest}"


def _truncate_reason(reason: str, limit: int = 4000) -> str:
    if len(reason) <= limit:
        return reason
    return reason[: limit - 1] + "…"


class Board:
    """Filesystem-backed task board with locks, hash-chained history, and recovery."""

    def __init__(
        self,
        root: str | os.PathLike | None = None,
        *,
        project: str | None = None,
        clock: Callable[[], str] | None = None,
        id_source: Callable[[], Any] | None = None,
        lock_timeout: float = 30.0,
    ) -> None:
        if root is not None:
            self.root = Path(root).expanduser()
        else:
            if project is not None:
                raw_project = project
            else:
                env_project = os.environ.get("AGENT_BLACKBOARD_PROJECT")
                if env_project is not None and env_project != "":
                    raw_project = env_project
                else:
                    raw_project = _derived_project_name()
            project_value = _sanitize_project(raw_project)
            self.root = Path.home() / ".agent-blackboard" / "boards" / project_value
        self.clock = clock
        self.id_source = id_source
        self.lock_timeout = float(lock_timeout)
        (self.root / "tasks").mkdir(parents=True, exist_ok=True)
        (self.root / "locks").mkdir(parents=True, exist_ok=True)

    # ------------------------------------------------------------------ time/ids

    def now(self) -> str:
        return self._now(None)

    def _now(self, now: str | None) -> str:
        if now is not None:
            validate_timestamp(now, "now")
            return now
        if self.clock is not None:
            value = self.clock()
        else:
            value = _dt.datetime.now(_dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        return validate_timestamp(value, "clock")

    def _generate_task_id(self, now_str: str) -> str:
        date_part = now_str[:10].replace("-", "")
        token: Any
        if self.id_source is not None:
            if callable(self.id_source):
                token = self.id_source()
            else:
                token = next(self.id_source)
        else:
            token = secrets.token_hex(4)
        token_str = str(token)
        if re.fullmatch(r"[0-9a-fA-F]{8}", token_str):
            hex8 = token_str.lower()
        else:
            hex8 = hashlib.sha256(token_str.encode("utf-8")).hexdigest()[:8]
        return f"task-{date_part}-{hex8}"

    # ------------------------------------------------------------------ locking

    def _lock_path(self, lock_name: str) -> Path:
        return self.root / "locks" / f"{lock_name}.lock"

    @contextmanager
    def _acquire_one_lock(self, lock_name: str) -> Iterator[None]:
        lock_path = self._lock_path(lock_name)
        lock_path.parent.mkdir(parents=True, exist_ok=True)
        deadline = time.monotonic() + self.lock_timeout
        handle: int | None = None
        while True:
            if fcntl is not None:
                fd = os.open(str(lock_path), os.O_RDWR | os.O_CREAT, 0o666)
                try:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    handle = fd
                    break
                except OSError as exc:
                    if exc.errno in (errno.EACCES, errno.EAGAIN):
                        os.close(fd)
                        if time.monotonic() >= deadline:
                            raise LockTimeout(f"timed out acquiring lock {lock_name}") from exc
                        time.sleep(0.01)
                        continue
                    os.close(fd)
                    raise
            else:  # pragma: no cover - Windows best-effort
                fd = os.open(str(lock_path), os.O_RDWR | os.O_CREAT, 0o666)
                try:
                    if os.fstat(fd).st_size == 0:
                        os.write(fd, b"\0")
                    os.lseek(fd, 0, os.SEEK_SET)
                    msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
                    handle = fd
                    break
                except OSError as exc:
                    os.close(fd)
                    if time.monotonic() >= deadline:
                        raise LockTimeout(f"timed out acquiring lock {lock_name}") from exc
                    time.sleep(0.01)
        try:
            yield
        finally:
            if handle is not None:
                if fcntl is not None:
                    try:
                        fcntl.flock(handle, fcntl.LOCK_UN)
                    finally:
                        os.close(handle)
                else:  # pragma: no cover
                    try:
                        os.lseek(handle, 0, os.SEEK_SET)
                        msvcrt.locking(handle, msvcrt.LK_UNLCK, 1)
                    except OSError:
                        pass
                    finally:
                        os.close(handle)

    @contextmanager
    def _acquire_locks(self, lock_names: list[str]) -> Iterator[None]:
        acquired: list[Any] = []
        try:
            for name in lock_names:
                ctx = self._acquire_one_lock(name)
                ctx.__enter__()
                acquired.append(ctx)
            yield
        finally:
            for ctx in reversed(acquired):
                try:
                    ctx.__exit__(None, None, None)
                except Exception:
                    pass

    def _task_dir(self, task_id: str) -> Path:
        validate_id(task_id, "task_id")
        return self.root / "tasks" / task_id

    def task_dir(self, task_id: str) -> Path:
        return self._task_dir(task_id)

    def _declared_children_unsafe(self, task_id: str) -> list[str]:
        """Best-effort child list used only to choose lock targets."""
        children: list[str] = []
        tdir = self.root / "tasks" / task_id
        for path, getter in (
            (tdir / "spec.json", lambda obj: obj.get("child_task_ids") or []),
            (tdir / "state.json", lambda obj: (obj.get("state") or {}).get("child_task_ids") or []),
        ):
            try:
                obj = json.loads(path.read_text(encoding="utf-8"))
                values = getter(obj)
                if isinstance(values, list):
                    for value in values:
                        if isinstance(value, str) and value not in children:
                            children.append(value)
            except Exception:
                continue
        return children

    def _existing_child_lock_targets_locked(self, task_id: str) -> list[str]:
        """Existing declared child ids to lock after the parent lock.

        Callers that base lock acquisition on this result must already hold
        the parent lock so the declared/existing child set cannot change
        underneath them.
        """
        children = self._declared_children_unsafe(task_id)
        targets: list[str] = []
        for child_id in sorted(set(children)):
            if child_id == task_id:
                continue
            if ID_RE.match(child_id) and (self.root / "tasks" / child_id).is_dir():
                targets.append(child_id)
        return targets

    def _lock_targets(self, task_id: str) -> list[str]:
        return [task_id] + self._existing_child_lock_targets_locked(task_id)

    @contextmanager
    def _acquire_task_locks(self, task_id: str) -> Iterator[None]:
        """Acquire parent lock first, then existing child locks under it.

        Lock ordering is always parent first, then existing declared children
        sorted lexicographically. The child set is read only while the parent
        lock is held; if it still changes before the child locks are acquired,
        all locks are released and the target set is recomputed.
        """
        validate_id(task_id, "task_id")
        while True:
            with self._acquire_one_lock(task_id):
                child_ids = self._existing_child_lock_targets_locked(task_id)
                with self._acquire_locks(child_ids):
                    if (
                        self._existing_child_lock_targets_locked(task_id)
                        == child_ids
                    ):
                        yield
                        return

    # ------------------------------------------------------------------ persistence helpers

    def _write_state_file_locked(self, task_dir: Path, state: dict, head_hash: str) -> None:
        envelope = {
            "seq": state["seq"],
            "history_head_hash": head_hash,
            "state": state,
        }
        atomic_write_bytes(task_dir / "state.json", canonical_bytes(envelope))

    def _append_history_line_locked(self, task_dir: Path, record: dict) -> None:
        data = canonical_bytes(record)
        path = task_dir / "history.jsonl"
        fd = os.open(str(path), os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o666)
        try:
            view = memoryview(data)
            while view:
                written = os.write(fd, view)
                view = view[written:]
            os.fsync(fd)
        finally:
            os.close(fd)

    def _find_document(self, base_dir: Path, doc_id: str) -> Path | None:
        if not base_dir.is_dir():
            return None
        matches: list[Path] = []
        for round_dir in sorted(base_dir.glob("round-*")):
            if not round_dir.is_dir():
                continue
            candidate = round_dir / f"{doc_id}.json"
            if candidate.is_file():
                matches.append(candidate)
        if len(matches) > 1:
            raise IntegrityError(f"duplicate document files for id {doc_id}")
        return matches[0] if matches else None

    def _verify_state_pointers_locked(self, task_dir: Path, state: dict) -> None:
        if state.get("active_artifact_id"):
            path = self._find_document(task_dir / "artifacts", state["active_artifact_id"])
            if path is None:
                raise IntegrityError(
                    f"active artifact file missing for {state['active_artifact_id']}"
                )
            if sha256_hex(path.read_bytes()) != state.get("active_artifact_sha256"):
                raise IntegrityError(
                    f"active artifact file hash mismatch for {state['active_artifact_id']}"
                )
        if state.get("last_verdict_id"):
            path = self._find_document(task_dir / "verdicts", state["last_verdict_id"])
            if path is None:
                raise IntegrityError(
                    f"last verdict file missing for {state['last_verdict_id']}"
                )
            if sha256_hex(path.read_bytes()) != state.get("last_verdict_sha256"):
                raise IntegrityError(
                    f"last verdict file hash mismatch for {state['last_verdict_id']}"
                )

    def _verify_record(
        self,
        record: dict,
        task_id: str,
        expected_seq: int,
        expected_prev: str,
        prev_state: dict | None,
    ) -> None:
        if not isinstance(record, dict):
            raise IntegrityError("history record is not an object")
        entry_hash = record.get("entry_hash")
        if not isinstance(entry_hash, str):
            raise IntegrityError("history record missing entry_hash")
        body = {key: value for key, value in record.items() if key != "entry_hash"}
        computed = sha256_hex(canonical_bytes(body))
        if computed != entry_hash:
            raise IntegrityError("history entry_hash mismatch")
        try:
            validate_history_event(record)
        except ValidationError as exc:
            raise IntegrityError(f"invalid history event: {exc}") from exc
        if record["seq"] != expected_seq:
            raise IntegrityError("history seq is not contiguous")
        if record["prev_hash"] != expected_prev:
            raise IntegrityError("history prev_hash chain mismatch")
        state = record["state"]
        if state["task_id"] != task_id:
            raise IntegrityError("history state task_id mismatch")
        if prev_state is None:
            if record["event"] != "CREATE" or record["from_state"] is not None:
                raise IntegrityError("first history event must be CREATE with no from_state")
            if record["seq"] != 1:
                raise IntegrityError("first history event must have seq 1")
        else:
            if record["from_state"] != prev_state["state"]:
                raise IntegrityError("history from_state mismatch")
            if state["seq"] != prev_state["seq"] + 1:
                raise IntegrityError("history state seq did not advance by one")
            if state["created_at"] != prev_state["created_at"]:
                raise IntegrityError("history state created_at changed")

    def _load_locked(self, task_id: str) -> dict:
        task_dir = self._task_dir(task_id)
        if not task_dir.is_dir():
            raise BoardError(f"task not found: {task_id}")
        hist_path = task_dir / "history.jsonl"
        if not hist_path.is_file():
            raise IntegrityError(f"{task_id}: history.jsonl is missing")
        raw = hist_path.read_bytes()
        if raw == b"":
            raise IntegrityError(f"{task_id}: history.jsonl is empty")
        lines = raw.splitlines(keepends=True)
        records: list[dict] = []
        expected_prev = ZERO_HASH
        torn_tail = False
        for idx, line in enumerate(lines):
            is_last = idx == len(lines) - 1
            if not line.endswith(b"\n"):
                if is_last:
                    torn_tail = True
                    break
                raise IntegrityError(f"{task_id}: history line {idx + 1} lacks newline")
            try:
                obj = json.loads(line[:-1].decode("utf-8"))
                if not isinstance(obj, dict):
                    raise ValueError("not an object")
            except (UnicodeDecodeError, json.JSONDecodeError, ValueError):
                if is_last:
                    torn_tail = True
                    break
                raise IntegrityError(f"{task_id}: corrupted history line {idx + 1}")
            try:
                self._verify_record(
                    obj,
                    task_id,
                    len(records) + 1,
                    expected_prev,
                    records[-1]["state"] if records else None,
                )
            except IntegrityError:
                raise
            records.append(obj)
            expected_prev = obj["entry_hash"]
        if torn_tail:
            keep = b"".join(lines[:-1])
            with open(hist_path, "r+b") as handle:
                handle.seek(0)
                handle.truncate(len(keep))
                handle.flush()
                os.fsync(handle.fileno())
            if not records:
                raise IntegrityError(f"{task_id}: no complete history events remain")
        if not records:
            raise IntegrityError(f"{task_id}: history has no events")

        last_state = copy.deepcopy(records[-1]["state"])
        head_hash = records[-1]["entry_hash"]
        validate_state(last_state)

        state_path = task_dir / "state.json"
        adopt = False
        if state_path.is_file():
            try:
                envelope = json.loads(state_path.read_text(encoding="utf-8"))
            except Exception:
                envelope = None
            if isinstance(envelope, dict):
                env_seq = envelope.get("seq")
                if (
                    isinstance(env_seq, int)
                    and not isinstance(env_seq, bool)
                    and env_seq > last_state["seq"]
                ):
                    raise IntegrityError(f"{task_id}: state.json is ahead of history")
                if (
                    env_seq == last_state["seq"]
                    and envelope.get("history_head_hash") == head_hash
                    and envelope.get("state") == last_state
                ):
                    adopt = True
        if not adopt:
            self._write_state_file_locked(task_dir, last_state, head_hash)

        # ---- restore/validate Spec from the last authoritative snapshot ----
        spec_snapshot: dict | None = None
        spec_hash: str | None = None
        for record in reversed(records):
            if record["event"] in ("CREATE", "SPEC_UPDATED"):
                payload = record.get("payload") or {}
                if "spec" in payload and "spec_sha256" in payload:
                    spec_snapshot = payload["spec"]
                    spec_hash = payload["spec_sha256"]
                    break
        if spec_snapshot is None or not isinstance(spec_hash, str):
            raise IntegrityError(f"{task_id}: history has no spec snapshot")
        try:
            validate_spec(spec_snapshot)
        except ValidationError as exc:
            raise IntegrityError(f"{task_id}: history spec snapshot invalid: {exc}") from exc
        computed_spec_hash = sha256_hex(canonical_bytes(spec_snapshot))
        if computed_spec_hash != spec_hash:
            raise IntegrityError(f"{task_id}: history spec snapshot hash mismatch")
        spec_path = task_dir / "spec.json"
        needs_restore = True
        if spec_path.is_file():
            try:
                if sha256_hex(spec_path.read_bytes()) == spec_hash:
                    needs_restore = False
            except OSError:
                needs_restore = True
        if needs_restore:
            atomic_write_bytes(spec_path, canonical_bytes(spec_snapshot))
        if (
            last_state.get("spec_sha256") is not None
            and last_state["spec_sha256"] != spec_hash
        ):
            raise IntegrityError(f"{task_id}: pinned spec hash mismatch")

        self._verify_state_pointers_locked(task_dir, last_state)
        return {
            "records": records,
            "state": last_state,
            "head": head_hash,
            "spec": copy.deepcopy(spec_snapshot),
            "spec_hash": spec_hash,
        }

    def _commit_locked(
        self,
        task_id: str,
        loaded: dict,
        new_state: dict,
        event: str,
        payload: dict,
        now_str: str,
        *,
        post_history_write: Callable[[], None] | None = None,
    ) -> tuple[dict, dict]:
        new_state["updated_at"] = now_str
        validate_state(new_state)
        prev_state = loaded["state"]
        from_state = prev_state["state"] if prev_state is not None else None
        body = {
            "seq": new_state["seq"],
            "event": event,
            "from_state": from_state,
            "to_state": new_state["state"],
            "round": new_state["round"],
            "failed_rounds": new_state["failed_rounds"],
            "at": now_str,
            "payload": payload,
            "state": new_state,
            "prev_hash": loaded["head"],
        }
        entry_hash = sha256_hex(canonical_bytes(body))
        record = dict(body)
        record["entry_hash"] = entry_hash
        validate_history_event(record)
        task_dir = self._task_dir(task_id)
        self._append_history_line_locked(task_dir, record)
        if post_history_write is not None:
            post_history_write()
        self._write_state_file_locked(task_dir, new_state, entry_hash)
        loaded["records"].append(record)
        loaded["state"] = new_state
        loaded["head"] = entry_hash
        return new_state, record

    def _require_pinned_spec(self, task_id: str, loaded: dict, *, allow_unpinned: bool = False) -> str:
        spec_hash = sha256_hex(canonical_bytes(loaded["spec"]))
        pinned = loaded["state"].get("spec_sha256")
        if pinned is None:
            if allow_unpinned:
                return spec_hash
            raise IntegrityError(f"{task_id}: spec is not pinned yet")
        if pinned != spec_hash:
            raise IntegrityError(f"{task_id}: spec hash does not match pinned spec_sha256")
        return spec_hash

    def _scan_reservations_locked(self) -> dict[str, list[str]]:
        reservations: dict[str, list[str]] = {}
        tasks_root = self.root / "tasks"
        if not tasks_root.is_dir():
            return reservations
        for task_dir in sorted(tasks_root.iterdir(), key=lambda p: p.name):
            if not task_dir.is_dir():
                continue
            if not ID_RE.match(task_dir.name):
                continue
            try:
                spec = json.loads((task_dir / "spec.json").read_text(encoding="utf-8"))
            except Exception:
                continue
            children = spec.get("child_task_ids") if isinstance(spec, dict) else None
            if not isinstance(children, list):
                continue
            for child_id in children:
                if isinstance(child_id, str) and ID_RE.match(child_id):
                    reservations.setdefault(child_id, []).append(task_dir.name)
        return reservations

    # ------------------------------------------------------------------ state helpers

    def _set_terminal(
        self,
        new_state: dict,
        state_name: str,
        reason: str | None,
        now_str: str,
        task_id: str,
        new_seq: int,
    ) -> None:
        new_state["state"] = state_name
        new_state["finished_at"] = now_str
        new_state["active_attempt_id"] = None
        if state_name == "DONE":
            new_state["blocked_reason"] = None
        else:
            if not reason or not str(reason).strip():
                reason = "blocked for human decision"
            new_state["blocked_reason"] = _truncate_reason(str(reason).strip())
        new_state["notification"] = {
            "pending": True,
            "event_id": f"{task_id}:{new_seq}",
            "state": state_name,
            "created_at": now_str,
        }

    def _failure_block_reason(
        self, failed_rounds: int, max_failed_rounds: int, reason: str, verdict_id: str
    ) -> str:
        text = (
            f"circuit breaker: {failed_rounds}/{max_failed_rounds} failed rounds; "
            f"reason: {reason}; verdict: {verdict_id}"
        )
        return _truncate_reason(text)

    def _reconcile_parent_locked(self, parent_id: str, loaded: dict, now_str: str) -> dict:
        state = loaded["state"]
        if state["state"] in TERMINAL_STATES or not state["child_task_ids"]:
            return loaded
        for child_id in state["child_task_ids"]:
            child_dir = self.root / "tasks" / child_id
            if not child_dir.is_dir():
                continue
            child_loaded = self._load_locked(child_id)
            child_state = child_loaded["state"]
            if child_state["state"] == "BLOCKED_FOR_HUMAN":
                child_reason = child_state.get("blocked_reason") or "blocked"
                reason = _truncate_reason(f"child {child_id} blocked: {child_reason}")
                new_state = copy.deepcopy(state)
                new_seq = state["seq"] + 1
                new_state["seq"] = new_seq
                self._set_terminal(
                    new_state, "BLOCKED_FOR_HUMAN", reason, now_str, parent_id, new_seq
                )
                payload = {
                    "child_task_id": child_id,
                    "child_blocked_reason": child_reason,
                }
                self._commit_locked(parent_id, loaded, new_state, "CHILD_BLOCKED", payload, now_str)
                return loaded
        return loaded

    def _reconcile_if_parent_locked(self, task_id: str, loaded: dict, now_str: str) -> dict:
        if loaded["state"]["child_task_ids"]:
            return self._reconcile_parent_locked(task_id, loaded, now_str)
        return loaded

    # ------------------------------------------------------------------ public API: create/spec

    def _create_task_files_locked(
        self, task_id: str, spec: dict, spec_hash: str, now_str: str
    ) -> dict:
        task_dir = self._task_dir(task_id)
        task_dir.parent.mkdir(parents=True, exist_ok=True)
        try:
            os.mkdir(task_dir)
        except FileExistsError as exc:
            raise ValidationError(f"task_id already exists: {task_id}") from exc
        created = False
        try:
            atomic_write_bytes(task_dir / "spec.json", canonical_bytes(spec))
            state = {
                "schema_version": "1.0.0",
                "task_id": task_id,
                "state": "SPEC_READY",
                "seq": 1,
                "round": 0,
                "failed_rounds": 0,
                "max_failed_rounds": spec.get("max_failed_rounds", 2),
                "spec_sha256": None,
                "created_at": now_str,
                "updated_at": now_str,
                "round_started_at": None,
                "active_attempt_id": None,
                "active_artifact_id": None,
                "active_artifact_sha256": None,
                "last_verdict_id": None,
                "last_verdict_sha256": None,
                "finished_at": None,
                "blocked_reason": None,
                "notification": None,
                "parent_task_id": spec.get("parent_task_id"),
                "child_task_ids": list(spec.get("child_task_ids", [])),
            }
            validate_state(state)
            loaded = {"records": [], "state": None, "head": ZERO_HASH, "spec": spec, "spec_hash": spec_hash}
            payload = {
                "spec": copy.deepcopy(spec),
                "spec_sha256": spec_hash,
                "parent_task_id": spec.get("parent_task_id"),
                "child_task_ids": list(spec.get("child_task_ids", [])),
            }
            self._commit_locked(task_id, loaded, state, "CREATE", payload, now_str)
            created = True
            return state
        finally:
            if not created:
                shutil.rmtree(task_dir, ignore_errors=True)

    def create_task(self, spec: dict, *, now: str | None = None) -> dict:
        now_str = self._now(now)
        if not isinstance(spec, dict):
            raise ValidationError("spec must be an object")
        candidate = copy.deepcopy(spec)
        if "created_at" not in candidate:
            candidate["created_at"] = now_str
        if "task_id" not in candidate:
            candidate["task_id"] = self._generate_task_id(now_str)
        candidate = normalize_spec(candidate)
        validate_spec(candidate)
        spec_hash = sha256_hex(canonical_bytes(candidate))
        repo_root = candidate["workspace"]["repo_root"]
        root_resolved = self.root.resolve()
        repo_resolved = Path(repo_root).resolve()
        if root_resolved.is_relative_to(repo_resolved):
            raise ValidationError("board root must not resolve inside spec.workspace.repo_root")

        task_id = candidate["task_id"]
        parent_id = candidate.get("parent_task_id")
        child_ids = list(candidate.get("child_task_ids", []))
        created_state: dict | None = None
        with self._acquire_one_lock("_create"):
            if self._task_dir(task_id).exists():
                raise ValidationError(f"task_id already exists: {task_id}")
            reservations = self._scan_reservations_locked()
            if parent_id is not None:
                if child_ids:
                    raise ValidationError("child tasks cannot declare children")
                if task_id == parent_id:
                    raise ValidationError("task cannot be its own parent")
                for owner in reservations.get(task_id, []):
                    if owner != parent_id:
                        raise ValidationError(f"task_id {task_id} is reserved by another parent")
                parent_dir = self._task_dir(parent_id)
                if not parent_dir.is_dir():
                    raise ValidationError(f"parent task does not exist: {parent_id}")
                with self._acquire_locks([parent_id]):
                    parent_loaded = self._load_locked(parent_id)
                    parent_state = parent_loaded["state"]
                    parent_spec = parent_loaded["spec"]
                    if parent_state["state"] in TERMINAL_STATES:
                        raise ValidationError("parent task is already terminal")
                    if (
                        parent_state.get("parent_task_id") is not None
                        or parent_spec.get("parent_task_id") is not None
                    ):
                        raise ValidationError("parent task must be top-level (no nesting)")
                    declared_state = list(parent_state.get("child_task_ids") or [])
                    declared_spec = list(parent_spec.get("child_task_ids") or [])
                    if task_id not in declared_state or task_id not in declared_spec:
                        raise ValidationError("parent task does not declare this child_task_id")
                    with self._acquire_locks([task_id]):
                        created_state = self._create_task_files_locked(
                            task_id, candidate, spec_hash, now_str
                        )
            else:
                if task_id in reservations:
                    raise ValidationError(f"task_id {task_id} is reserved as a child task")
                for child_id in child_ids:
                    if child_id == task_id:
                        raise ValidationError("parent cannot list itself as a child")
                    if self._task_dir(child_id).exists():
                        raise ValidationError(f"declared child id already exists: {child_id}")
                    if child_id in reservations:
                        raise ValidationError(f"declared child id reserved by another parent: {child_id}")
                with self._acquire_locks([task_id]):
                    created_state = self._create_task_files_locked(
                        task_id, candidate, spec_hash, now_str
                    )
        assert created_state is not None
        return copy.deepcopy(created_state)

    def update_spec(self, task_id: str, spec: dict, *, now: str | None = None) -> dict:
        now_str = self._now(now)
        validate_id(task_id, "task_id")
        if not isinstance(spec, dict):
            raise ValidationError("spec must be an object")
        result: dict | None = None
        with self._acquire_task_locks(task_id):
            loaded = self._load_locked(task_id)
            loaded = self._reconcile_if_parent_locked(task_id, loaded, now_str)
            old_state = loaded["state"]
            old_spec = loaded["spec"]
            if old_state["state"] != "SPEC_READY":
                raise InvalidTransition(
                    f"update_spec is only allowed in SPEC_READY, not {old_state['state']}"
                )
            candidate = normalize_spec(spec)
            validate_spec(candidate)
            if candidate["task_id"] != task_id:
                raise ValidationError("spec.task_id must match task_id")
            immutable_equal = (
                candidate["schema_version"] == old_spec["schema_version"]
                and candidate["task_id"] == old_spec["task_id"]
                and candidate["workspace"] == old_spec["workspace"]
                and candidate["created_at"] == old_spec["created_at"]
                and candidate.get("parent_task_id") == old_spec.get("parent_task_id")
                and list(candidate.get("child_task_ids", []))
                == list(old_spec.get("child_task_ids", []))
            )
            if not immutable_equal:
                raise ValidationError(
                    "immutable spec fields changed: schema_version/task_id/workspace/"
                    "created_at/parent_task_id/child_task_ids"
                )
            new_hash = sha256_hex(canonical_bytes(candidate))
            new_state = copy.deepcopy(old_state)
            new_state["seq"] = old_state["seq"] + 1
            new_state["max_failed_rounds"] = candidate.get("max_failed_rounds", 2)
            payload = {"spec": copy.deepcopy(candidate), "spec_sha256": new_hash}
            spec_path = self._task_dir(task_id) / "spec.json"
            self._commit_locked(
                task_id,
                loaded,
                new_state,
                "SPEC_UPDATED",
                payload,
                now_str,
                post_history_write=lambda: atomic_write_bytes(
                    spec_path, canonical_bytes(candidate)
                ),
            )
            result = new_state
        return copy.deepcopy(result)

    # ------------------------------------------------------------------ public API: transitions

    def dispatch(self, task_id: str, *, now: str | None = None) -> dict:
        now_str = self._now(now)
        validate_id(task_id, "task_id")
        result_state: dict | None = None
        with self._acquire_task_locks(task_id):
            loaded = self._load_locked(task_id)
            loaded = self._reconcile_if_parent_locked(task_id, loaded, now_str)
            state = loaded["state"]
            spec = loaded["spec"]
            if state["state"] == "IN_PROGRESS":
                return copy.deepcopy(state)
            if state["state"] != "SPEC_READY":
                raise InvalidTransition(
                    f"dispatch is only allowed in SPEC_READY, not {state['state']}"
                )
            spec_hash = sha256_hex(canonical_bytes(spec))
            pinned = state.get("spec_sha256")
            if pinned is not None and pinned != spec_hash:
                raise IntegrityError("spec hash does not match pinned spec_sha256")
            if state["child_task_ids"]:
                if state.get("parent_task_id") is not None:
                    raise ValidationError("a task with children cannot have a parent")
                spec_children = list(spec.get("child_task_ids") or [])
                if spec_children != list(state["child_task_ids"]):
                    raise IntegrityError("state/spec child_task_ids mismatch")
                for child_id in state["child_task_ids"]:
                    if not (self.root / "tasks" / child_id).is_dir():
                        raise ValidationError(f"declared child task does not exist: {child_id}")
                    child_loaded = self._load_locked(child_id)
                    if (
                        child_loaded["state"].get("parent_task_id") != task_id
                        or child_loaded["spec"].get("parent_task_id") != task_id
                    ):
                        raise ValidationError(f"child {child_id} is not linked to parent {task_id}")
            new_state = copy.deepcopy(state)
            new_state["seq"] = state["seq"] + 1
            new_state["state"] = "IN_PROGRESS"
            new_state["round"] = 1
            new_state["spec_sha256"] = spec_hash
            new_state["active_attempt_id"] = f"att-{task_id}-r001-develop"
            new_state["active_artifact_id"] = None
            new_state["active_artifact_sha256"] = None
            new_state["last_verdict_id"] = None
            new_state["last_verdict_sha256"] = None
            new_state["round_started_at"] = now_str
            new_state["finished_at"] = None
            new_state["blocked_reason"] = None
            new_state["notification"] = None
            payload = {
                "spec_sha256": spec_hash,
                "round": 1,
                "attempt_id": new_state["active_attempt_id"],
            }
            self._commit_locked(task_id, loaded, new_state, "DISPATCH", payload, now_str)
            result_state = new_state
        assert result_state is not None
        return copy.deepcopy(result_state)

    def submit_artifact(self, task_id: str, artifact: dict, *, now: str | None = None) -> dict:
        now_str = self._now(now)
        validate_id(task_id, "task_id")
        validate_artifact(artifact)
        if artifact["task_id"] != task_id:
            raise ValidationError("artifact.task_id must match task_id")
        result_state: dict | None = None
        with self._acquire_task_locks(task_id):
            loaded = self._load_locked(task_id)
            loaded = self._reconcile_if_parent_locked(task_id, loaded, now_str)
            state = loaded["state"]
            spec = loaded["spec"]
            task_dir = self._task_dir(task_id)
            artifact_id = artifact["artifact_id"]
            artifact_bytes = canonical_bytes(artifact)
            existing = self._find_document(task_dir / "artifacts", artifact_id)
            if existing is not None:
                if existing.read_bytes() != artifact_bytes:
                    raise IntegrityError(
                        f"artifact {artifact_id} already exists with different bytes"
                    )
                crash_recovery = (
                    state["state"] == "IN_PROGRESS"
                    and state["round"] == artifact["round"]
                    and state["active_artifact_id"] is None
                )
                if not crash_recovery:
                    return copy.deepcopy(state)
            if state["state"] != "IN_PROGRESS":
                raise InvalidTransition(
                    f"submit_artifact is only allowed in IN_PROGRESS, not {state['state']}"
                )
            if artifact["round"] != state["round"]:
                raise ValidationError(
                    f"artifact.round {artifact['round']} does not match state.round {state['round']}"
                )
            spec_hash = self._require_pinned_spec(task_id, loaded)
            spec_workspace = spec["workspace"]
            workspace = artifact["workspace"]
            if os.path.abspath(workspace["repo_root"]) != os.path.abspath(
                spec_workspace["repo_root"]
            ):
                raise ValidationError("artifact.workspace.repo_root does not match Spec")
            if workspace["base_commit"] != spec_workspace["base_commit"]:
                raise ValidationError("artifact.workspace.base_commit does not match Spec")
            if state["child_task_ids"]:
                for child_id in state["child_task_ids"]:
                    if not (self.root / "tasks" / child_id).is_dir():
                        raise ValidationError(f"declared child task does not exist: {child_id}")
                    child_loaded = self._load_locked(child_id)
                    child_status = child_loaded["state"]["state"]
                    if child_status == "BLOCKED_FOR_HUMAN":
                        raise InvalidTransition(
                            f"parent cannot accept artifacts while child {child_id} is blocked"
                        )
                    if child_status != "DONE":
                        raise InvalidTransition(
                            f"parent requires all children DONE (child {child_id} is {child_status})"
                        )
            round_dir = task_dir / "artifacts" / f"round-{state['round']:03d}"
            round_dir.mkdir(parents=True, exist_ok=True)
            artifact_path = round_dir / f"{artifact_id}.json"
            if not artifact_path.exists():
                atomic_write_bytes(artifact_path, artifact_bytes)
            artifact_sha = sha256_hex(artifact_bytes)
            new_state = copy.deepcopy(state)
            new_state["seq"] = state["seq"] + 1
            new_state["state"] = "GATE_CHECKING"
            new_state["active_artifact_id"] = artifact_id
            new_state["active_artifact_sha256"] = artifact_sha
            new_state["active_attempt_id"] = f"att-{task_id}-r{state['round']:03d}-gate"
            new_state["finished_at"] = None
            new_state["blocked_reason"] = None
            new_state["notification"] = None
            payload = {
                "artifact_id": artifact_id,
                "artifact_sha256": artifact_sha,
                "round": state["round"],
                "attempt_id": new_state["active_attempt_id"],
                "spec_sha256": spec_hash,
            }
            self._commit_locked(task_id, loaded, new_state, "SUBMIT_ARTIFACT", payload, now_str)
            result_state = new_state
        assert result_state is not None
        return copy.deepcopy(result_state)

    def record_verdict(self, task_id: str, verdict: dict, *, now: str | None = None) -> dict:
        now_str = self._now(now)
        validate_id(task_id, "task_id")
        validate_verdict(verdict)
        if verdict["task_id"] != task_id:
            raise ValidationError("verdict.task_id must match task_id")
        result_state: dict | None = None
        propagate_parent = False
        with self._acquire_task_locks(task_id):
            loaded = self._load_locked(task_id)
            loaded = self._reconcile_if_parent_locked(task_id, loaded, now_str)
            state = loaded["state"]
            spec = loaded["spec"]
            task_dir = self._task_dir(task_id)
            verdict_id = verdict["verdict_id"]
            verdict_bytes = canonical_bytes(verdict)
            existing = self._find_document(task_dir / "verdicts", verdict_id)
            if existing is not None:
                if existing.read_bytes() != verdict_bytes:
                    raise IntegrityError(
                        f"verdict {verdict_id} already exists with different bytes"
                    )
                if state.get("last_verdict_id") == verdict_id:
                    return copy.deepcopy(state)
                awaiting = (
                    state["state"] in ("GATE_CHECKING", "VERIFYING")
                    and state.get("active_attempt_id") == verdict["attempt_id"]
                    and state.get("active_artifact_id") == verdict["artifact_id"]
                    and state.get("round") == verdict["round"]
                    and (
                        (state["state"] == "GATE_CHECKING" and verdict["stage"] == "gate")
                        or (state["state"] == "VERIFYING" and verdict["stage"] == "verify")
                    )
                )
                if not awaiting:
                    return copy.deepcopy(state)
            expected_stage = "gate" if state["state"] == "GATE_CHECKING" else (
                "verify" if state["state"] == "VERIFYING" else None
            )
            if expected_stage is None:
                raise InvalidTransition(
                    f"record_verdict is not allowed in state {state['state']}"
                )
            if verdict["stage"] != expected_stage:
                raise InvalidTransition(
                    f"verdict stage {verdict['stage']} does not match state {state['state']}"
                )
            if verdict["artifact_id"] != state.get("active_artifact_id"):
                raise ValidationError("verdict.artifact_id does not match active artifact")
            if verdict["round"] != state["round"]:
                raise ValidationError("verdict.round does not match state.round")
            if verdict["attempt_id"] != state.get("active_attempt_id"):
                raise ValidationError("verdict.attempt_id does not match active attempt")
            spec_hash = self._require_pinned_spec(task_id, loaded)
            validate_verdict_aggregate(spec, verdict, task_dir)

            verdict_sha = sha256_hex(verdict_bytes)
            round_dir = task_dir / "verdicts" / f"round-{state['round']:03d}"
            round_dir.mkdir(parents=True, exist_ok=True)
            verdict_path = round_dir / f"{verdict_id}.json"
            if not verdict_path.exists():
                atomic_write_bytes(verdict_path, verdict_bytes)

            old_state = state
            new_seq = old_state["seq"] + 1
            new_state = copy.deepcopy(old_state)
            new_state["seq"] = new_seq
            new_state["last_verdict_id"] = verdict_id
            new_state["last_verdict_sha256"] = verdict_sha
            stage = verdict["stage"]
            exit_code = verdict["exit_code"]
            if stage == "gate":
                if exit_code == 0:
                    event = "GATE_PASS"
                    new_state["state"] = "VERIFYING"
                    new_state["active_attempt_id"] = (
                        f"att-{task_id}-r{old_state['round']:03d}-verify"
                    )
                    new_state["finished_at"] = None
                    new_state["blocked_reason"] = None
                    new_state["notification"] = None
                elif exit_code == 1:
                    event = "GATE_FAIL"
                    new_state["failed_rounds"] = old_state["failed_rounds"] + 1
                    decision = breaker_decide(
                        new_state["failed_rounds"], old_state["max_failed_rounds"]
                    )
                    if decision == "BLOCK":
                        reason = self._failure_block_reason(
                            new_state["failed_rounds"],
                            old_state["max_failed_rounds"],
                            verdict["reason"],
                            verdict_id,
                        )
                        self._set_terminal(
                            new_state, "BLOCKED_FOR_HUMAN", reason, now_str, task_id, new_seq
                        )
                    else:
                        new_state["state"] = "IN_PROGRESS"
                        new_state["round"] = old_state["round"] + 1
                        new_state["active_attempt_id"] = (
                            f"att-{task_id}-r{new_state['round']:03d}-develop"
                        )
                        new_state["active_artifact_id"] = None
                        new_state["active_artifact_sha256"] = None
                        new_state["round_started_at"] = now_str
                        new_state["finished_at"] = None
                        new_state["blocked_reason"] = None
                        new_state["notification"] = None
                else:
                    event = "GATE_UNDECIDABLE"
                    self._set_terminal(
                        new_state,
                        "BLOCKED_FOR_HUMAN",
                        verdict["reason"],
                        now_str,
                        task_id,
                        new_seq,
                    )
            else:
                if exit_code == 0:
                    event = "VERIFY_PASS"
                    new_state["failed_rounds"] = 0
                    new_state["blocked_reason"] = None
                    self._set_terminal(
                        new_state, "DONE", None, now_str, task_id, new_seq
                    )
                elif exit_code == 1:
                    event = "VERIFY_FAIL"
                    new_state["failed_rounds"] = old_state["failed_rounds"] + 1
                    decision = breaker_decide(
                        new_state["failed_rounds"], old_state["max_failed_rounds"]
                    )
                    if decision == "BLOCK":
                        reason = self._failure_block_reason(
                            new_state["failed_rounds"],
                            old_state["max_failed_rounds"],
                            verdict["reason"],
                            verdict_id,
                        )
                        self._set_terminal(
                            new_state, "BLOCKED_FOR_HUMAN", reason, now_str, task_id, new_seq
                        )
                    else:
                        new_state["state"] = "IN_PROGRESS"
                        new_state["round"] = old_state["round"] + 1
                        new_state["active_attempt_id"] = (
                            f"att-{task_id}-r{new_state['round']:03d}-develop"
                        )
                        new_state["active_artifact_id"] = None
                        new_state["active_artifact_sha256"] = None
                        new_state["round_started_at"] = now_str
                        new_state["finished_at"] = None
                        new_state["blocked_reason"] = None
                        new_state["notification"] = None
                else:
                    event = "VERIFY_UNDECIDABLE"
                    self._set_terminal(
                        new_state,
                        "BLOCKED_FOR_HUMAN",
                        verdict["reason"],
                        now_str,
                        task_id,
                        new_seq,
                    )
            payload = {
                "verdict_id": verdict_id,
                "verdict_sha256": verdict_sha,
                "stage": stage,
                "exit_code": exit_code,
                "result": verdict["result"],
                "reason": verdict["reason"],
                "round": old_state["round"],
                "attempt_id": verdict["attempt_id"],
                "artifact_id": verdict["artifact_id"],
                "spec_sha256": spec_hash,
            }
            self._commit_locked(task_id, loaded, new_state, event, payload, now_str)
            result_state = new_state
            propagate_parent = (
                new_state["state"] in TERMINAL_STATES
                and old_state.get("parent_task_id") is not None
            )
        if propagate_parent:
            self.reconcile_parent(task_id, now=now_str)
        assert result_state is not None
        return copy.deepcopy(result_state)

    def escalate(self, task_id: str, reason: str, *, now: str | None = None) -> dict:
        now_str = self._now(now)
        validate_id(task_id, "task_id")
        if not isinstance(reason, str) or not reason.strip():
            raise ValidationError("escalate reason must be a non-empty string")
        if len(reason) > 4000:
            raise ValidationError("escalate reason must be at most 4000 characters")
        result_state: dict | None = None
        propagate_parent = False
        with self._acquire_task_locks(task_id):
            loaded = self._load_locked(task_id)
            loaded = self._reconcile_if_parent_locked(task_id, loaded, now_str)
            old_state = loaded["state"]
            if old_state["state"] in TERMINAL_STATES:
                raise InvalidTransition(
                    f"escalate is not allowed in terminal state {old_state['state']}"
                )
            new_seq = old_state["seq"] + 1
            new_state = copy.deepcopy(old_state)
            new_state["seq"] = new_seq
            self._set_terminal(
                new_state, "BLOCKED_FOR_HUMAN", reason.strip(), now_str, task_id, new_seq
            )
            payload = {"reason": reason.strip()}
            self._commit_locked(task_id, loaded, new_state, "ESCALATE", payload, now_str)
            result_state = new_state
            propagate_parent = old_state.get("parent_task_id") is not None
        if propagate_parent:
            self.reconcile_parent(task_id, now=now_str)
        assert result_state is not None
        return copy.deepcopy(result_state)

    def reconcile_parent(self, task_id: str, *, now: str | None = None) -> dict:
        now_str = self._now(now)
        validate_id(task_id, "task_id")
        parent_id: str | None = None
        with self._acquire_locks([task_id]):
            loaded = self._load_locked(task_id)
            parent_id = loaded["state"].get("parent_task_id") or loaded["spec"].get(
                "parent_task_id"
            )
        target = parent_id if parent_id and parent_id != task_id else task_id
        with self._acquire_task_locks(target):
            loaded = self._load_locked(target)
            if loaded["state"]["child_task_ids"]:
                loaded = self._reconcile_parent_locked(target, loaded, now_str)
            return copy.deepcopy(loaded["state"])

    def mark_notified(self, task_id: str, event_id: str, *, now: str | None = None) -> dict:
        now_str = self._now(now)
        validate_id(task_id, "task_id")
        if not isinstance(event_id, str) or not event_id:
            raise ValidationError("event_id must be a non-empty string")
        result_state: dict | None = None
        with self._acquire_task_locks(task_id):
            loaded = self._load_locked(task_id)
            state = loaded["state"]
            if state["state"] not in TERMINAL_STATES:
                raise InvalidTransition("mark_notified is only allowed in terminal states")
            notification = state.get("notification")
            if notification is None or notification.get("event_id") != event_id:
                raise ValidationError("event_id does not match the task notification")
            if notification.get("pending") is False:
                return copy.deepcopy(state)
            new_state = copy.deepcopy(state)
            new_state["seq"] = state["seq"] + 1
            new_state["notification"] = {**notification, "pending": False}
            payload = {"event_id": event_id}
            self._commit_locked(task_id, loaded, new_state, "NOTIFY_ACK", payload, now_str)
            result_state = new_state
        assert result_state is not None
        return copy.deepcopy(result_state)

    # ------------------------------------------------------------------ public API: reads

    def get_task(self, task_id: str) -> dict:
        validate_id(task_id, "task_id")
        now_str = self._now(None)
        with self._acquire_task_locks(task_id):
            loaded = self._load_locked(task_id)
            loaded = self._reconcile_if_parent_locked(task_id, loaded, now_str)
            return copy.deepcopy(loaded["state"])

    def get_spec(self, task_id: str) -> dict:
        validate_id(task_id, "task_id")
        with self._acquire_locks([task_id]):
            loaded = self._load_locked(task_id)
            return copy.deepcopy(loaded["spec"])

    def list_tasks(self, state: str | None = None) -> list[dict]:
        if state is not None and state not in STATES:
            raise ValidationError(f"unknown state filter: {state}")
        tasks_root = self.root / "tasks"
        if not tasks_root.is_dir():
            return []
        results: list[dict] = []
        for task_dir in sorted(tasks_root.iterdir(), key=lambda p: p.name):
            if not task_dir.is_dir() or not ID_RE.match(task_dir.name):
                continue
            task_state = self.get_task(task_dir.name)
            if state is None or task_state["state"] == state:
                results.append(task_state)
        return results

    def get_history(self, task_id: str) -> list[dict]:
        validate_id(task_id, "task_id")
        with self._acquire_locks([task_id]):
            loaded = self._load_locked(task_id)
            return copy.deepcopy(loaded["records"])

    def _expected_hash_from_history(
        self, records: list[dict], id_key: str, doc_id: str, hash_key: str
    ) -> str | None:
        for record in reversed(records):
            payload = record.get("payload") or {}
            if payload.get(id_key) == doc_id and hash_key in payload:
                return payload[hash_key]
        return None

    def get_artifact(self, task_id: str, artifact_id: str) -> dict:
        validate_id(task_id, "task_id")
        validate_id(artifact_id, "artifact_id")
        with self._acquire_locks([task_id]):
            loaded = self._load_locked(task_id)
            task_dir = self._task_dir(task_id)
            path = self._find_document(task_dir / "artifacts", artifact_id)
            if path is None:
                raise BoardError(f"artifact not found: {task_id}/{artifact_id}")
            raw = path.read_bytes()
            expected = self._expected_hash_from_history(
                loaded["records"], "artifact_id", artifact_id, "artifact_sha256"
            )
            if expected is not None and sha256_hex(raw) != expected:
                raise IntegrityError(f"artifact file hash mismatch for {artifact_id}")
            try:
                obj = json.loads(raw.decode("utf-8"))
            except Exception as exc:
                raise IntegrityError(f"artifact file is not valid JSON: {exc}") from exc
            validate_artifact(obj)
            if obj["artifact_id"] != artifact_id or obj["task_id"] != task_id:
                raise IntegrityError("artifact file identity mismatch")
            return copy.deepcopy(obj)

    def get_verdict(self, task_id: str, verdict_id: str) -> dict:
        validate_id(task_id, "task_id")
        validate_id(verdict_id, "verdict_id")
        with self._acquire_locks([task_id]):
            loaded = self._load_locked(task_id)
            task_dir = self._task_dir(task_id)
            path = self._find_document(task_dir / "verdicts", verdict_id)
            if path is None:
                raise BoardError(f"verdict not found: {task_id}/{verdict_id}")
            raw = path.read_bytes()
            expected = self._expected_hash_from_history(
                loaded["records"], "verdict_id", verdict_id, "verdict_sha256"
            )
            if expected is not None and sha256_hex(raw) != expected:
                raise IntegrityError(f"verdict file hash mismatch for {verdict_id}")
            try:
                obj = json.loads(raw.decode("utf-8"))
            except Exception as exc:
                raise IntegrityError(f"verdict file is not valid JSON: {exc}") from exc
            validate_verdict(obj)
            if obj["verdict_id"] != verdict_id or obj["task_id"] != task_id:
                raise IntegrityError("verdict file identity mismatch")
            return copy.deepcopy(obj)
