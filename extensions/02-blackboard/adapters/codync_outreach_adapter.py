"""Optional human-notification adapter with a local at-most-once ledger.

This adapter shares no source code with codync-outreach and never writes
codync-outreach state. It only *optionally* calls an injected callable/command
(the L4/L5 transport) and keeps its own JSONL ledger under the board's outbox.
"""

from __future__ import annotations

import datetime as _dt
import json
import os
import subprocess
import threading
import time
from pathlib import Path
from typing import Any, Callable

from .base import BaseAdapter, DeliveryUncertain, as_command_list

try:  # POSIX
    import fcntl  # type: ignore
except ImportError:  # pragma: no cover - Windows fallback
    fcntl = None

try:  # Windows best-effort fallback
    import msvcrt  # type: ignore
except ImportError:  # pragma: no cover - POSIX
    msvcrt = None


_LEDGER_THREAD_LOCKS: dict[str, threading.Lock] = {}
_LEDGER_THREAD_LOCKS_GUARD = threading.Lock()


def _thread_lock_for(path: Path) -> threading.Lock:
    key = str(path.resolve())
    with _LEDGER_THREAD_LOCKS_GUARD:
        lock = _LEDGER_THREAD_LOCKS.get(key)
        if lock is None:
            lock = threading.Lock()
            _LEDGER_THREAD_LOCKS[key] = lock
        return lock


class CodyncOutreachAdapter(BaseAdapter):
    def __init__(
        self,
        send_brief: Callable[[dict], Any] | None = None,
        command: Any = None,
        delegate: BaseAdapter | None = None,
        ledger_path: str | os.PathLike | None = None,
        timeout: float = 30,
    ) -> None:
        self.send_brief = send_brief
        self.command = command
        self.delegate = delegate
        self.timeout = timeout
        self.ledger_path = (
            Path(ledger_path).expanduser()
            if ledger_path is not None
            else Path.home() / ".agent-blackboard" / "outbox" / "outreach-ledger.jsonl"
        )

    def _now(self) -> str:
        return _dt.datetime.now(_dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

    def _record_event_once(self, event_id: str) -> bool:
        """Atomically check ledger; append+fsync if absent. True means proceed."""
        with _thread_lock_for(self.ledger_path):
            return self._record_event_once_locked(event_id)

    def _record_event_once_locked(self, event_id: str) -> bool:
        self.ledger_path.parent.mkdir(parents=True, exist_ok=True)
        lock_path = self.ledger_path
        fd = os.open(str(lock_path), os.O_RDWR | os.O_CREAT, 0o666)
        try:
            if fcntl is not None:
                fcntl.flock(fd, fcntl.LOCK_EX)
            else:  # pragma: no cover - Windows best-effort spin lock via marker
                marker = Path(str(lock_path) + ".lock")
                deadline = time.monotonic() + self.timeout
                while True:
                    try:
                        marker_fd = os.open(
                            str(marker), os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o666
                        )
                        os.close(marker_fd)
                        break
                    except FileExistsError:
                        if time.monotonic() >= deadline:
                            raise TimeoutError("timed out waiting for ledger lock")
                        time.sleep(0.01)
            try:
                os.lseek(fd, 0, os.SEEK_SET)
                chunks: list[bytes] = []
                while True:
                    chunk = os.read(fd, 65536)
                    if not chunk:
                        break
                    chunks.append(chunk)
                raw = b"".join(chunks)
                seen: set[str] = set()
                for line in raw.splitlines():
                    if not line.strip():
                        continue
                    try:
                        obj = json.loads(line.decode("utf-8"))
                    except Exception:
                        continue
                    if isinstance(obj, dict) and isinstance(obj.get("event_id"), str):
                        seen.add(obj["event_id"])
                if event_id in seen:
                    return False
                row = {"event_id": event_id, "at": self._now()}
                line = (
                    json.dumps(
                        row,
                        ensure_ascii=False,
                        sort_keys=True,
                        separators=(",", ":"),
                    )
                    + "\n"
                ).encode("utf-8")
                os.lseek(fd, 0, os.SEEK_END)
                os.write(fd, line)
                os.fsync(fd)
                return True
            finally:
                if fcntl is not None:
                    fcntl.flock(fd, fcntl.LOCK_UN)
                else:  # pragma: no cover
                    try:
                        os.unlink(str(lock_path) + ".lock")
                    except OSError:
                        pass
        finally:
            os.close(fd)

    def notify_human(self, event_id: str, task_id: str, state: dict, brief: str) -> None:
        should_send = self._record_event_once(event_id)
        if not should_send:
            # Already recorded in the ledger: at-most-once means skip transport.
            return None
        payload = {
            "event_id": event_id,
            "task_id": task_id,
            "state": state,
            "brief": brief,
        }
        try:
            if self.send_brief is not None:
                self.send_brief(payload)
            elif self.command is not None:
                argv = as_command_list(self.command)
                result = subprocess.run(
                    argv,
                    input=json.dumps(payload, ensure_ascii=False),
                    text=True,
                    capture_output=True,
                    timeout=self.timeout,
                    env=os.environ.copy(),
                )
                if result.returncode != 0:
                    raise RuntimeError(
                        f"outreach command failed with exit code {result.returncode}: "
                        f"{result.stderr.strip()}"
                    )
            else:
                raise RuntimeError("no outreach transport configured")
        except Exception as exc:
            raise DeliveryUncertain(
                f"brief delivery uncertain for event {event_id}: {exc}"
            ) from exc
        return None

    def spawn_subagent(self, role: str, **kwargs: Any) -> dict:
        if self.delegate is None:
            raise NotImplementedError("CodyncOutreachAdapter has no delegate adapter")
        return self.delegate.spawn_subagent(role, **kwargs)

    def ask_decision(self, *args: Any, **kwargs: Any) -> Any:
        if self.delegate is None:
            raise NotImplementedError("CodyncOutreachAdapter has no delegate adapter")
        if not hasattr(self.delegate, "ask_decision"):
            raise NotImplementedError("delegate does not implement ask_decision")
        return self.delegate.ask_decision(*args, **kwargs)
