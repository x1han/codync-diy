"""Deterministic mechanical gate runner for agent-blackboard."""

from __future__ import annotations

import io
import os
import shutil
import signal
import subprocess
import tarfile
import tempfile
import time
from pathlib import Path
from typing import Any, Callable

from .errors import InvalidTransition, ValidationError
from .validation import (
    EXIT_RESULT_MAP,
    glob_match,
    sha256_hex,
    validate_glob_pattern,
    validate_timestamp,
)

GIT_STATUS_MAP = {
    "A": "added",
    "M": "modified",
    "D": "deleted",
    "T": "modified",
}


class _SyntheticGate(Exception):
    def __init__(self, exit_code: int, reason: str) -> None:
        super().__init__(reason)
        self.exit_code = exit_code
        self.reason = reason


def parse_name_status_z(data: bytes) -> list[tuple[str, str, str | None]]:
    """Parse `git diff --name-status -z --find-renames` output into tuples."""
    if data == b"":
        return []
    tokens = data.split(b"\0")
    if tokens and tokens[-1] == b"":
        tokens = tokens[:-1]
    result: list[tuple[str, str, str | None]] = []
    i = 0
    while i < len(tokens):
        status = tokens[i].decode("utf-8")
        i += 1
        if not status:
            raise ValueError("empty git status token")
        code = status[0]
        if code in ("R", "C"):
            if i + 1 >= len(tokens):
                raise ValueError("truncated rename/copy record in git diff")
            old_path = tokens[i].decode("utf-8")
            new_path = tokens[i + 1].decode("utf-8")
            i += 2
            if code == "C":
                raise ValueError("copy records are not supported")
            result.append((new_path, "renamed", old_path))
        else:
            if i >= len(tokens):
                raise ValueError("truncated record in git diff")
            path = tokens[i].decode("utf-8")
            i += 1
            if code not in GIT_STATUS_MAP:
                raise ValueError(f"unsupported git diff status: {status}")
            result.append((path, GIT_STATUS_MAP[code], None))
    return result


def _compact(s: str, limit: int) -> str:
    s = " ".join(str(s).split())
    if len(s) <= limit:
        return s
    return s[: limit - 1] + "…"


