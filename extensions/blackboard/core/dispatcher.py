"""Single-coordinator dispatcher for agent-blackboard tasks and parent fan-in."""

from __future__ import annotations

import copy
import io
import os
import shutil
import subprocess
import sys
import tarfile
import tempfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any, Callable

from .brief import format_brief
from .errors import BoardError, ValidationError
from .gate_runner import GateRunner, parse_name_status_z
from .validation import TERMINAL_STATES, canonical_bytes, sha256_hex

MERGE_CONFIG_ARGS = [
    "-c",
    "user.name=agent-blackboard",
    "-c",
    "user.email=agent-blackboard@example.invalid",
    "-c",
    "commit.gpgsign=false",
]


class _FanInAbort(Exception):
    pass


def _run_git(cwd: Path | str, args: list[str]) -> subprocess.CompletedProcess:
    return subprocess.run(["git", "-C", str(cwd), *args], capture_output=True)


class Dispatcher:
    def __init__(
        self,
        board: Any,
        adapter: Any,
        gate_runner: Any = None,
        max_steps: int = 200,
    ) -> None:
        self.board = board
        self.adapter = adapter
        self.gate_runner = gate_runner
        self.max_steps = max_steps

    def _get_gate_runner(self) -> Any:
        if self.gate_runner is not None:
            return self.gate_runner
        return GateRunner(self.board)

    # ------------------------------------------------------------------ notifications

    def _deliver_if_pending(self, task_id: str, state: dict) -> dict:
        if state["state"] not in TERMINAL_STATES:
            return state
        notification = state.get("notification")
        if not isinstance(notification, dict) or not notification.get("pending"):
            return state
        event_id = notification["event_id"]
        brief = format_brief(state["state"], task_id, state.get("blocked_reason"))
        try:
            self.adapter.notify_human(
                event_id, task_id, copy.deepcopy(state), brief
            )
        except Exception as exc:
            print(
                f"agent-blackboard: notification delivery failed for {task_id} "
                f"event {event_id}: {exc}",
                file=sys.stderr,
            )
            return state
        try:
            return self.board.mark_notified(task_id, event_id)
        except Exception as exc:
            print(
                f"agent-blackboard: mark_notified failed for {task_id} "
                f"event {event_id}: {exc}",
                file=sys.stderr,
            )
            return state

    # ------------------------------------------------------------------ developer / verify helpers

    def _developer_runner(self, task_id: str, state: dict, spec: dict) -> dict:
        return self.adapter.spawn_subagent(
            "developer",
            task=task_id,
            state=copy.deepcopy(state),
            attempt_id=state["active_attempt_id"],
            sandbox_dir=None,
            spec=copy.deepcopy(spec),
            artifact=None,
        )

    def _cleanup_sandbox(self, sandbox: Path) -> None:
        try:
            spec_path = sandbox / "spec.json"
            if spec_path.exists():
                os.chmod(spec_path, 0o644)
        except OSError:
            pass
        shutil.rmtree(sandbox, ignore_errors=True)

    def _build_verifier_sandbox(
        self, sandbox: Path, spec: dict, artifact: dict
    ) -> None:
        repo = Path(artifact["workspace"]["repo_root"])
        commit_sha = artifact["workspace"]["commit_sha"]
        base_commit = artifact["workspace"]["base_commit"]
        archive = _run_git(repo, ["archive", "--format=tar", commit_sha])
        if archive.returncode != 0:
            raise RuntimeError(
                "git archive failed: "
                + archive.stderr.decode("utf-8", errors="replace").strip()
            )
        with tarfile.open(fileobj=io.BytesIO(archive.stdout), mode="r:") as tar:
            try:
                tar.extractall(path=str(sandbox), filter="data")
            except TypeError:  # pragma: no cover - older Python
                tar.extractall(path=str(sandbox))
        diff = _run_git(
            repo,
            [
                "-c",
                "core.quotepath=false",
                "diff",
                "--no-color",
                base_commit,
                commit_sha,
            ],
        )
        if diff.returncode != 0:
            raise RuntimeError(
                "git diff failed: "
                + diff.stderr.decode("utf-8", errors="replace").strip()
            )
        (sandbox / "diff.patch").write_bytes(diff.stdout)
        spec_path = sandbox / "spec.json"
        spec_path.write_bytes(canonical_bytes(spec))
        try:
            os.chmod(spec_path, 0o444)
        except OSError:
            pass

    def _run_verify(self, task_id: str, state: dict) -> dict:
        spec = self.board.get_spec(task_id)
        artifact_id = state["active_artifact_id"]
        artifact = self.board.get_artifact(task_id, artifact_id)
        attempt_id = state["active_attempt_id"]
        round_num = state["round"]
        sandbox: Path | None = None
        try:
            try:
                sandbox = Path(tempfile.mkdtemp(prefix="agent-blackboard-verify-"))
                self._build_verifier_sandbox(sandbox, spec, artifact)
            except Exception as exc:
                return self.board.escalate(
                    task_id, f"verifier sandbox setup failed: {exc}"
                )
            verifier_artifact = copy.deepcopy(artifact)
            verifier_artifact.pop("summary", None)
            try:
                result = self.adapter.spawn_subagent(
                    "verifier",
                    task=task_id,
                    state=copy.deepcopy(state),
                    attempt_id=attempt_id,
                    sandbox_dir=str(sandbox),
                    spec=copy.deepcopy(spec),
                    artifact=verifier_artifact,
                )
            except Exception as exc:
                return self.board.escalate(
                    task_id, f"verifier subagent failed: {exc}"
                )
            try:
                if not isinstance(result, dict):
                    raise ValidationError(
                        "verifier must return a JSON object verdict"
                    )
                verdict = copy.deepcopy(result)
                envelope = {
                    "stage": "verify",
                    "produced_by": "independent_subagent",
                    "task_id": task_id,
                    "artifact_id": artifact_id,
                    "attempt_id": attempt_id,
                    "round": round_num,
                }
                for key, expected in envelope.items():
                    if key not in verdict:
                        verdict[key] = expected
                    elif verdict[key] != expected:
                        raise ValidationError(
                            f"verifier verdict {key} does not match coordinator envelope"
                        )
                return self.board.record_verdict(task_id, verdict)
            except Exception as exc:
                return self.board.escalate(
                    task_id, f"verifier verdict invalid: {exc}"
                )
        finally:
            if sandbox is not None:
                self._cleanup_sandbox(sandbox)

    # ------------------------------------------------------------------ core loop

    def _drive(self, task_id: str, developer_runner: Callable[[str, dict, dict], dict]) -> dict:
        state = self.board.get_task(task_id)
        steps = 0
        while True:
            if self.board.is_task_cancelled(task_id):
                return state
            steps += 1
            if steps > self.max_steps:
                raise BoardError(f"max_steps exceeded while driving {task_id}")
            current = state["state"]
            if current not in TERMINAL_STATES and self.board.is_task_cancelled(task_id):
                return self.board.get_task(task_id)
            if current == "SPEC_READY":
                state = self.board.dispatch(task_id)
                continue
            if current == "IN_PROGRESS":
                spec = self.board.get_spec(task_id)
                artifact = developer_runner(task_id, state, spec)
                if artifact is None:
                    state = self.board.get_task(task_id)
                    if state["state"] in TERMINAL_STATES:
                        return self._deliver_if_pending(task_id, state)
                    continue
                state = self.board.submit_artifact(task_id, artifact)
                continue
            if current == "GATE_CHECKING":
                state = self._get_gate_runner().run(task_id)
                continue
            if current == "VERIFYING":
                state = self._run_verify(task_id, state)
                continue
            if current in TERMINAL_STATES:
                return self._deliver_if_pending(task_id, state)
            raise BoardError(f"unknown task state: {current}")

    # ------------------------------------------------------------------ fan-in merge

    def _fanin_merge(self, parent_id: str, state: dict, spec: dict) -> dict | None:
        repo_root = spec["workspace"]["repo_root"]
        base_commit = spec["workspace"]["base_commit"]
        round_num = state["round"]
        children = list(spec.get("child_task_ids") or state.get("child_task_ids") or [])
        if not children:
            self.board.escalate(parent_id, "fan-in merge requires child tasks")
            return None

        child_commits: list[tuple[str, str]] = []
        for child_id in children:
            child_state = self.board.get_task(child_id)
            if child_state["state"] != "DONE":
                self.board.escalate(
                    parent_id,
                    f"fan-in requires child {child_id} DONE, got {child_state['state']}",
                )
                return None
            child_spec = self.board.get_spec(child_id)
            child_ws = child_spec["workspace"]
            if (
                os.path.abspath(child_ws["repo_root"]) != os.path.abspath(repo_root)
                or child_ws["base_commit"] != base_commit
            ):
                self.board.escalate(
                    parent_id,
                    f"fan-in requires shared repo_root/base_commit; child {child_id} differs",
                )
                return None
            artifact_id = child_state.get("active_artifact_id")
            if not artifact_id:
                self.board.escalate(
                    parent_id, f"fan-in child {child_id} has no active artifact"
                )
                return None
            child_artifact = self.board.get_artifact(child_id, artifact_id)
            child_art_ws = child_artifact["workspace"]
            if (
                os.path.abspath(child_art_ws["repo_root"]) != os.path.abspath(repo_root)
                or child_art_ws["base_commit"] != base_commit
            ):
                self.board.escalate(
                    parent_id,
                    f"fan-in child {child_id} artifact workspace differs from parent",
                )
                return None
            child_commits.append((child_id, child_art_ws["commit_sha"]))

        key_hash = sha256_hex(f"{parent_id}|r{round_num}")[:16]
        branch = f"blackboard-fanin-{key_hash}"
        artifact_id = f"fanin-{key_hash}"
        repo_path = Path(repo_root)
        repo_hash = sha256_hex(os.path.abspath(repo_root))[:8]
        worktree_base = Path(tempfile.gettempdir()) / "agent-blackboard-fanin"
        worktree_path = worktree_base / f"{repo_hash}-{key_hash}"

        # Deterministic stale recovery.
        worktree_base.mkdir(parents=True, exist_ok=True)
        _run_git(repo_path, ["worktree", "remove", "--force", str(worktree_path)])
        if worktree_path.exists():
            shutil.rmtree(worktree_path, ignore_errors=True)
        _run_git(repo_path, ["worktree", "prune"])
        _run_git(repo_path, ["branch", "-D", branch])

        failure_reason: str | None = None
        artifact: dict | None = None
        try:
            add = _run_git(
                repo_path,
                ["worktree", "add", "--detach", str(worktree_path), base_commit],
            )
            if add.returncode != 0:
                raise RuntimeError(
                    "git worktree add failed: "
                    + add.stderr.decode("utf-8", errors="replace").strip()
                )
            checkout = _run_git(worktree_path, ["checkout", "-B", branch])
            if checkout.returncode != 0:
                raise RuntimeError(
                    "git checkout -B failed: "
                    + checkout.stderr.decode("utf-8", errors="replace").strip()
                )
            for child_id, commit_sha in child_commits:
                merge = _run_git(
                    worktree_path,
                    [
                        *MERGE_CONFIG_ARGS,
                        "merge",
                        "--no-ff",
                        "--no-edit",
                        commit_sha,
                    ],
                )
                if merge.returncode != 0:
                    _run_git(worktree_path, ["merge", "--abort"])
                    detail = " ".join(
                        merge.stderr.decode("utf-8", errors="replace").split()
                    ) or " ".join(
                        merge.stdout.decode("utf-8", errors="replace").split()
                    )
                    detail = detail[:800]
                    if "conflict" in detail.lower():
                        failure_reason = (
                            f"fan-in merge conflict: child {child_id} merge failed: {detail}"
                        )
                    else:
                        failure_reason = (
                            f"fan-in merge failed for child {child_id}: {detail}"
                        )
                    raise _FanInAbort()
            head = _run_git(worktree_path, ["rev-parse", "HEAD"])
            if head.returncode != 0:
                raise RuntimeError(
                    "git rev-parse HEAD failed: "
                    + head.stderr.decode("utf-8", errors="replace").strip()
                )
            commit_sha = head.stdout.decode("utf-8").strip()
            if commit_sha == base_commit:
                raise RuntimeError("fan-in merge did not produce a new commit")
            diff = _run_git(
                worktree_path,
                [
                    "-c",
                    "core.quotepath=false",
                    "diff",
                    "--name-status",
                    "-z",
                    "--find-renames",
                    base_commit,
                    commit_sha,
                ],
            )
            if diff.returncode != 0:
                raise RuntimeError(
                    "git diff failed: "
                    + diff.stderr.decode("utf-8", errors="replace").strip()
                )
            try:
                changes = parse_name_status_z(diff.stdout)
            except ValueError as exc:
                raise RuntimeError(f"cannot parse fan-in diff: {exc}") from exc
            changed_files: list[dict] = []
            for path, change_type, old_path in changes:
                entry: dict[str, Any] = {"path": path, "change_type": change_type}
                if change_type == "renamed":
                    entry["old_path"] = old_path
                changed_files.append(entry)
            artifact = {
                "schema_version": "1.0.0",
                "artifact_id": artifact_id,
                "task_id": parent_id,
                "round": round_num,
                "producer": "fanin-merger",
                "workspace": {
                    "repo_root": repo_root,
                    "base_commit": base_commit,
                    "branch": branch,
                    "commit_sha": commit_sha,
                },
                "changed_files": changed_files,
                "summary": f"fan-in aggregate of {len(children)} child tasks",
                "artifacts": [],
                "created_at": self.board.now(),
            }
        except _FanInAbort:
            pass
        except Exception as exc:
            failure_reason = f"fan-in merge failed: {exc}"
        finally:
            _run_git(
                repo_path, ["worktree", "remove", "--force", str(worktree_path)]
            )
            if worktree_path.exists():
                shutil.rmtree(worktree_path, ignore_errors=True)
            _run_git(repo_path, ["worktree", "prune"])

        if failure_reason is not None:
            self.board.escalate(parent_id, failure_reason[:4000])
            return None
        return artifact

    # ------------------------------------------------------------------ parent run

    def _run_parent(self, parent_id: str) -> dict:
        state = self.board.get_task(parent_id)
        if state["state"] == "SPEC_READY":
            state = self.board.dispatch(parent_id)
        if state["state"] in TERMINAL_STATES:
            return self._deliver_if_pending(parent_id, state)
        if state["state"] == "IN_PROGRESS":
            spec = self.board.get_spec(parent_id)
            child_ids = list(state["child_task_ids"] or spec.get("child_task_ids") or [])
            to_run: list[str] = []
            for child_id in child_ids:
                child_state = self.board.get_task(child_id)
                if child_state["state"] == "DONE":
                    self._deliver_if_pending(child_id, child_state)
                    continue
                if child_state["state"] == "BLOCKED_FOR_HUMAN":
                    self.board.reconcile_parent(child_id)
                    self._deliver_if_pending(
                        child_id, self.board.get_task(child_id)
                    )
                    continue
                to_run.append(child_id)
            if to_run:
                with ThreadPoolExecutor(max_workers=len(to_run)) as pool:
                    futures = {
                        pool.submit(self._drive, child_id, self._developer_runner): child_id
                        for child_id in to_run
                    }
                    first_error: Exception | None = None
                    for future in futures:
                        try:
                            future.result()
                        except Exception as exc:  # pragma: no cover - propagated below
                            if first_error is None:
                                first_error = exc
                    if first_error is not None:
                        raise first_error
            state = self.board.get_task(parent_id)
            if state["state"] in TERMINAL_STATES:
                return self._deliver_if_pending(parent_id, state)
            children_states = [self.board.get_task(child_id) for child_id in child_ids]
            blocked_children = [
                child_state
                for child_state in children_states
                if child_state["state"] == "BLOCKED_FOR_HUMAN"
            ]
            if blocked_children or state["state"] == "BLOCKED_FOR_HUMAN":
                for child_state in blocked_children:
                    self.board.reconcile_parent(child_state["task_id"])
                state = self.board.get_task(parent_id)
                return self._deliver_if_pending(parent_id, state)
            if any(child_state["state"] != "DONE" for child_state in children_states):
                raise BoardError(f"parent {parent_id} children did not all finish DONE")
        return self._drive(parent_id, self._fanin_merge)

    def run(self, task_id: str) -> dict:
        state = self.board.get_task(task_id)
        if state["child_task_ids"]:
            return self._run_parent(task_id)
        return self._drive(task_id, self._developer_runner)
