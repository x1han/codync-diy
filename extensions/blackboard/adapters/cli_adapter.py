"""Generic CLI adapter: JSON on stdin, JSON on stdout, notification outbox."""

from __future__ import annotations

import datetime as _dt
import json
import os
import secrets
import signal
import subprocess
import threading
import time
from pathlib import Path
from typing import Any

from .base import BaseAdapter, as_command_list

try:  # POSIX
    import fcntl  # type: ignore
except ImportError:  # pragma: no cover - Windows fallback
    fcntl = None

PROCESS_TOKEN_ENV = "AGENT_BLACKBOARD_PROCESS_TOKEN"

_THREAD_LOCKS: dict[str, threading.Lock] = {}
_THREAD_LOCKS_GUARD = threading.Lock()


def _thread_lock_for(path: Path) -> threading.Lock:
    key = str(path.resolve())
    with _THREAD_LOCKS_GUARD:
        lock = _THREAD_LOCKS.get(key)
        if lock is None:
            lock = threading.Lock()
            _THREAD_LOCKS[key] = lock
        return lock


def _utc_now() -> str:
    return _dt.datetime.now(_dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _process_start_time(pid: int) -> int | None:
    try:
        from core.task_control import process_start_time  # type: ignore

        return process_start_time(pid)
    except Exception:
        try:
            from ..core.task_control import process_start_time  # type: ignore

            return process_start_time(pid)
        except Exception:
            return None


class CLIAdapter(BaseAdapter):
    def __init__(
        self,
        developer_cmd: Any = None,
        verifier_cmd: Any = None,
        notify_cmd: Any = None,
        fan_in_cmd: Any = None,
        env: dict[str, str] | None = None,
        timeout: float = 600,
        outbox_path: str | os.PathLike | None = None,
        decision_cmd: Any = None,
        lens_cmd: Any = None,
        process_tracker: Any = None,
    ) -> None:
        self.developer_cmd = developer_cmd
        self.verifier_cmd = verifier_cmd
        self.lens_cmd = lens_cmd
        self.notify_cmd = notify_cmd
        self.fan_in_cmd = fan_in_cmd
        self.decision_cmd = decision_cmd
        self.env = dict(env or {})
        self.timeout = timeout
        self.process_tracker = process_tracker
        self.outbox_path = (
            Path(outbox_path).expanduser()
            if outbox_path is not None
            else Path.home() / ".agent-blackboard" / "outbox" / "notifications.jsonl"
        )
        self.ledger_path = self.outbox_path.parent / (
            self.outbox_path.stem + ".ledger.jsonl"
        )

    # ------------------------------------------------------------------ durable dedupe

    def _acquire_file_lock(self, fd: int, marker: Path) -> None:
        if fcntl is not None:
            fcntl.flock(fd, fcntl.LOCK_EX)
            return
        deadline = time.monotonic() + self.timeout
        while True:  # pragma: no cover - Windows best-effort
            try:
                marker_fd = os.open(
                    str(marker), os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o666
                )
                os.close(marker_fd)
                return
            except FileExistsError:
                if time.monotonic() >= deadline:
                    raise TimeoutError("timed out waiting for outbox lock")
                time.sleep(0.01)

    def _release_file_lock(self, fd: int, marker: Path) -> None:
        if fcntl is not None:
            fcntl.flock(fd, fcntl.LOCK_UN)
        else:  # pragma: no cover - Windows best-effort
            try:
                os.unlink(str(marker))
            except OSError:
                pass

    @staticmethod
    def _read_existing_event_ids(fd: int) -> set[str]:
        os.lseek(fd, 0, os.SEEK_SET)
        chunks: list[bytes] = []
        while True:
            chunk = os.read(fd, 65536)
            if not chunk:
                break
            chunks.append(chunk)
        seen: set[str] = set()
        for line in b"".join(chunks).splitlines():
            if not line.strip():
                continue
            try:
                obj = json.loads(line.decode("utf-8"))
            except Exception:
                continue
            if isinstance(obj, dict) and isinstance(obj.get("event_id"), str):
                seen.add(obj["event_id"])
        return seen

    @staticmethod
    def _write_all(fd: int, data: bytes) -> None:
        view = memoryview(data)
        while view:
            written = os.write(fd, view)
            view = view[written:]
        os.fsync(fd)

    def _append_ledger_row_locked(self, fd: int, event_id: str) -> None:
        row = {"event_id": event_id, "at": _utc_now()}
        data = (
            json.dumps(
                row,
                ensure_ascii=False,
                sort_keys=True,
                separators=(",", ":"),
            )
            + "\n"
        ).encode("utf-8")
        os.lseek(fd, 0, os.SEEK_END)
        self._write_all(fd, data)

    def _record_ledger_once(self, path: Path, event_id: str) -> bool:
        with _thread_lock_for(path):
            path.parent.mkdir(parents=True, exist_ok=True)
            fd = os.open(str(path), os.O_RDWR | os.O_CREAT, 0o666)
            marker = Path(str(path) + ".lock")
            try:
                self._acquire_file_lock(fd, marker)
                try:
                    if event_id in self._read_existing_event_ids(fd):
                        return False
                    self._append_ledger_row_locked(fd, event_id)
                    return True
                finally:
                    self._release_file_lock(fd, marker)
            finally:
                os.close(fd)

    def _notify_command_once(
        self, event_id: str, command: Any, payload: dict
    ) -> bool:
        path = self.ledger_path
        with _thread_lock_for(path):
            path.parent.mkdir(parents=True, exist_ok=True)
            fd = os.open(str(path), os.O_RDWR | os.O_CREAT, 0o666)
            marker = Path(str(path) + ".lock")
            try:
                self._acquire_file_lock(fd, marker)
                try:
                    if event_id in self._read_existing_event_ids(fd):
                        return False
                    self._run_notify_command(command, payload)
                    self._append_ledger_row_locked(fd, event_id)
                    return True
                finally:
                    self._release_file_lock(fd, marker)
            finally:
                os.close(fd)

    def _append_outbox_once(self, event_id: str, payload: dict) -> bool:
        outbox = self.outbox_path
        with _thread_lock_for(outbox):
            outbox.parent.mkdir(parents=True, exist_ok=True)
            fd = os.open(str(outbox), os.O_RDWR | os.O_CREAT, 0o666)
            marker = Path(str(outbox) + ".lock")
            try:
                self._acquire_file_lock(fd, marker)
                try:
                    if event_id in self._read_existing_event_ids(fd):
                        return False
                    line = (
                        json.dumps(
                            payload,
                            ensure_ascii=False,
                            sort_keys=True,
                            separators=(",", ":"),
                        )
                        + "\n"
                    )
                    data = line.encode("utf-8")
                    os.lseek(fd, 0, os.SEEK_END)
                    self._write_all(fd, data)
                    return True
                finally:
                    self._release_file_lock(fd, marker)
            finally:
                os.close(fd)

    # ------------------------------------------------------------------ command execution

    def _kill_process_tree(self, proc: subprocess.Popen, pgid: int | None) -> None:
        signaled = False
        if (
            os.name == "posix"
            and isinstance(pgid, int)
            and pgid > 1
            and (not hasattr(os, "getpgrp") or pgid != os.getpgrp())
        ):
            try:
                os.killpg(pgid, signal.SIGKILL)
                signaled = True
            except OSError:
                signaled = False
        if not signaled:
            try:
                proc.kill()
            except OSError:
                pass

    def _run_json_command(self, command: Any, payload: dict, cwd: str | None = None) -> Any:
        argv = as_command_list(command)
        env = os.environ.copy()
        env.update({str(k): str(v) for k, v in self.env.items()})
        stdin_text = json.dumps(payload, ensure_ascii=False)
        if self.process_tracker is None:
            try:
                result = subprocess.run(
                    argv,
                    input=stdin_text,
                    text=True,
                    capture_output=True,
                    cwd=cwd,
                    env=env,
                    timeout=self.timeout,
                )
            except subprocess.TimeoutExpired as exc:
                raise RuntimeError(
                    f"command timed out after {self.timeout}s: {argv!r}"
                ) from exc
            except OSError as exc:
                raise RuntimeError(f"failed to run command {argv!r}: {exc}") from exc
            if result.returncode != 0:
                raise RuntimeError(
                    f"command failed with exit code {result.returncode}: "
                    f"{result.stderr.strip()}"
                )
            stdout = result.stdout.strip()
            if not stdout:
                raise RuntimeError("command produced no JSON on stdout")
            try:
                parsed = json.loads(stdout)
            except json.JSONDecodeError as exc:
                raise RuntimeError(f"command stdout is not valid JSON: {exc}") from exc
            if not isinstance(parsed, dict):
                raise RuntimeError("command stdout JSON must be an object")
            return parsed

        token = secrets.token_hex(16)
        env[PROCESS_TOKEN_ENV] = token
        popen_kwargs: dict[str, Any] = {
            "stdin": subprocess.PIPE,
            "stdout": subprocess.PIPE,
            "stderr": subprocess.PIPE,
            "text": True,
            "cwd": cwd,
            "env": env,
        }
        if os.name == "posix":
            popen_kwargs["start_new_session"] = True
        try:
            proc = subprocess.Popen(argv, **popen_kwargs)
        except OSError as exc:
            raise RuntimeError(f"failed to run command {argv!r}: {exc}") from exc
        pid = proc.pid
        pgid: int | None = None
        if hasattr(os, "getpgid"):
            try:
                pgid = os.getpgid(pid)
            except OSError:
                pgid = None
        if pgid is None and os.name == "posix":
            pgid = pid
        start_time = _process_start_time(pid)
        task_id = payload.get("task_id") if isinstance(payload, dict) else None
        tracker = self.process_tracker
        registered = False
        try:
            if isinstance(task_id, str) and task_id and hasattr(tracker, "register_process"):
                try:
                    tracker.register_process(
                        task_id,
                        pid,
                        pgid=pgid,
                        start_time=start_time,
                        token=token,
                    )
                except Exception:
                    self._kill_process_tree(proc, pgid)
                    try:
                        proc.communicate(timeout=2)
                    except Exception:
                        pass
                    raise
                registered = True
            try:
                stdout, stderr = proc.communicate(input=stdin_text, timeout=self.timeout)
            except subprocess.TimeoutExpired as exc:
                self._kill_process_tree(proc, pgid)
                try:
                    proc.communicate(timeout=2)
                except Exception:
                    pass
                raise RuntimeError(
                    f"command timed out after {self.timeout}s: {argv!r}"
                ) from exc
            except OSError as exc:
                self._kill_process_tree(proc, pgid)
                raise RuntimeError(f"failed to run command {argv!r}: {exc}") from exc
        finally:
            if registered:
                try:
                    tracker.unregister_process(task_id, pid)
                except Exception:
                    pass
        if proc.returncode != 0:
            raise RuntimeError(
                f"command failed with exit code {proc.returncode}: "
                f"{(stderr or '').strip()}"
            )
        stdout = (stdout or "").strip()
        if not stdout:
            raise RuntimeError("command produced no JSON on stdout")
        try:
            parsed = json.loads(stdout)
        except json.JSONDecodeError as exc:
            raise RuntimeError(f"command stdout is not valid JSON: {exc}") from exc
        if not isinstance(parsed, dict):
            raise RuntimeError("command stdout JSON must be an object")
        return parsed

    def _run_notify_command(self, command: Any, payload: dict) -> None:
        argv = as_command_list(command)
        env = os.environ.copy()
        env.update({str(k): str(v) for k, v in self.env.items()})
        stdin_text = json.dumps(payload, ensure_ascii=False)
        if self.process_tracker is None:
            try:
                result = subprocess.run(
                    argv,
                    input=stdin_text,
                    text=True,
                    capture_output=True,
                    env=env,
                    timeout=self.timeout,
                )
            except subprocess.TimeoutExpired as exc:
                raise RuntimeError(
                    f"notify command timed out after {self.timeout}s: {argv!r}"
                ) from exc
            except OSError as exc:
                raise RuntimeError(
                    f"failed to run notify command {argv!r}: {exc}"
                ) from exc
            if result.returncode != 0:
                raise RuntimeError(
                    f"notify command failed with exit code {result.returncode}: "
                    f"{result.stderr.strip()}"
                )
            return

        token = secrets.token_hex(16)
        env[PROCESS_TOKEN_ENV] = token
        popen_kwargs: dict[str, Any] = {
            "stdin": subprocess.PIPE,
            "stdout": subprocess.PIPE,
            "stderr": subprocess.PIPE,
            "text": True,
            "env": env,
        }
        if os.name == "posix":
            popen_kwargs["start_new_session"] = True
        try:
            proc = subprocess.Popen(argv, **popen_kwargs)
        except OSError as exc:
            raise RuntimeError(
                f"failed to run notify command {argv!r}: {exc}"
            ) from exc
        pid = proc.pid
        pgid: int | None = None
        if hasattr(os, "getpgid"):
            try:
                pgid = os.getpgid(pid)
            except OSError:
                pgid = None
        if pgid is None and os.name == "posix":
            pgid = pid
        start_time = _process_start_time(pid)
        task_id = payload.get("task_id") if isinstance(payload, dict) else None
        tracker = self.process_tracker
        registered = False
        try:
            if isinstance(task_id, str) and task_id and hasattr(tracker, "register_process"):
                try:
                    tracker.register_process(
                        task_id,
                        pid,
                        pgid=pgid,
                        start_time=start_time,
                        token=token,
                    )
                except Exception:
                    self._kill_process_tree(proc, pgid)
                    try:
                        proc.communicate(timeout=2)
                    except Exception:
                        pass
                    raise
                registered = True
            try:
                stdout, stderr = proc.communicate(
                    input=stdin_text, timeout=self.timeout
                )
            except subprocess.TimeoutExpired as exc:
                self._kill_process_tree(proc, pgid)
                try:
                    proc.communicate(timeout=2)
                except Exception:
                    pass
                raise RuntimeError(
                    f"notify command timed out after {self.timeout}s: {argv!r}"
                ) from exc
            except OSError as exc:
                self._kill_process_tree(proc, pgid)
                raise RuntimeError(
                    f"failed to run notify command {argv!r}: {exc}"
                ) from exc
        finally:
            if registered:
                try:
                    tracker.unregister_process(task_id, pid)
                except Exception:
                    pass
        if proc.returncode != 0:
            raise RuntimeError(
                f"notify command failed with exit code {proc.returncode}: "
                f"{(stderr or '').strip()}"
            )

    def spawn_subagent(
        self,
        role: str,
        *,
        task: Any,
        state: dict,
        attempt_id: str,
        sandbox_dir: str | None = None,
        spec: dict | None = None,
        artifact: dict | None = None,
    ) -> dict:
        if role == "developer":
            command = self.developer_cmd
        elif role == "verifier":
            command = self.verifier_cmd
        elif role == "lens":
            command = self.lens_cmd
        elif role == "fan-in":
            command = self.fan_in_cmd
        else:
            raise NotImplementedError(f"unsupported subagent role: {role}")
        if command is None:
            raise NotImplementedError(f"no command configured for role {role}")

        task_id = task if isinstance(task, str) else (
            task.get("task_id") if isinstance(task, dict) else None
        )
        artifact_payload: Any = artifact
        if role in ("verifier", "lens") and isinstance(artifact, dict):
            artifact_payload = {
                key: value for key, value in artifact.items() if key != "summary"
            }
        payload = {
            "role": role,
            "task": task,
            "task_id": task_id,
            "state": state,
            "attempt_id": attempt_id,
            "sandbox_dir": str(sandbox_dir) if sandbox_dir is not None else None,
            "spec": spec,
            "artifact": artifact_payload,
        }
        cwd: str | None = None
        if role in ("verifier", "lens") and sandbox_dir is not None:
            cwd = str(sandbox_dir)
        elif isinstance(spec, dict):
            workspace = spec.get("workspace")
            if isinstance(workspace, dict) and workspace.get("repo_root"):
                cwd = str(workspace["repo_root"])
        return self._run_json_command(command, payload, cwd=cwd)

    def notify_human(self, event_id: str, task_id: str, state: dict, brief: str) -> None:
        payload = {
            "event_id": event_id,
            "task_id": task_id,
            "state": state,
            "brief": brief,
        }
        if self.notify_cmd is not None:
            self._notify_command_once(event_id, self.notify_cmd, payload)
            return None
        self._append_outbox_once(event_id, payload)
        return None

    def ask_decision(self, *args: Any, **kwargs: Any) -> Any:
        if self.decision_cmd is None:
            raise NotImplementedError("ask_decision is not configured")
        payload = {"args": list(args), **kwargs}
        return self._run_json_command(self.decision_cmd, payload, cwd=None)