class GateRunner:
    """Run baseline, frozen-boundary, and acceptance checks in a clean archive tree."""

    def __init__(
        self,
        board: Any,
        now: Callable[[], str] | str | None = None,
        *,
        actor_id: str | None = None,
    ) -> None:
        self.board = board
        self._now_value = now
        self.actor_id = actor_id

    def _now(self) -> str:
        if self._now_value is None:
            return self.board.now()
        value = self._now_value() if callable(self._now_value) else self._now_value
        return validate_timestamp(value, "now")

    @staticmethod
    def _git(repo: Path, args: list[str]) -> subprocess.CompletedProcess:
        return subprocess.run(
            ["git", "-C", str(repo), *args],
            capture_output=True,
        )

    def _verify_baseline(
        self,
        repo_root: str,
        base_commit: str,
        commit_sha: str,
        branch: str,
        changed_files: list[dict],
    ) -> list[tuple[str, str, str | None]]:
        repo = Path(repo_root)
        if not repo.is_dir():
            raise _SyntheticGate(2, "repo_root does not exist")
        probe = self._git(repo, ["rev-parse", "--git-dir"])
        if probe.returncode != 0:
            raise _SyntheticGate(2, "repo_root is not a readable git repository")
        for sha, label in ((base_commit, "base_commit"), (commit_sha, "commit_sha")):
            obj = self._git(repo, ["cat-file", "-e", f"{sha}^{{commit}}"])
            if obj.returncode != 0:
                raise _SyntheticGate(2, f"{label} object is not readable")
        if commit_sha == base_commit:
            raise _SyntheticGate(1, "commit_sha must differ from base_commit")
        ancestor = self._git(repo, ["merge-base", "--is-ancestor", base_commit, commit_sha])
        if ancestor.returncode == 1:
            raise _SyntheticGate(1, "base_commit is not an ancestor of commit_sha")
        if ancestor.returncode != 0:
            raise _SyntheticGate(2, "git merge-base failed during baseline verification")
        ref = branch if branch.startswith("refs/") else f"refs/heads/{branch}"
        ref_check = self._git(repo, ["rev-parse", "--verify", f"{ref}^{{commit}}"])
        if ref_check.returncode != 0:
            raise _SyntheticGate(1, f"branch ref not found: {ref}")
        branch_tip = ref_check.stdout.decode("utf-8", errors="replace").strip()
        contains = self._git(
            repo, ["merge-base", "--is-ancestor", commit_sha, branch_tip]
        )
        if contains.returncode == 1:
            raise _SyntheticGate(1, f"branch {branch} does not contain commit_sha")
        if contains.returncode != 0:
            raise _SyntheticGate(2, "git merge-base branch check failed")
        diff = self._git(
            repo,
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
            raise _SyntheticGate(2, "git diff failed during baseline verification")
        try:
            actual = parse_name_status_z(diff.stdout)
        except ValueError as exc:
            raise _SyntheticGate(2, f"cannot parse git diff output: {exc}") from exc
        artifact_tuples = [
            (entry["path"], entry["change_type"], entry.get("old_path"))
            for entry in changed_files
        ]

        def _sig(item: tuple[str, str, str | None]) -> tuple[str, str, str]:
            return (item[0], item[1], item[2] or "")

        if len(actual) != len({item[0] for item in actual}):
            raise _SyntheticGate(1, "duplicate paths in actual git diff")
        if len(artifact_tuples) != len({item[0] for item in artifact_tuples}):
            raise _SyntheticGate(1, "duplicate paths in artifact.changed_files")
        if sorted(actual, key=_sig) != sorted(artifact_tuples, key=_sig):
            raise _SyntheticGate(
                1, "artifact.changed_files does not match actual git diff"
            )
        return actual

    def _materialize(
        self,
        repo_root: str,
        commit_sha: str,
        work_root: Path,
        *,
        git_metadata: bool = False,
    ) -> Path:
        worktree = work_root / "worktree"
        worktree.mkdir(parents=True, exist_ok=True)
        archive = self._git(Path(repo_root), ["archive", "--format=tar", commit_sha])
        if archive.returncode != 0:
            raise RuntimeError(
                "git archive failed: "
                + archive.stderr.decode("utf-8", errors="replace").strip()
            )
        with tarfile.open(fileobj=io.BytesIO(archive.stdout), mode="r:") as tar:
            try:
                tar.extractall(path=str(worktree), filter="data")
            except TypeError:  # pragma: no cover - older Python
                tar.extractall(path=str(worktree))
        if git_metadata:
            self._init_synthetic_git(worktree)
        return worktree

    @staticmethod
    def _init_synthetic_git(worktree: Path) -> None:
        """Create a fresh single-commit .git for the snapshot tree only.

        Never mounts or copies the host repository's real .git: no history,
        remotes, hooks, or blackboard paths are inherited.
        """
        env = {
            "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
            "LANG": "C.UTF-8",
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_CONFIG_GLOBAL": os.devnull,
            "GIT_TERMINAL_PROMPT": "0",
            "GIT_AUTHOR_NAME": "agent-blackboard-gate",
            "GIT_AUTHOR_EMAIL": "agent-blackboard-gate@example.invalid",
            "GIT_COMMITTER_NAME": "agent-blackboard-gate",
            "GIT_COMMITTER_EMAIL": "agent-blackboard-gate@example.invalid",
        }

        def git(*args: str) -> None:
            proc = subprocess.run(
                ["git", "-C", str(worktree), *args],
                capture_output=True,
                env=env,
            )
            if proc.returncode != 0:
                raise RuntimeError(
                    "synthetic gate git failed: "
                    + proc.stderr.decode("utf-8", errors="replace").strip()
                )

        git("init", "-q")
        # Force-add every snapshot file so files matched by the snapshot's
        # .gitignore but present in the archived tree are still represented.
        git("add", "-A", "-f")
        git(
            "-c",
            "commit.gpgsign=false",
            "-c",
            "core.hooksPath=/dev/null",
            "commit",
            "--no-verify",
            "-q",
            "-m",
            "synthetic snapshot",
        )
        count = subprocess.run(
            ["git", "-C", str(worktree), "rev-list", "--count", "HEAD"],
            capture_output=True,
            env=env,
        )
        if count.returncode != 0 or count.stdout.strip() != b"1":
            raise RuntimeError("synthetic gate git must contain exactly one commit")

    def _frozen_hits(
        self, patterns: list[str], actual_changes: list[tuple[str, str, str | None]]
    ) -> list[str]:
        for pattern in patterns:
            validate_glob_pattern(pattern, "spec.frozen_boundaries.paths")
        hits: list[str] = []
        for path, _change_type, old_path in actual_changes:
            candidates = [path]
            if old_path:
                candidates.append(old_path)
            for candidate in candidates:
                if any(glob_match(pattern, candidate) for pattern in patterns):
                    if candidate not in hits:
                        hits.append(candidate)
        return hits

    def _run_check(
        self,
        command: dict,
        worktree: Path,
        home_dir: Path,
        task_dir: Path,
        task_id: str,
        round_num: int,
        attempt_id: str,
    ) -> dict:
        check_id = command["id"]
        shell_command = command["command"]
        cwd_rel = command.get("cwd", ".")
        timeout_seconds = command.get("timeout_seconds", 600)
        start = time.monotonic()
        log_rel = f"logs/round-{round_num:03d}/{attempt_id}/{check_id}.log"
        log_path = task_dir / log_rel

        try:
            worktree_resolved = worktree.resolve()
            cwd_path = (worktree_resolved / cwd_rel).resolve()
            if cwd_path != worktree_resolved and not cwd_path.is_relative_to(
                worktree_resolved
            ):
                return {
                    "id": check_id,
                    "exit_code": 2,
                    "duration_ms": int((time.monotonic() - start) * 1000),
                    "reason": "command cwd escapes the clean worktree",
                }
            if not cwd_path.is_dir():
                return {
                    "id": check_id,
                    "exit_code": 2,
                    "duration_ms": int((time.monotonic() - start) * 1000),
                    "reason": "command cwd does not exist in the clean worktree",
                }
        except OSError as exc:
            return {
                "id": check_id,
                "exit_code": 2,
                "duration_ms": int((time.monotonic() - start) * 1000),
                "reason": _compact(f"invalid command cwd: {exc}", 1000),
            }

        log_path.parent.mkdir(parents=True, exist_ok=True)
        env = {
            "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
            "LANG": "C.UTF-8",
            "HOME": str(home_dir),
            "AGENT_BLACKBOARD_TASK_ID": task_id,
            "AGENT_BLACKBOARD_ROUND": str(round_num),
            "AGENT_BLACKBOARD_ATTEMPT_ID": attempt_id,
        }
        timed_out = False
        launch_error: str | None = None
        return_code: int | None = None
        try:
            with open(log_path, "ab") as log_handle:
                try:
                    proc = subprocess.Popen(
                        ["/bin/sh", "-c", shell_command],
                        cwd=str(cwd_path),
                        env=env,
                        stdin=subprocess.DEVNULL,
                        stdout=log_handle,
                        stderr=subprocess.STDOUT,
                        start_new_session=True,
                    )
                except OSError as exc:
                    launch_error = str(exc)
                    proc = None
                if proc is not None:
                    try:
                        return_code = proc.wait(timeout=timeout_seconds)
                    except subprocess.TimeoutExpired:
                        timed_out = True
                        try:
                            os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
                        except OSError:
                            try:
                                proc.kill()
                            except OSError:
                                pass
                        try:
                            proc.wait(timeout=5)
                        except subprocess.TimeoutExpired:
                            pass
                        return_code = proc.returncode
                log_handle.flush()
        except OSError as exc:
            if launch_error is None:
                launch_error = str(exc)

        duration_ms = int((time.monotonic() - start) * 1000)
        if duration_ms > 86400000:
            duration_ms = 86400000

        if launch_error is not None:
            return {
                "id": check_id,
                "exit_code": 2,
                "duration_ms": duration_ms,
                "reason": _compact(f"failed to launch command: {launch_error}", 1000),
            }

        check: dict[str, Any] = {
            "id": check_id,
            "duration_ms": duration_ms,
        }
        if timed_out:
            check["exit_code"] = 1
            check["reason"] = _compact(f"timeout after {timeout_seconds}s", 1000)
        else:
            if return_code is not None and 0 <= return_code <= 255:
                check["raw_exit_code"] = return_code
            if return_code in (0, 1, 2):
                check["exit_code"] = return_code
                if return_code != 0:
                    check["reason"] = f"command exited with code {return_code}"
            else:
                check["exit_code"] = 1
                if return_code is None:
                    check["reason"] = "command did not report an exit code"
                elif return_code < 0:
                    check["reason"] = f"command terminated by signal {-return_code}"
                else:
                    check["reason"] = (
                        f"non-standard exit code {return_code} normalized to 1"
                    )
        if log_path.is_file():
            check["log"] = {
                "path": log_rel,
                "sha256": sha256_hex(log_path.read_bytes()),
            }
        return check

    def run(self, task_id: str, *, actor_id: str | None = None) -> dict:
        record_actor = actor_id if actor_id is not None else self.actor_id
        state = self.board.get_task(task_id)
        if state["state"] != "GATE_CHECKING":
            raise InvalidTransition(
                f"gate runner requires GATE_CHECKING, not {state['state']}"
            )
        spec = self.board.get_spec(task_id)
        artifact_id = state["active_artifact_id"]
        attempt_id = state["active_attempt_id"]
        round_num = state["round"]
        artifact = self.board.get_artifact(task_id, artifact_id)
        task_dir = self.board.task_dir(task_id)
        now_str = self._now()

        workspace = spec["workspace"]
        artifact_workspace = artifact["workspace"]
        repo_root = workspace["repo_root"]
        base_commit = workspace["base_commit"]
        commit_sha = artifact_workspace["commit_sha"]
        branch = artifact_workspace["branch"]

        def _build_verdict(
            exit_code: int, reason: str, checks: list[dict]
        ) -> dict:
            verdict_id = "v-gate-" + sha256_hex(
                f"{task_id}|{attempt_id}|{now_str}|{exit_code}"
            )[:20]
            return {
                "schema_version": "1.0.0",
                "verdict_id": verdict_id,
                "task_id": task_id,
                "artifact_id": artifact_id,
                "attempt_id": attempt_id,
                "round": round_num,
                "stage": "gate",
                "exit_code": exit_code,
                "result": EXIT_RESULT_MAP[exit_code],
                "reason": _compact(reason, 4000),
                "produced_by": "gate_runner",
                "created_at": now_str,
                "checks": checks,
            }

        work_root: Path | None = None
        try:
            try:
                actual_changes = self._verify_baseline(
                    repo_root,
                    base_commit,
                    commit_sha,
                    branch,
                    artifact["changed_files"],
                )
            except _SyntheticGate as exc:
                checks = [
                    {
                        "id": "baseline-integrity",
                        "exit_code": exc.exit_code,
                        "reason": _compact(exc.reason, 1000),
                    }
                ]
                verdict = _build_verdict(exc.exit_code, exc.reason, checks)
                return self.board.record_verdict(
                    task_id, verdict, now=now_str, actor_id=record_actor
                )

            try:
                work_root = Path(tempfile.mkdtemp(prefix="agent-blackboard-gate-"))
                home_dir = work_root / "home"
                home_dir.mkdir(parents=True, exist_ok=True)
                worktree = self._materialize(
                    repo_root,
                    commit_sha,
                    work_root,
                    git_metadata=bool(spec.get("gate_git_metadata", False)),
                )
            except Exception as exc:
                reason = f"failed to materialize clean worktree: {exc}"
                checks = [
                    {
                        "id": "baseline-integrity",
                        "exit_code": 2,
                        "reason": _compact(reason, 1000),
                    }
                ]
                verdict = _build_verdict(2, reason, checks)
                return self.board.record_verdict(
                    task_id, verdict, now=now_str, actor_id=record_actor
                )

            patterns = list(spec["frozen_boundaries"]["paths"])
            hits = self._frozen_hits(patterns, actual_changes)
            if hits:
                shown = hits[:10]
                reason = "frozen boundary changed: " + ", ".join(shown)
                if len(hits) > len(shown):
                    reason += f" (+{len(hits) - len(shown)} more)"
                reason = _compact(reason, 1000)
                checks = [
                    {
                        "id": "frozen-boundaries",
                        "exit_code": 1,
                        "reason": reason,
                    }
                ]
                verdict = _build_verdict(1, reason, checks)
                return self.board.record_verdict(
                    task_id, verdict, now=now_str, actor_id=record_actor
                )

            checks: list[dict] = []
            top_exit = 0
            top_reason = ""
            for command in spec["acceptance_commands"]:
                check = self._run_check(
                    command,
                    worktree,
                    home_dir,
                    task_dir,
                    task_id,
                    round_num,
                    attempt_id,
                )
                checks.append(check)
                if check["exit_code"] != 0:
                    top_exit = check["exit_code"]
                    check_reason = check.get("reason") or (
                        f"exit code {check['exit_code']}"
                    )
                    top_reason = f"check {check['id']} failed: {check_reason}"
                    break
            if top_exit == 0:
                top_reason = (
                    f"all {len(spec['acceptance_commands'])} acceptance commands passed"
                )
            verdict = _build_verdict(top_exit, top_reason, checks)
            return self.board.record_verdict(
                task_id, verdict, now=now_str, actor_id=record_actor
            )
        finally:
            if work_root is not None:
                shutil.rmtree(work_root, ignore_errors=True)
