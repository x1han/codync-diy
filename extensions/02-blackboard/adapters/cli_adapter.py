"""Generic CLI adapter: JSON on stdin, JSON on stdout, notification outbox."""

from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path
from typing import Any

from .base import BaseAdapter, as_command_list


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
    ) -> None:
        self.developer_cmd = developer_cmd
        self.verifier_cmd = verifier_cmd
        self.notify_cmd = notify_cmd
        self.fan_in_cmd = fan_in_cmd
        self.decision_cmd = decision_cmd
        self.env = dict(env or {})
        self.timeout = timeout
        self.outbox_path = (
            Path(outbox_path).expanduser()
            if outbox_path is not None
            else Path.home() / ".agent-blackboard" / "outbox" / "notifications.jsonl"
        )

    def _run_json_command(self, command: Any, payload: dict, cwd: str | None = None) -> Any:
        argv = as_command_list(command)
        env = os.environ.copy()
        env.update({str(k): str(v) for k, v in self.env.items()})
        stdin_text = json.dumps(payload, ensure_ascii=False)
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

    def _run_notify_command(self, command: Any, payload: dict) -> None:
        argv = as_command_list(command)
        env = os.environ.copy()
        env.update({str(k): str(v) for k, v in self.env.items()})
        stdin_text = json.dumps(payload, ensure_ascii=False)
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
            raise RuntimeError(f"failed to run notify command {argv!r}: {exc}") from exc
        if result.returncode != 0:
            raise RuntimeError(
                f"notify command failed with exit code {result.returncode}: "
                f"{result.stderr.strip()}"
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
        if role == "verifier" and isinstance(artifact, dict):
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
        if role == "verifier" and sandbox_dir is not None:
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
            self._run_notify_command(self.notify_cmd, payload)
            return
        outbox = self.outbox_path
        outbox.parent.mkdir(parents=True, exist_ok=True)
        line = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")) + "\n"
        data = line.encode("utf-8")
        fd = os.open(str(outbox), os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o666)
        try:
            view = memoryview(data)
            while view:
                written = os.write(fd, view)
                view = view[written:]
            os.fsync(fd)
        finally:
            os.close(fd)

    def ask_decision(self, *args: Any, **kwargs: Any) -> Any:
        if self.decision_cmd is None:
            raise NotImplementedError("ask_decision is not configured")
        payload = {"args": list(args), **kwargs}
        return self._run_json_command(self.decision_cmd, payload, cwd=None)
