"""Offline deterministic tests for agent-blackboard (run under WSL/Linux)."""

from __future__ import annotations

import copy
import json
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from adapters.base import BaseAdapter, DeliveryUncertain
from adapters.cli_adapter import CLIAdapter
from adapters.codync_outreach_adapter import CodyncOutreachAdapter
from core.board import Board, canonical_bytes, sha256_hex
from core.brief import format_brief
from core.circuit_breaker import decide as breaker_decide
from core.dispatcher import Dispatcher
from core.errors import (
    BoardError,
    IntegrityError,
    InvalidTransition,
    LockTimeout,
    ValidationError,
)
from core.gate_runner import GateRunner, parse_name_status_z
from core.validation import (
    glob_match,
    normalize_spec,
    validate_artifact,
    validate_glob_pattern,
    validate_repo_path,
    validate_spec,
    validate_state,
    validate_verdict,
    validate_verdict_aggregate,
)

FIXED_TS = "2026-12-18T12:00:00Z"


def fixed_clock() -> str:
    return FIXED_TS


def git_env() -> dict:
    env = os.environ.copy()
    env.update(
        {
            "GIT_AUTHOR_NAME": "AB Test",
            "GIT_AUTHOR_EMAIL": "ab@example.invalid",
            "GIT_COMMITTER_NAME": "AB Test",
            "GIT_COMMITTER_EMAIL": "ab@example.invalid",
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_CONFIG_GLOBAL": os.devnull,
            "GIT_TERMINAL_PROMPT": "0",
        }
    )
    return env


def run_git(repo: Path, *args: str, check: bool = True) -> subprocess.CompletedProcess:
    proc = subprocess.run(
        ["git", "-C", str(repo), *args],
        capture_output=True,
        env=git_env(),
    )
    if check and proc.returncode != 0:
        raise AssertionError(
            f"git {' '.join(args)} failed ({proc.returncode}): "
            f"{proc.stderr.decode('utf-8', errors='replace')}"
        )
    return proc


def init_repo(repo: Path) -> str:
    repo.mkdir(parents=True)
    run_git(repo, "init", "-q", "-b", "main")
    (repo / "base.txt").write_text("base\n", encoding="utf-8")
    (repo / "frozen").mkdir()
    (repo / "frozen" / "source.txt").write_text("secret\n", encoding="utf-8")
    (repo / "allowed").mkdir()
    (repo / "allowed" / "move.txt").write_text("move\n", encoding="utf-8")
    run_git(repo, "add", ".")
    run_git(repo, "commit", "-qm", "base")
    return run_git(repo, "rev-parse", "HEAD").stdout.decode().strip()


def make_commit(
    repo: Path,
    base_sha: str,
    branch: str,
    changes: dict[str, str] | None = None,
    *,
    delete: list[str] | None = None,
    rename: list[tuple[str, str]] | None = None,
    message: str = "change",
) -> tuple[str, list[dict]]:
    """Create a real commit with git plumbing (safe for concurrent branches)."""
    changes = dict(changes or {})
    delete = list(delete or [])
    rename = list(rename or [])
    fd, index_path = tempfile.mkstemp(prefix="ab-index-")
    os.close(fd)
    os.unlink(index_path)
    env = git_env()
    env["GIT_INDEX_FILE"] = index_path

    def g(*args: str, input_data: bytes | None = None) -> subprocess.CompletedProcess:
        proc = subprocess.run(
            ["git", "-C", str(repo), *args],
            input=input_data,
            capture_output=True,
            env=env,
        )
        if proc.returncode != 0:
            raise AssertionError(
                f"git {' '.join(args)} failed: "
                f"{proc.stderr.decode('utf-8', errors='replace')}"
            )
        return proc

    changed_files: list[dict] = []
    try:
        g("read-tree", base_sha)

        def exists_in_base(path: str) -> bool:
            probe = subprocess.run(
                ["git", "-C", str(repo), "cat-file", "-e", f"{base_sha}:{path}"],
                capture_output=True,
                env=env,
            )
            return probe.returncode == 0

        for old_path, new_path in rename:
            base_content = subprocess.run(
                ["git", "-C", str(repo), "show", f"{base_sha}:{old_path}"],
                capture_output=True,
                env=env,
            )
            if base_content.returncode != 0:
                raise AssertionError(f"rename source missing in base: {old_path}")
            content = changes.pop(new_path, base_content.stdout)
            g("update-index", "--force-remove", old_path)
            blob = g("hash-object", "-w", "--stdin", input_data=content).stdout.decode().strip()
            g("update-index", "--add", "--cacheinfo", f"100644,{blob},{new_path}")
            changed_files.append(
                {"path": new_path, "change_type": "renamed", "old_path": old_path}
            )

        for path in delete:
            g("update-index", "--force-remove", path)
            changed_files.append({"path": path, "change_type": "deleted"})

        for path, content in changes.items():
            existed = exists_in_base(path)
            data = content if isinstance(content, bytes) else content.encode("utf-8")
            blob = g("hash-object", "-w", "--stdin", input_data=data).stdout.decode().strip()
            g("update-index", "--add", "--cacheinfo", f"100644,{blob},{path}")
            changed_files.append(
                {"path": path, "change_type": "modified" if existed else "added"}
            )

        tree = g("write-tree").stdout.decode().strip()
        commit = g(
            "commit-tree",
            tree,
            "-p",
            base_sha,
            "-m",
            message,
        ).stdout.decode().strip()
        run_git(repo, "update-ref", f"refs/heads/{branch}", commit)
        return commit, changed_files
    finally:
        try:
            os.unlink(index_path)
        except OSError:
            pass


def make_spec(
    task_id: str,
    repo: Path,
    base: str,
    *,
    commands: list[dict] | None = None,
    frozen: list[str] | None = None,
    max_failed_rounds: int | None = None,
    parent: str | None = None,
    children: list[str] | None = None,
    title: str = "Test task",
    objective: str = "Do the test task",
    verification: dict | None = None,
    gate_git_metadata: bool | None = None,
) -> dict:
    spec = {
        "schema_version": "1.1.0",
        "task_id": task_id,
        "title": title,
        "objective": objective,
        "workspace": {"repo_root": str(repo), "base_commit": base},
        "frozen_boundaries": {"paths": list(frozen or [])},
        "acceptance_commands": commands
        or [{"id": "check-a", "command": "test -f out.txt"}],
        "created_at": FIXED_TS,
    }
    if max_failed_rounds is not None:
        spec["max_failed_rounds"] = max_failed_rounds
    if parent is not None:
        spec["parent_task_id"] = parent
    if children is not None:
        spec["child_task_ids"] = list(children)
    if verification is not None:
        spec["verification"] = verification
    if gate_git_metadata is not None:
        spec["gate_git_metadata"] = gate_git_metadata
    return spec


def make_artifact(
    task_id: str,
    round_num: int,
    repo_root: str | Path,
    base_commit: str,
    branch: str,
    commit_sha: str,
    changed_files: list[dict],
    *,
    artifact_id: str | None = None,
    producer: str = "fake-dev",
    summary: str = "fake artifact",
) -> dict:
    return {
        "schema_version": "1.0.0",
        "artifact_id": artifact_id or f"art-{task_id}-r{round_num}",
        "task_id": task_id,
        "round": round_num,
        "producer": producer,
        "workspace": {
            "repo_root": str(repo_root),
            "base_commit": base_commit,
            "branch": branch,
            "commit_sha": commit_sha,
        },
        "changed_files": changed_files,
        "summary": summary,
        "artifacts": [],
        "created_at": FIXED_TS,
    }


def make_gate_verdict(
    task_id: str,
    artifact_id: str,
    attempt_id: str,
    round_num: int,
    *,
    exit_code: int = 0,
    checks: list[dict] | None = None,
    verdict_id: str | None = None,
    reason: str | None = None,
) -> dict:
    result_map = {0: "PASS", 1: "BLOCK", 2: "UNDECIDABLE"}
    if checks is None:
        checks = [{"id": "check-a", "exit_code": exit_code}]
    return {
        "schema_version": "1.0.0",
        "verdict_id": verdict_id or f"v-gate-{task_id}-r{round_num}",
        "task_id": task_id,
        "artifact_id": artifact_id,
        "attempt_id": attempt_id,
        "round": round_num,
        "stage": "gate",
        "exit_code": exit_code,
        "result": result_map[exit_code],
        "reason": reason or ("packed" if exit_code == 0 else "gate failed"),
        "produced_by": "gate_runner",
        "created_at": FIXED_TS,
        "checks": checks,
    }


def make_verify_verdict(
    task_id: str,
    artifact: dict,
    attempt_id: str,
    round_num: int,
    *,
    exit_code: int = 0,
    checks: list[dict] | None = None,
    verdict_id: str | None = None,
    reason: str | None = None,
    producer_session_id: str = "sess-1",
) -> dict:
    result_map = {0: "PASS", 1: "BLOCK", 2: "UNDECIDABLE"}
    if checks is None:
        checks = [{"id": "independent-verify", "exit_code": exit_code}]
    return {
        "schema_version": "1.0.0",
        "verdict_id": verdict_id or f"v-verify-{task_id}-r{round_num}",
        "task_id": task_id,
        "artifact_id": artifact["artifact_id"],
        "attempt_id": attempt_id,
        "round": round_num,
        "stage": "verify",
        "exit_code": exit_code,
        "result": result_map[exit_code],
        "reason": reason or ("verified" if exit_code == 0 else "verify failed"),
        "produced_by": "independent_subagent",
        "producer_session_id": producer_session_id,
        "created_at": FIXED_TS,
        "checks": checks,
    }


def inspect_sandbox(sandbox: str | Path) -> dict:
    sb = Path(sandbox)
    spec_path = sb / "spec.json"
    diff_path = sb / "diff.patch"
    obs = {
        "exists": sb.is_dir(),
        "git_any": any(p.name == ".git" for p in sb.rglob(".git")),
        "spec_exists": spec_path.is_file(),
        "diff_exists": diff_path.is_file(),
        "spec": None,
        "spec_mode": None,
        "files": sorted(str(p.relative_to(sb)) for p in sb.rglob("*") if p.is_file()),
        "board_files": sorted(
            str(p.relative_to(sb))
            for p in sb.rglob("*")
            if p.name in ("history.jsonl", "state.json", "verdicts", "artifacts", "logs")
        ),
        "diff_text": None,
    }
    if spec_path.is_file():
        obs["spec"] = json.loads(spec_path.read_text(encoding="utf-8"))
        obs["spec_mode"] = stat.S_IMODE(spec_path.stat().st_mode)
    if diff_path.is_file():
        obs["diff_text"] = diff_path.read_text(encoding="utf-8", errors="replace")
    return obs


class FakeAdapter(BaseAdapter):
    """In-process adapter producing real git commits and verdicts."""

    def __init__(self, developer=None, verifier=None):
        self.developer = developer
        self.verifier = verifier
        self.lock = threading.Lock()
        self.calls: list[dict] = []
        self.notifications: list[dict] = []
        self.delivered: list[dict] = []
        self.verify_observations: list[dict] = []
        self.active = 0
        self.max_active = 0
        self.fail_notify_remaining = 0

    def spawn_subagent(
        self,
        role,
        *,
        task,
        state,
        attempt_id,
        sandbox_dir=None,
        spec=None,
        artifact=None,
    ):
        with self.lock:
            self.calls.append(
                {
                    "role": role,
                    "task": task,
                    "attempt_id": attempt_id,
                    "round": state["round"],
                    "state": copy.deepcopy(state),
                    "sandbox_dir": sandbox_dir,
                }
            )
            self.active += 1
            self.max_active = max(self.max_active, self.active)
        try:
            context = {
                "task": task,
                "state": copy.deepcopy(state),
                "attempt_id": attempt_id,
                "sandbox_dir": sandbox_dir,
                "spec": copy.deepcopy(spec),
                "artifact": copy.deepcopy(artifact),
            }
            if role == "developer":
                if self.developer is not None:
                    return self.developer(context)
                repo = Path(spec["workspace"]["repo_root"])
                base = spec["workspace"]["base_commit"]
                round_num = state["round"]
                branch = f"dev-{task}-r{round_num}"
                commit, changed = make_commit(repo, base, branch, {"out.txt": "ok\n"})
                return make_artifact(
                    task,
                    round_num,
                    repo,
                    base,
                    branch,
                    commit,
                    changed,
                )
            if role == "verifier":
                obs = inspect_sandbox(sandbox_dir)
                with self.lock:
                    self.verify_observations.append(obs)
                if self.verifier is not None:
                    verdict = self.verifier(context)
                    if verdict is not None:
                        return verdict
                return make_verify_verdict(
                    task, artifact, attempt_id, state["round"], exit_code=0
                )
            raise NotImplementedError(f"unknown role {role}")
        finally:
            with self.lock:
                self.active -= 1

    def notify_human(self, event_id, task_id, state, brief):
        with self.lock:
            self.notifications.append(
                {
                    "event_id": event_id,
                    "task_id": task_id,
                    "state": state["state"],
                    "brief": brief,
                }
            )
            should_fail = self.fail_notify_remaining > 0
            if should_fail:
                self.fail_notify_remaining -= 1
        if should_fail:
            raise RuntimeError("fake notification failure")
        with self.lock:
            self.delivered.append(
                {
                    "event_id": event_id,
                    "task_id": task_id,
                    "state": state["state"],
                    "brief": brief,
                }
            )


class BoardTestCase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="agent-blackboard-test-")
        self.tmp = Path(self._tmp.name)
        self.repo = self.tmp / "repo"
        self.base = init_repo(self.repo)
        self.board_root = self.tmp / "board"
        self.board = Board(self.board_root, clock=fixed_clock)

    def tearDown(self):
        self._tmp.cleanup()

    def create_task(self, task_id, **kwargs):
        spec = make_spec(task_id, self.repo, self.base, **kwargs)
        return self.board.create_task(spec)

    def artifact_for(
        self,
        task_id,
        changes=None,
        *,
        round_num=1,
        delete=None,
        rename=None,
        branch=None,
        artifact_id=None,
        base=None,
        task_base=None,
    ):
        base_sha = task_base or self.base
        branch_name = branch or f"dev-{task_id}-r{round_num}"
        commit, changed = make_commit(
            self.repo,
            base_sha,
            branch_name,
            changes if changes is not None else {"out.txt": "ok\n"},
            delete=delete,
            rename=rename,
        )
        return make_artifact(
            task_id,
            round_num,
            self.repo,
            base_sha,
            branch_name,
            commit,
            changed,
            artifact_id=artifact_id,
        )

    def prepared_task(self, task_id, *, commands=None, frozen=None, max_failed_rounds=None):
        self.create_task(
            task_id,
            commands=commands,
            frozen=frozen,
            max_failed_rounds=max_failed_rounds,
        )
        self.board.dispatch(task_id)
        artifact = self.artifact_for(task_id, {"out.txt": "ok\n"})
        self.board.submit_artifact(task_id, artifact)
        return artifact

    # ------------------------------------------------------------------ required paths

    def test_pass_path_gate0_verify0_done_notify_once(self):
        task_id = "task-pass"
        self.create_task(task_id)
        adapter = FakeAdapter()
        dispatcher = Dispatcher(self.board, adapter)
        state = dispatcher.run(task_id)
        self.assertEqual(state["state"], "DONE")
        self.assertEqual(state["failed_rounds"], 0)
        self.assertIsNone(state["blocked_reason"])
        self.assertFalse(state["notification"]["pending"])
        events = [r["event"] for r in self.board.get_history(task_id)]
        self.assertEqual(
            events,
            [
                "CREATE",
                "DISPATCH",
                "SUBMIT_ARTIFACT",
                "GATE_PASS",
                "VERIFY_PASS",
                "NOTIFY_ACK",
            ],
        )
        self.assertEqual(len(adapter.notifications), 1)
        notified = adapter.notifications[0]
        self.assertIn("DONE", notified["brief"])
        self.assertIn(task_id, notified["brief"])
        self.assertLessEqual(len(notified["brief"]), 150)
        obs = adapter.verify_observations[0]
        self.assertFalse(obs["git_any"])
        self.assertTrue(obs["spec_exists"])
        self.assertTrue(obs["diff_exists"])
        self.assertEqual(obs["spec_mode"] & 0o222, 0)
        self.assertIn("out.txt", obs["diff_text"])
        self.assertEqual(obs["board_files"], [])
        self.assertIn("out.txt", obs["files"])
        # Second run is a no-op and does not notify again.
        seq_before = state["seq"]
        state2 = dispatcher.run(task_id)
        self.assertEqual(state2["seq"], seq_before)
        self.assertEqual(len(adapter.notifications), 1)

    def test_gate1_retry_then_pass(self):
        task_id = "task-retry"
        self.create_task(task_id)
        observed_round2 = {}

        def developer(ctx):
            task = ctx["task"]
            state = ctx["state"]
            spec = ctx["spec"]
            round_num = state["round"]
            if round_num == 2:
                observed_round2.update(copy.deepcopy(state))
            repo = Path(spec["workspace"]["repo_root"])
            base = spec["workspace"]["base_commit"]
            branch = f"dev-{task}-r{round_num}"
            changes = {} if round_num == 1 else {"out.txt": "ok\n"}
            commit, changed = make_commit(repo, base, branch, changes)
            return make_artifact(task, round_num, repo, base, branch, commit, changed)

        adapter = FakeAdapter(developer=developer)
        state = Dispatcher(self.board, adapter).run(task_id)
        self.assertEqual(state["state"], "DONE")
        self.assertEqual(state["round"], 2)
        self.assertEqual(state["failed_rounds"], 0)
        self.assertEqual(observed_round2["round"], 2)
        self.assertEqual(observed_round2["failed_rounds"], 1)
        self.assertIsNone(observed_round2["active_artifact_id"])
        self.assertIsNotNone(observed_round2["last_verdict_id"])
        history = self.board.get_history(task_id)
        events = [r["event"] for r in history]
        self.assertEqual(
            events,
            [
                "CREATE",
                "DISPATCH",
                "SUBMIT_ARTIFACT",
                "GATE_FAIL",
                "SUBMIT_ARTIFACT",
                "GATE_PASS",
                "VERIFY_PASS",
                "NOTIFY_ACK",
            ],
        )
        fail_state = next(r["state"] for r in history if r["event"] == "GATE_FAIL")
        self.assertEqual(fail_state["state"], "IN_PROGRESS")
        self.assertIsNone(fail_state["active_artifact_id"])
        self.assertIsNone(fail_state["active_artifact_sha256"])
        self.assertIsNotNone(fail_state["last_verdict_id"])
        fail_verdict = self.board.get_verdict(task_id, fail_state["last_verdict_id"])
        self.assertEqual(fail_verdict["exit_code"], 1)
        self.assertEqual(len(adapter.notifications), 1)

    def test_two_gate_failures_blocked_notify_once(self):
        task_id = "task-block"
        self.create_task(task_id)

        def developer(ctx):
            state = ctx["state"]
            spec = ctx["spec"]
            round_num = state["round"]
            branch = f"dev-{ctx['task']}-r{round_num}"
            repo = Path(spec["workspace"]["repo_root"])
            base = spec["workspace"]["base_commit"]
            commit, changed = make_commit(repo, base, branch, {})
            return make_artifact(ctx["task"], round_num, repo, base, branch, commit, changed)

        adapter = FakeAdapter(developer=developer)
        state = Dispatcher(self.board, adapter).run(task_id)
        self.assertEqual(state["state"], "BLOCKED_FOR_HUMAN")
        self.assertEqual(state["failed_rounds"], 2)
        self.assertEqual(state["round"], 2)
        self.assertEqual(state["max_failed_rounds"], 2)
        self.assertIn("2/2", state["blocked_reason"])
        self.assertIn("v-gate-", state["blocked_reason"])
        self.assertFalse(state["notification"]["pending"])
        events = [r["event"] for r in self.board.get_history(task_id)]
        self.assertEqual(events.count("GATE_FAIL"), 2)
        self.assertNotIn("GATE_PASS", events)
        self.assertNotIn("VERIFY_PASS", events)
        self.assertEqual(len(adapter.notifications), 1)
        self.assertIn("BLOCKED_FOR_HUMAN", adapter.notifications[0]["brief"])
        self.assertIn(task_id, adapter.notifications[0]["brief"])
        self.assertLessEqual(len(adapter.notifications[0]["brief"]), 150)

    def test_verifier_artifact_never_includes_summary(self):
        task_id = "task-verifier-nosummary"
        self.create_task(task_id)
        seen = {}

        def verifier(ctx):
            seen["artifact"] = copy.deepcopy(ctx["artifact"])
            return make_verify_verdict(
                task_id,
                ctx["artifact"],
                ctx["attempt_id"],
                ctx["state"]["round"],
                exit_code=0,
            )

        adapter = FakeAdapter(verifier=verifier)
        state = Dispatcher(self.board, adapter).run(task_id)
        self.assertEqual(state["state"], "DONE")
        self.assertNotIn("summary", seen["artifact"])
        stored = self.board.get_artifact(task_id, state["active_artifact_id"])
        self.assertIn("summary", stored)

    def test_verify_fail_retry_then_pass(self):
        task_id = "task-verify-retry"
        self.create_task(task_id)

        def verifier(ctx):
            round_num = ctx["state"]["round"]
            return make_verify_verdict(
                task_id,
                ctx["artifact"],
                ctx["attempt_id"],
                round_num,
                exit_code=1 if round_num == 1 else 0,
                reason="first verify failed" if round_num == 1 else "verified",
            )

        adapter = FakeAdapter(verifier=verifier)
        state = Dispatcher(self.board, adapter).run(task_id)
        self.assertEqual(state["state"], "DONE")
        self.assertEqual(state["round"], 2)
        self.assertEqual(state["failed_rounds"], 0)
        history = self.board.get_history(task_id)
        events = [r["event"] for r in history]
        self.assertEqual(
            events,
            [
                "CREATE",
                "DISPATCH",
                "SUBMIT_ARTIFACT",
                "GATE_PASS",
                "VERIFY_FAIL",
                "SUBMIT_ARTIFACT",
                "GATE_PASS",
                "VERIFY_PASS",
                "NOTIFY_ACK",
            ],
        )
        first_fail = next(r["state"] for r in history if r["event"] == "VERIFY_FAIL")
        self.assertEqual(first_fail["state"], "IN_PROGRESS")
        self.assertEqual(first_fail["failed_rounds"], 1)
        self.assertIsNone(first_fail["active_artifact_id"])
        self.assertEqual(len(adapter.notifications), 1)

    def test_verify_fail_breaker_not_reset_by_gate_pass(self):
        task_id = "task-verify-block"
        self.create_task(task_id)

        def verifier(ctx):
            return make_verify_verdict(
                task_id,
                ctx["artifact"],
                ctx["attempt_id"],
                ctx["state"]["round"],
                exit_code=1,
                reason="verify still failing",
            )

        adapter = FakeAdapter(verifier=verifier)
        state = Dispatcher(self.board, adapter).run(task_id)
        self.assertEqual(state["state"], "BLOCKED_FOR_HUMAN")
        self.assertEqual(state["round"], 2)
        self.assertEqual(state["failed_rounds"], 2)
        self.assertEqual(state["max_failed_rounds"], 2)
        self.assertIn("2/2", state["blocked_reason"])
        self.assertFalse(state["notification"]["pending"])
        events = [r["event"] for r in self.board.get_history(task_id)]
        self.assertEqual(events.count("GATE_PASS"), 2)
        self.assertEqual(events.count("VERIFY_FAIL"), 2)
        self.assertNotIn("VERIFY_PASS", events)
        self.assertEqual(len(adapter.notifications), 1)
        self.assertIn("BLOCKED_FOR_HUMAN", adapter.notifications[0]["brief"])

    def test_verify_undecidable_blocks_without_increment(self):
        task_id = "task-verify-undecidable"
        self.create_task(task_id)

        def verifier(ctx):
            return make_verify_verdict(
                task_id,
                ctx["artifact"],
                ctx["attempt_id"],
                ctx["state"]["round"],
                exit_code=2,
                reason="cannot decide",
            )

        adapter = FakeAdapter(verifier=verifier)
        state = Dispatcher(self.board, adapter).run(task_id)
        self.assertEqual(state["state"], "BLOCKED_FOR_HUMAN")
        self.assertEqual(state["failed_rounds"], 0)
        self.assertEqual(state["blocked_reason"], "cannot decide")
        self.assertFalse(state["notification"]["pending"])
        events = [r["event"] for r in self.board.get_history(task_id)]
        self.assertIn("VERIFY_UNDECIDABLE", events)
        self.assertNotIn("VERIFY_FAIL", events)
        self.assertEqual(len(adapter.notifications), 1)

    def test_malformed_verifier_result_escalates_not_stuck(self):
        cases = [
            ("task-bad-dict", {"oops": True}),
            ("task-bad-list", ["not", "a", "dict"]),
            ("task-bad-envelope", {"stage": "gate", "exit_code": 0}),
        ]
        for task_id, bad_payload in cases:
            with self.subTest(task_id=task_id):
                self.create_task(task_id)
                adapter = FakeAdapter(verifier=lambda ctx, p=bad_payload: copy.deepcopy(p))
                state = Dispatcher(self.board, adapter).run(task_id)
                self.assertEqual(state["state"], "BLOCKED_FOR_HUMAN")
                self.assertIn("verifier verdict invalid", state["blocked_reason"])
                self.assertFalse(state["notification"]["pending"])
                self.assertEqual(len(adapter.notifications), 1)
                events = [r["event"] for r in self.board.get_history(task_id)]
                self.assertNotIn("VERIFY_PASS", events)
                self.assertNotIn("VERIFY_FAIL", events)
                self.assertNotIn("VERIFY_UNDECIDABLE", events)

    def test_verifier_exception_escalates(self):
        task_id = "task-verifier-exc"
        self.create_task(task_id)

        def verifier(ctx):
            raise RuntimeError("verifier crashed")

        adapter = FakeAdapter(verifier=verifier)
        state = Dispatcher(self.board, adapter).run(task_id)
        self.assertEqual(state["state"], "BLOCKED_FOR_HUMAN")
        self.assertIn("verifier subagent failed", state["blocked_reason"])
        self.assertFalse(state["notification"]["pending"])
        self.assertEqual(len(adapter.notifications), 1)

    def test_parent_parallel_fanin_done(self):
        parent_id = "task-parent"
        child_a = "task-child-a"
        child_b = "task-child-b"
        self.create_task(
            parent_id,
            commands=[{"id": "both-files", "command": "test -f a.txt && test -f b.txt"}],
            children=[child_a, child_b],
        )
        self.create_task(
            child_a,
            parent=parent_id,
            commands=[{"id": "has-a", "command": "test -f a.txt"}],
        )
        self.create_task(
            child_b,
            parent=parent_id,
            commands=[{"id": "has-b", "command": "test -f b.txt"}],
        )
        barrier = threading.Barrier(2)

        def developer(ctx):
            task = ctx["task"]
            state = ctx["state"]
            spec = ctx["spec"]
            round_num = state["round"]
            if task == child_a:
                barrier.wait(timeout=5)
                time.sleep(0.15)
                changes = {"a.txt": "A\n"}
            elif task == child_b:
                barrier.wait(timeout=5)
                time.sleep(0.15)
                changes = {"b.txt": "B\n"}
            else:
                raise AssertionError(f"parent developer should not be called: {task}")
            repo = Path(spec["workspace"]["repo_root"])
            base = spec["workspace"]["base_commit"]
            branch = f"dev-{task}-r{round_num}"
            commit, changed = make_commit(repo, base, branch, changes)
            return make_artifact(task, round_num, repo, base, branch, commit, changed)

        adapter = FakeAdapter(developer=developer)
        state = Dispatcher(self.board, adapter).run(parent_id)
        self.assertEqual(state["state"], "DONE")
        self.assertGreaterEqual(adapter.max_active, 2)
        for cid in (child_a, child_b):
            self.assertEqual(self.board.get_task(cid)["state"], "DONE")
        parent_artifact = self.board.get_artifact(parent_id, state["active_artifact_id"])
        self.assertEqual(parent_artifact["producer"], "fanin-merger")
        self.assertEqual(
            sorted(entry["path"] for entry in parent_artifact["changed_files"]),
            ["a.txt", "b.txt"],
        )
        branch = parent_artifact["workspace"]["branch"]
        self.assertTrue(branch.startswith("blackboard-fanin-"))
        show = run_git(self.repo, "show-ref", "--verify", f"refs/heads/{branch}")
        self.assertEqual(show.returncode, 0)
        worktrees = run_git(self.repo, "worktree", "list", "--porcelain").stdout.decode()
        self.assertNotIn("agent-blackboard-fanin", worktrees)
        notified_tasks = sorted(n["task_id"] for n in adapter.delivered)
        self.assertEqual(notified_tasks, sorted([child_a, child_b, parent_id]))
        self.assertEqual(len(adapter.notifications), 3)
        parent_events = [r["event"] for r in self.board.get_history(parent_id)]
        self.assertIn("GATE_PASS", parent_events)
        self.assertIn("VERIFY_PASS", parent_events)

    def test_child_block_propagates_to_parent(self):
        parent_id = "task-parent-block"
        child_a = "task-child-block-a"
        child_b = "task-child-block-b"
        self.create_task(
            parent_id,
            commands=[{"id": "ok", "command": "true"}],
            children=[child_a, child_b],
        )
        self.create_task(
            child_a,
            parent=parent_id,
            commands=[{"id": "needs-a", "command": "test -f a.txt"}],
            max_failed_rounds=1,
        )
        self.create_task(
            child_b,
            parent=parent_id,
            commands=[{"id": "needs-b", "command": "test -f b.txt"}],
        )

        def developer(ctx):
            task = ctx["task"]
            state = ctx["state"]
            spec = ctx["spec"]
            round_num = state["round"]
            repo = Path(spec["workspace"]["repo_root"])
            base = spec["workspace"]["base_commit"]
            branch = f"dev-{task}-r{round_num}"
            changes = {} if task == child_a else {"b.txt": "B\n"}
            commit, changed = make_commit(repo, base, branch, changes)
            return make_artifact(task, round_num, repo, base, branch, commit, changed)

        adapter = FakeAdapter(developer=developer)
        state = Dispatcher(self.board, adapter).run(parent_id)
        self.assertEqual(state["state"], "BLOCKED_FOR_HUMAN")
        self.assertTrue(state["blocked_reason"].startswith(f"child {child_a} blocked:"))
        child_a_state = self.board.get_task(child_a)
        self.assertEqual(child_a_state["state"], "BLOCKED_FOR_HUMAN")
        self.assertEqual(self.board.get_task(child_b)["state"], "DONE")
        parent_events = [r["event"] for r in self.board.get_history(parent_id)]
        self.assertIn("CHILD_BLOCKED", parent_events)
        self.assertNotIn("GATE_PASS", parent_events)
        self.assertNotIn("SUBMIT_ARTIFACT", parent_events)
        parent_notifications = [n for n in adapter.delivered if n["task_id"] == parent_id]
        self.assertEqual(len(parent_notifications), 1)
        self.assertIn("BLOCKED_FOR_HUMAN", parent_notifications[0]["brief"])
        self.assertIn(child_a, parent_notifications[0]["brief"])

    # ------------------------------------------------------------------ transitions/spec

    def test_invalid_transitions_and_idempotent_dispatch(self):
        task_id = "task-transitions"
        self.create_task(task_id)
        artifact = self.artifact_for(task_id)
        with self.assertRaises(InvalidTransition):
            self.board.submit_artifact(task_id, artifact)
        gate_verdict = make_gate_verdict(
            task_id, artifact["artifact_id"], "att-x-r001-gate", 1
        )
        with self.assertRaises(InvalidTransition):
            self.board.record_verdict(task_id, gate_verdict)
        with self.assertRaises(InvalidTransition):
            self.board.mark_notified(task_id, f"{task_id}:2")
        state = self.board.dispatch(task_id)
        seq_after_dispatch = state["seq"]
        state_again = self.board.dispatch(task_id)
        self.assertEqual(state_again["seq"], seq_after_dispatch)
        with self.assertRaises(InvalidTransition):
            self.board.update_spec(task_id, self.board.get_spec(task_id))
        with self.assertRaises(InvalidTransition):
            self.board.mark_notified(task_id, f"{task_id}:{state['seq'] + 1}")
        self.board.submit_artifact(task_id, artifact)
        self.assertEqual(self.board.get_task(task_id)["state"], "GATE_CHECKING")
        with self.assertRaises(InvalidTransition):
            self.board.dispatch(task_id)
        done_like = self.board.escalate(task_id, "human needed")
        self.assertEqual(done_like["state"], "BLOCKED_FOR_HUMAN")
        with self.assertRaises(InvalidTransition):
            self.board.escalate(task_id, "again")
        other_artifact = self.artifact_for(
            task_id, {"out.txt": "ok\n"}, artifact_id="art-transitions-2"
        )
        with self.assertRaises(InvalidTransition):
            self.board.submit_artifact(task_id, other_artifact)

    def test_update_spec_only_spec_ready_and_immutable_fields(self):
        task_id = "task-spec-update"
        self.create_task(task_id, max_failed_rounds=2)
        spec = self.board.get_spec(task_id)
        updated = copy.deepcopy(spec)
        updated["title"] = "Updated title"
        updated["objective"] = "Updated objective"
        updated["frozen_boundaries"] = {"paths": ["allowed/**"], "notes": "freeze"}
        updated["acceptance_commands"] = [
            {"id": "new-check", "command": "true", "cwd": ".", "timeout_seconds": 5}
        ]
        updated["verification"] = {"instructions": "black box", "focus": ["tests"]}
        updated["max_failed_rounds"] = 4
        state = self.board.update_spec(task_id, updated)
        self.assertEqual(state["max_failed_rounds"], 4)
        self.assertEqual(state["spec_sha256"], None)
        history = self.board.get_history(task_id)
        last = history[-1]
        self.assertEqual(last["event"], "SPEC_UPDATED")
        self.assertEqual(last["payload"]["spec"]["title"], "Updated title")
        stored_spec = self.board.get_spec(task_id)
        stored_hash = sha256_hex(canonical_bytes(stored_spec))
        self.assertEqual(last["payload"]["spec_sha256"], stored_hash)

        # Each immutable field change is rejected.
        modified = copy.deepcopy(stored_spec)
        modified["workspace"] = {
            "repo_root": str(self.repo),
            "base_commit": "0" * 40,
        }
        with self.assertRaises(ValidationError):
            self.board.update_spec(task_id, modified)
        modified = copy.deepcopy(stored_spec)
        modified["created_at"] = "2026-12-19T00:00:00Z"
        with self.assertRaises(ValidationError):
            self.board.update_spec(task_id, modified)
        modified = copy.deepcopy(stored_spec)
        modified["task_id"] = "task-other-id"
        with self.assertRaises(ValidationError):
            self.board.update_spec(task_id, modified)
        modified = copy.deepcopy(stored_spec)
        modified["schema_version"] = "1.0.0"
        with self.assertRaises(ValidationError):
            self.board.update_spec(task_id, modified)
        modified = copy.deepcopy(stored_spec)
        modified["parent_task_id"] = "task-parent-x"
        with self.assertRaises(ValidationError):
            self.board.update_spec(task_id, modified)
        modified = copy.deepcopy(stored_spec)
        modified["child_task_ids"] = ["task-child-x"]
        with self.assertRaises(ValidationError):
            self.board.update_spec(task_id, modified)

        self.board.dispatch(task_id)
        with self.assertRaises(InvalidTransition):
            self.board.update_spec(task_id, stored_spec)

    def test_spec_restore_from_history_after_tamper_or_delete(self):
        task_id = "task-spec-restore"
        self.create_task(task_id)
        spec = self.board.get_spec(task_id)
        self.board.dispatch(task_id)
        pinned = self.board.get_task(task_id)["spec_sha256"]
        spec_path = self.board.task_dir(task_id) / "spec.json"
        # Tamper bytes.
        spec_path.write_text('{"tampered":true}\n', encoding="utf-8")
        restored = self.board.get_spec(task_id)
        self.assertEqual(restored, spec)
        self.assertEqual(sha256_hex(spec_path.read_bytes()), pinned)
        # Delete file.
        spec_path.unlink()
        restored2 = self.board.get_spec(task_id)
        self.assertEqual(restored2, spec)
        self.assertTrue(spec_path.is_file())
        # SPEC_UPDATED snapshot is restored too.
        task2 = "task-spec-update-restore"
        self.create_task(task2)
        spec2 = self.board.get_spec(task2)
        spec2["title"] = "Second title"
        self.board.update_spec(task2, spec2)
        spec2_path = self.board.task_dir(task2) / "spec.json"
        spec2_path.write_text("not json\n", encoding="utf-8")
        self.assertEqual(self.board.get_spec(task2)["title"], "Second title")

    def test_artifact_verdict_tamper_integrity(self):
        task_id = "task-tamper"
        self.create_task(task_id, commands=[{"id": "ok", "command": "test -f out.txt"}])
        self.board.dispatch(task_id)
        artifact = self.artifact_for(task_id, {"out.txt": "ok\n"})
        self.board.submit_artifact(task_id, artifact)
        artifact_path = (
            self.board.task_dir(task_id)
            / "artifacts"
            / "round-001"
            / f"{artifact['artifact_id']}.json"
        )
        original = artifact_path.read_bytes()
        artifact_path.write_bytes(original + b" ")
        fresh_board = Board(self.board_root, clock=fixed_clock)
        with self.assertRaises(IntegrityError):
            fresh_board.get_task(task_id)
        artifact_path.write_bytes(original)

        gate_state = GateRunner(self.board).run(task_id)
        self.assertEqual(gate_state["state"], "VERIFYING")
        verdict_id = gate_state["last_verdict_id"]
        verdict_path = (
            self.board.task_dir(task_id) / "verdicts" / "round-001" / f"{verdict_id}.json"
        )
        verdict_original = verdict_path.read_bytes()
        verdict_path.write_bytes(verdict_original + b" ")
        fresh_board2 = Board(self.board_root, clock=fixed_clock)
        with self.assertRaises(IntegrityError):
            fresh_board2.get_task(task_id)
        with self.assertRaises(IntegrityError):
            fresh_board2.get_verdict(task_id, verdict_id)

    def test_duplicate_replay_vs_different_bytes(self):
        task_id = "task-replay"
        self.create_task(task_id)
        self.board.dispatch(task_id)
        artifact = self.artifact_for(task_id, {"out.txt": "ok\n"})
        state1 = self.board.submit_artifact(task_id, artifact)
        seq1 = state1["seq"]
        hist_len = len(self.board.get_history(task_id))
        state2 = self.board.submit_artifact(task_id, copy.deepcopy(artifact))
        self.assertEqual(state2["seq"], seq1)
        self.assertEqual(len(self.board.get_history(task_id)), hist_len)
        different = copy.deepcopy(artifact)
        different["summary"] = "different summary"
        with self.assertRaises(IntegrityError):
            self.board.submit_artifact(task_id, different)

        gate_state = GateRunner(self.board).run(task_id)
        self.assertEqual(gate_state["state"], "VERIFYING")
        gate_verdict = self.board.get_verdict(task_id, gate_state["last_verdict_id"])
        seq2 = gate_state["seq"]
        hist_len2 = len(self.board.get_history(task_id))
        replayed = self.board.record_verdict(task_id, copy.deepcopy(gate_verdict))
        self.assertEqual(replayed["seq"], seq2)
        self.assertEqual(len(self.board.get_history(task_id)), hist_len2)
        changed_verdict = copy.deepcopy(gate_verdict)
        changed_verdict["reason"] = "changed reason"
        with self.assertRaises(IntegrityError):
            self.board.record_verdict(task_id, changed_verdict)

    # ------------------------------------------------------------------ history/recovery

    def test_history_hash_chain_torn_tail_middle_corruption_state_ahead(self):
        # Basic chain invariants.
        task_id = "task-chain"
        self.create_task(task_id)
        self.board.dispatch(task_id)
        history = self.board.get_history(task_id)
        self.assertEqual(history[0]["prev_hash"], "0" * 64)
        for idx, record in enumerate(history):
            body = {k: v for k, v in record.items() if k != "entry_hash"}
            self.assertEqual(
                record["entry_hash"],
                sha256_hex(canonical_bytes(body)),
            )
            if idx > 0:
                self.assertEqual(record["prev_hash"], history[idx - 1]["entry_hash"])
            self.assertEqual(record["seq"], idx + 1)

        # state.json rebuild when missing.
        tdir = self.board.task_dir(task_id)
        state_path = tdir / "state.json"
        state_path.unlink()
        fresh = Board(self.board_root, clock=fixed_clock)
        state = fresh.get_task(task_id)
        self.assertEqual(state["state"], "IN_PROGRESS")
        self.assertTrue(state_path.is_file())
        envelope = json.loads(state_path.read_text(encoding="utf-8"))
        self.assertEqual(envelope["seq"], state["seq"])
        self.assertEqual(envelope["state"], state)

        # Torn tail (incomplete JSON, no newline) is truncated and state rebuilt.
        task_torn = "task-torn"
        self.create_task(task_torn)
        self.board.dispatch(task_torn)
        torn_dir = self.board.task_dir(task_torn)
        hist_path = torn_dir / "history.jsonl"
        good_bytes = hist_path.read_bytes()
        with open(hist_path, "ab") as handle:
            handle.write(b'{"seq": 99, "event": "DISPATCH"')
        (torn_dir / "state.json").unlink()
        fresh_torn = Board(self.board_root, clock=fixed_clock)
        state_torn = fresh_torn.get_task(task_torn)
        self.assertEqual(state_torn["state"], "IN_PROGRESS")
        self.assertTrue(hist_path.read_bytes().endswith(b"\n"))
        self.assertEqual(hist_path.read_bytes(), good_bytes)
        self.assertEqual(len(fresh_torn.get_history(task_torn)), 2)

        # Complete final line with invalid JSON is also treated as torn tail.
        task_bad_tail = "task-bad-tail"
        self.create_task(task_bad_tail)
        self.board.dispatch(task_bad_tail)
        bad_tail_hist = self.board.task_dir(task_bad_tail) / "history.jsonl"
        good_tail = bad_tail_hist.read_bytes()
        with open(bad_tail_hist, "ab") as handle:
            handle.write(b"not json at all\n")
        fresh_bad_tail = Board(self.board_root, clock=fixed_clock)
        state_bad = fresh_bad_tail.get_task(task_bad_tail)
        self.assertEqual(state_bad["state"], "IN_PROGRESS")
        self.assertEqual(bad_tail_hist.read_bytes(), good_tail)

        # Middle corruption fails closed.
        task_mid = "task-mid-corrupt"
        self.create_task(task_mid)
        mid_spec = self.board.get_spec(task_mid)
        mid_spec["title"] = "Mid title"
        self.board.update_spec(task_mid, mid_spec)
        self.board.dispatch(task_mid)
        mid_dir = self.board.task_dir(task_mid)
        mid_hist = mid_dir / "history.jsonl"
        lines = mid_hist.read_bytes().splitlines(keepends=True)
        self.assertEqual(len(lines), 3)
        lines[1] = lines[1].replace(b"Mid title", b"Bad title")
        self.assertNotEqual(lines[1], mid_hist.read_bytes().splitlines(keepends=True)[1])
        mid_hist.write_bytes(b"".join(lines))
        fresh_mid = Board(self.board_root, clock=fixed_clock)
        with self.assertRaises(IntegrityError):
            fresh_mid.get_task(task_mid)

        # Hash chain mismatch on a valid JSON line fails closed.
        task_hash = "task-hash-corrupt"
        self.create_task(task_hash)
        self.board.dispatch(task_hash)
        hash_hist = self.board.task_dir(task_hash) / "history.jsonl"
        hash_lines = hash_hist.read_bytes().splitlines(keepends=True)
        hash_lines[1] = hash_lines[1].replace(b'"IN_PROGRESS"', b'"SPEC_READY"')
        hash_hist.write_bytes(b"".join(hash_lines))
        with self.assertRaises(IntegrityError):
            Board(self.board_root, clock=fixed_clock).get_task(task_hash)

        # state.json ahead of history fails closed.
        task_ahead = "task-ahead"
        self.create_task(task_ahead)
        ahead_dir = self.board.task_dir(task_ahead)
        ahead_state_path = ahead_dir / "state.json"
        env = json.loads(ahead_state_path.read_text(encoding="utf-8"))
        env["seq"] = env["seq"] + 5
        ahead_state_path.write_bytes(canonical_bytes(env))
        with self.assertRaises(IntegrityError):
            Board(self.board_root, clock=fixed_clock).get_task(task_ahead)

    # ------------------------------------------------------------------ validation

    def test_path_and_schema_validation_rejections(self):
        spec = make_spec("task-val", self.repo, self.base)
        validate_spec(spec)
        for bad_cwd in [
            "../x",
            "..",
            "/abs",
            "C:drive",
            "a\\b",
            "a//b",
            "a/./b",
            "a/",
        ]:
            candidate = copy.deepcopy(spec)
            candidate["acceptance_commands"][0]["cwd"] = bad_cwd
            with self.assertRaises(ValidationError, msg=bad_cwd):
                validate_spec(candidate)
        for bad_glob in ["../x", "/abs", "a\\b", "a//b", "[abc", "dir/"]:
            candidate = copy.deepcopy(spec)
            candidate["frozen_boundaries"]["paths"] = [bad_glob]
            with self.assertRaises(ValidationError, msg=bad_glob):
                validate_spec(candidate)
        candidate = copy.deepcopy(spec)
        candidate["acceptance_commands"] = [
            {"id": "a", "command": "true"},
            {"id": "a", "command": "true"},
        ]
        with self.assertRaises(ValidationError):
            validate_spec(candidate)
        candidate = copy.deepcopy(spec)
        candidate["acceptance_commands"][0]["id"] = "baseline-integrity"
        with self.assertRaises(ValidationError):
            validate_spec(candidate)
        candidate = copy.deepcopy(spec)
        candidate["acceptance_commands"][0]["timeout_seconds"] = 0
        with self.assertRaises(ValidationError):
            validate_spec(candidate)
        candidate = copy.deepcopy(spec)
        candidate["max_failed_rounds"] = 11
        with self.assertRaises(ValidationError):
            validate_spec(candidate)
        candidate = copy.deepcopy(spec)
        candidate["unknown_field"] = 1
        with self.assertRaises(ValidationError):
            validate_spec(candidate)
        candidate = copy.deepcopy(spec)
        candidate["schema_version"] = "1.0.0"
        with self.assertRaises(ValidationError):
            validate_spec(candidate)
        candidate = copy.deepcopy(spec)
        candidate["created_at"] = "2026-02-30T00:00:00Z"
        with self.assertRaises(ValidationError):
            validate_spec(candidate)
        candidate = copy.deepcopy(spec)
        candidate["created_at"] = "2026-12-18T12:00:00.123Z"
        with self.assertRaises(ValidationError):
            validate_spec(candidate)
        candidate = copy.deepcopy(spec)
        candidate["parent_task_id"] = "task-p"
        candidate["child_task_ids"] = ["task-c"]
        with self.assertRaises(ValidationError):
            validate_spec(candidate)

        artifact = self.artifact_for("task-val", {"out.txt": "ok\n"})
        validate_artifact(artifact)
        for bad_path in ["../x", "/abs", "C:drive", "a\\b", "a//b", "a/./b"]:
            candidate = copy.deepcopy(artifact)
            candidate["changed_files"] = [{"path": bad_path, "change_type": "added"}]
            with self.assertRaises(ValidationError, msg=bad_path):
                validate_artifact(candidate)
        candidate = copy.deepcopy(artifact)
        candidate["workspace"]["commit_sha"] = candidate["workspace"]["base_commit"]
        with self.assertRaises(ValidationError):
            validate_artifact(candidate)
        candidate = copy.deepcopy(artifact)
        candidate["changed_files"] = [{"path": "x.txt", "change_type": "renamed"}]
        with self.assertRaises(ValidationError):
            validate_artifact(candidate)
        candidate = copy.deepcopy(artifact)
        candidate["changed_files"] = [
            {"path": "x.txt", "change_type": "added", "old_path": "y.txt"}
        ]
        with self.assertRaises(ValidationError):
            validate_artifact(candidate)
        candidate = copy.deepcopy(artifact)
        candidate["changed_files"] = [
            {"path": "x.txt", "change_type": "added"},
            {"path": "x.txt", "change_type": "modified"},
        ]
        with self.assertRaises(ValidationError):
            validate_artifact(candidate)
        candidate = copy.deepcopy(artifact)
        candidate["artifacts"] = [{"path": "a.txt", "sha256": "bad"}]
        with self.assertRaises(ValidationError):
            validate_artifact(candidate)
        candidate = copy.deepcopy(artifact)
        candidate["extra"] = True
        with self.assertRaises(ValidationError):
            validate_artifact(candidate)

        # Board-level workspace mismatches.
        task_id = "task-ws-mismatch"
        self.create_task(task_id)
        self.board.dispatch(task_id)
        wrong_repo = copy.deepcopy(artifact)
        wrong_repo["task_id"] = task_id
        wrong_repo["artifact_id"] = "art-wrong-repo"
        wrong_repo["workspace"]["repo_root"] = str(self.tmp / "other-repo")
        with self.assertRaises(ValidationError):
            self.board.submit_artifact(task_id, wrong_repo)
        wrong_base = copy.deepcopy(artifact)
        wrong_base["task_id"] = task_id
        wrong_base["artifact_id"] = "art-wrong-base"
        wrong_base["workspace"]["base_commit"] = "1" * 40
        with self.assertRaises(ValidationError):
            self.board.submit_artifact(task_id, wrong_base)

        # State/verdict validators reject unknown fields.
        state = self.board.get_task(task_id)
        bad_state = copy.deepcopy(state)
        bad_state["unknown"] = 1
        with self.assertRaises(ValidationError):
            validate_state(bad_state)
        verdict = make_gate_verdict(task_id, "art-x", "att-x-r001-gate", 1)
        bad_verdict = copy.deepcopy(verdict)
        bad_verdict["extra"] = 1
        with self.assertRaises(ValidationError):
            validate_verdict(bad_verdict)
        bad_verdict = copy.deepcopy(verdict)
        bad_verdict["result"] = "PASS"
        bad_verdict["exit_code"] = 1
        with self.assertRaises(ValidationError):
            validate_verdict(bad_verdict)

    def test_child_reservation_and_link_validation(self):
        parent_id = "task-parent-res"
        child_id = "task-child-res"
        self.create_task(parent_id, children=[child_id])
        # Top-level create cannot steal a reserved child id.
        with self.assertRaises(ValidationError):
            self.create_task(child_id)
        # Another parent cannot reserve the same child id.
        with self.assertRaises(ValidationError):
            self.create_task("task-parent-other", children=[child_id])
        # Parent cannot list existing task or itself.
        with self.assertRaises(ValidationError):
            self.create_task("task-parent-self", children=["task-parent-self"])
        self.create_task("task-pass-existing")
        with self.assertRaises(ValidationError):
            self.create_task("task-parent-existing", children=["task-pass-existing"])
        # Missing parent, undeclared child, duplicate task id.
        with self.assertRaises(ValidationError):
            self.create_task(child_id, parent="task-missing-parent")
        with self.assertRaises(ValidationError):
            self.create_task("task-undeclared-child", parent=parent_id)
        self.create_task(child_id, parent=parent_id)
        with self.assertRaises(ValidationError):
            self.create_task(child_id, parent=parent_id)
        # Child cannot declare children (mutual exclusion).
        with self.assertRaises(ValidationError):
            spec = make_spec(
                "task-nested-child",
                self.repo,
                self.base,
                parent=parent_id,
                children=["task-grandchild"],
            )
            self.board.create_task(spec)
        # Missing declared child blocks parent dispatch.
        parent_missing = "task-parent-missing-child"
        self.create_task(parent_missing, children=["task-never-created"])
        with self.assertRaises(ValidationError):
            self.board.dispatch(parent_missing)
        # Terminal parent rejects new child creation.
        parent_terminal = "task-parent-terminal"
        children_t = ["task-child-t1", "task-child-t2"]
        self.create_task(parent_terminal, children=children_t)
        self.create_task(children_t[0], parent=parent_terminal)
        self.board.escalate(parent_terminal, "stop parent")
        with self.assertRaises(ValidationError):
            self.create_task(children_t[1], parent=parent_terminal)
        # Immutable links on update_spec.
        spec = self.board.get_spec(parent_id)
        changed = copy.deepcopy(spec)
        changed["child_task_ids"] = []
        del changed["child_task_ids"]
        with self.assertRaises(ValidationError):
            self.board.update_spec(parent_id, changed)

    def test_parent_submit_requires_all_children_done(self):
        parent_id = "task-parent-guard"
        child_a = "task-child-guard-a"
        child_b = "task-child-guard-b"
        self.create_task(
            parent_id,
            commands=[{"id": "ok", "command": "true"}],
            children=[child_a, child_b],
        )
        self.create_task(
            child_a,
            parent=parent_id,
            commands=[{"id": "has-a", "command": "test -f a.txt"}],
        )
        self.create_task(
            child_b,
            parent=parent_id,
            commands=[{"id": "has-b", "command": "test -f b.txt"}],
        )
        self.board.dispatch(parent_id)
        parent_artifact = self.artifact_for(
            parent_id, {"merged.txt": "m\n"}, artifact_id="art-parent-guard"
        )
        with self.assertRaises(InvalidTransition):
            self.board.submit_artifact(parent_id, parent_artifact)

        def developer(ctx):
            task = ctx["task"]
            state = ctx["state"]
            spec = ctx["spec"]
            round_num = state["round"]
            repo = Path(spec["workspace"]["repo_root"])
            base = spec["workspace"]["base_commit"]
            branch = f"dev-{task}-r{round_num}"
            changes = {"a.txt": "A\n"} if task == child_a else {"b.txt": "B\n"}
            commit, changed = make_commit(repo, base, branch, changes)
            return make_artifact(task, round_num, repo, base, branch, commit, changed)

        adapter = FakeAdapter(developer=developer)
        Dispatcher(self.board, adapter).run(child_a)
        self.assertEqual(self.board.get_task(child_a)["state"], "DONE")
        with self.assertRaises(InvalidTransition):
            self.board.submit_artifact(parent_id, parent_artifact)

    # ------------------------------------------------------------------ gate behavior

    def test_baseline_integrity_mismatches_and_infrastructure_error(self):
        task_id = "task-baseline"
        self.create_task(
            task_id,
            commands=[{"id": "ok", "command": "true"}],
            max_failed_rounds=1,
        )
        self.board.dispatch(task_id)
        artifact = self.artifact_for(task_id, {"out.txt": "ok\n"})
        wrong = copy.deepcopy(artifact)
        wrong["changed_files"] = []
        self.board.submit_artifact(task_id, wrong)
        state = GateRunner(self.board).run(task_id)
        self.assertEqual(state["state"], "BLOCKED_FOR_HUMAN")
        verdict_id = state["last_verdict_id"]
        verdict = self.board.get_verdict(task_id, verdict_id)
        self.assertEqual(verdict["exit_code"], 1)
        self.assertEqual(verdict["result"], "BLOCK")
        self.assertEqual(len(verdict["checks"]), 1)
        self.assertEqual(verdict["checks"][0]["id"], "baseline-integrity")
        self.assertEqual(verdict["checks"][0]["exit_code"], 1)

        # Branch ref not containing commit -> artifact handle failure exit 1.
        task2 = "task-baseline-branch"
        self.create_task(
            task2,
            commands=[{"id": "ok", "command": "true"}],
            max_failed_rounds=1,
        )
        self.board.dispatch(task2)
        good2 = self.artifact_for(task2, {"out.txt": "ok\n"})
        bad_branch = copy.deepcopy(good2)
        bad_branch["workspace"]["branch"] = "missing-branch-name"
        self.board.submit_artifact(task2, bad_branch)
        state2 = GateRunner(self.board).run(task2)
        verdict2 = self.board.get_verdict(task2, state2["last_verdict_id"])
        self.assertEqual(verdict2["checks"][0]["id"], "baseline-integrity")
        self.assertEqual(verdict2["checks"][0]["exit_code"], 1)

        # Unreadable commit object -> infrastructure exit 2 -> UNDECIDABLE block.
        task3 = "task-baseline-infra"
        self.create_task(task3, commands=[{"id": "ok", "command": "true"}])
        self.board.dispatch(task3)
        good3 = self.artifact_for(task3, {"out.txt": "ok\n"})
        bad_obj = copy.deepcopy(good3)
        bad_obj["workspace"]["commit_sha"] = "f" * 40
        self.board.submit_artifact(task3, bad_obj)
        state3 = GateRunner(self.board).run(task3)
        self.assertEqual(state3["state"], "BLOCKED_FOR_HUMAN")
        self.assertEqual(state3["failed_rounds"], 0)
        verdict3 = self.board.get_verdict(task3, state3["last_verdict_id"])
        self.assertEqual(verdict3["exit_code"], 2)
        self.assertEqual(verdict3["checks"][0]["id"], "baseline-integrity")
        self.assertEqual(verdict3["checks"][0]["exit_code"], 2)

    def test_frozen_boundary_rename_checks_both_paths(self):
        def run_rename_case(task_id, old_path, new_path, frozen_patterns, expected_hit):
            self.create_task(
                task_id,
                commands=[{"id": "ok", "command": "true"}],
                frozen=frozen_patterns,
                max_failed_rounds=1,
            )
            self.board.dispatch(task_id)
            artifact = self.artifact_for(
                task_id, {}, rename=[(old_path, new_path)]
            )
            self.board.submit_artifact(task_id, artifact)
            state = GateRunner(self.board).run(task_id)
            self.assertEqual(state["state"], "BLOCKED_FOR_HUMAN")
            verdict = self.board.get_verdict(task_id, state["last_verdict_id"])
            self.assertEqual(verdict["exit_code"], 1)
            self.assertEqual(len(verdict["checks"]), 1)
            check = verdict["checks"][0]
            self.assertEqual(check["id"], "frozen-boundaries")
            self.assertEqual(check["exit_code"], 1)
            self.assertIn(expected_hit, check["reason"])

        # Old path frozen, new path allowed.
        run_rename_case(
            "task-frozen-old",
            "frozen/source.txt",
            "allowed/moved-out.txt",
            ["frozen/**"],
            "frozen/source.txt",
        )
        # New path frozen, old path allowed.
        run_rename_case(
            "task-frozen-new",
            "allowed/move.txt",
            "frozen/moved-in.txt",
            ["frozen/**"],
            "frozen/moved-in.txt",
        )

    def test_glob_semantics_and_validation(self):
        self.assertTrue(glob_match("migrations/**", "migrations/a/b.txt"))
        self.assertTrue(glob_match("migrations/**", "migrations"))
        self.assertFalse(glob_match("migrations/*", "migrations/a/b.txt"))
        self.assertTrue(glob_match("src/*.py", "src/a.py"))
        self.assertFalse(glob_match("src/*.py", "src/a/b.py"))
        self.assertTrue(glob_match("a/**/b.txt", "a/b.txt"))
        self.assertTrue(glob_match("a/**/b.txt", "a/x/y/b.txt"))
        self.assertFalse(glob_match("Frozen/**", "frozen/a.txt"))
        self.assertTrue(glob_match("src/[ab].py", "src/a.py"))
        self.assertFalse(glob_match("src/[ab].py", "src/c.py"))
        for bad in ["../x", "/abs", "C:x", "a\\b", "a//b", "[abc", "a/./b", ""]:
            with self.assertRaises(ValidationError):
                validate_glob_pattern(bad)

    def test_gate_exit_normalization_timeout_and_clean_tree(self):
        # exit 3 -> normalized to 1 BLOCK with raw_exit_code 3.
        task_id = "task-exit3"
        self.create_task(
            task_id,
            commands=[{"id": "exit-three", "command": "exit 3"}],
            max_failed_rounds=1,
        )
        self.board.dispatch(task_id)
        artifact = self.artifact_for(task_id, {"out.txt": "ok\n"})
        self.board.submit_artifact(task_id, artifact)
        state = GateRunner(self.board).run(task_id)
        self.assertEqual(state["state"], "BLOCKED_FOR_HUMAN")
        verdict = self.board.get_verdict(task_id, state["last_verdict_id"])
        self.assertEqual(verdict["exit_code"], 1)
        check = verdict["checks"][0]
        self.assertEqual(check["id"], "exit-three")
        self.assertEqual(check["exit_code"], 1)
        self.assertEqual(check["raw_exit_code"], 3)
        self.assertIn("log", check)
        log_path = self.board.task_dir(task_id) / check["log"]["path"]
        self.assertTrue(log_path.is_file())
        self.assertEqual(sha256_hex(log_path.read_bytes()), check["log"]["sha256"])

        # exit 2 -> UNDECIDABLE, failed_rounds unchanged.
        task2 = "task-exit2"
        self.create_task(
            task2,
            commands=[{"id": "exit-two", "command": "exit 2"}],
            max_failed_rounds=2,
        )
        self.board.dispatch(task2)
        artifact2 = self.artifact_for(task2, {"out.txt": "ok\n"})
        self.board.submit_artifact(task2, artifact2)
        state2 = GateRunner(self.board).run(task2)
        self.assertEqual(state2["state"], "BLOCKED_FOR_HUMAN")
        self.assertEqual(state2["failed_rounds"], 0)
        verdict2 = self.board.get_verdict(task2, state2["last_verdict_id"])
        self.assertEqual(verdict2["exit_code"], 2)
        self.assertEqual(verdict2["checks"][0]["raw_exit_code"], 2)

        # Timeout -> normalized BLOCK, process group killed promptly.
        task3 = "task-timeout"
        self.create_task(
            task3,
            commands=[{"id": "slow", "command": "sleep 5", "timeout_seconds": 1}],
            max_failed_rounds=1,
        )
        self.board.dispatch(task3)
        artifact3 = self.artifact_for(task3, {"out.txt": "ok\n"})
        self.board.submit_artifact(task3, artifact3)
        start = time.monotonic()
        state3 = GateRunner(self.board).run(task3)
        elapsed = time.monotonic() - start
        self.assertLess(elapsed, 4.0)
        self.assertEqual(state3["state"], "BLOCKED_FOR_HUMAN")
        verdict3 = self.board.get_verdict(task3, state3["last_verdict_id"])
        self.assertEqual(verdict3["exit_code"], 1)
        check3 = verdict3["checks"][0]
        self.assertEqual(check3["id"], "slow")
        self.assertEqual(check3["exit_code"], 1)
        self.assertIn("timeout", check3["reason"])
        self.assertGreaterEqual(check3["duration_ms"], 500)

        # Gate runs in a clean tree: untracked file in user checkout is invisible.
        task4 = "task-clean-tree"
        (self.repo / "out.txt").write_text("untracked\n", encoding="utf-8")
        self.create_task(task4, max_failed_rounds=1)
        self.board.dispatch(task4)
        artifact4 = self.artifact_for(task4, {})
        self.board.submit_artifact(task4, artifact4)
        state4 = GateRunner(self.board).run(task4)
        self.assertEqual(state4["state"], "BLOCKED_FOR_HUMAN")
        verdict4 = self.board.get_verdict(task4, state4["last_verdict_id"])
        self.assertEqual(verdict4["exit_code"], 1)
        self.assertEqual(verdict4["checks"][0]["id"], "check-a")
        # cleanup untracked file for other operations on this repo
        (self.repo / "out.txt").unlink()

    def test_gate_controlled_environment(self):
        task_id = "task-env"
        self.create_task(
            task_id,
            commands=[
                {
                    "id": "env-check",
                    "command": (
                        'test "$AGENT_BLACKBOARD_TASK_ID" = "task-env" && '
                        'test "$AGENT_BLACKBOARD_ROUND" = "1" && '
                        'test "$AGENT_BLACKBOARD_ATTEMPT_ID" = "att-task-env-r001-gate" && '
                        'test "$LANG" = "C.UTF-8" && test -d "$HOME"'
                    ),
                }
            ],
        )
        self.board.dispatch(task_id)
        artifact = self.artifact_for(task_id, {"out.txt": "ok\n"})
        self.board.submit_artifact(task_id, artifact)
        state = GateRunner(self.board).run(task_id)
        self.assertEqual(state["state"], "VERIFYING")

    def test_gate_git_metadata_default_off_and_opt_in_synthetic_git(self):
        # schema/validation opt-in boolean, default false.
        plain_spec = make_spec("task-git-default", self.repo, self.base)
        validate_spec(plain_spec)
        self.assertIs(normalize_spec(plain_spec)["gate_git_metadata"], False)
        enabled_spec = make_spec(
            "task-git-enabled", self.repo, self.base, gate_git_metadata=True
        )
        validate_spec(enabled_spec)
        bad_spec = make_spec("task-git-bad", self.repo, self.base)
        bad_spec["gate_git_metadata"] = "true"
        with self.assertRaises(ValidationError):
            validate_spec(bad_spec)

        # Host repo has a remote and a second branch commit.
        run_git(
            self.repo,
            "remote",
            "add",
            "origin",
            "https://example.invalid/repo.git",
        )

        # Default: clean archive has no .git at all.
        task_default = "task-git-default-run"
        self.create_task(
            task_default,
            commands=[{"id": "no-git", "command": "test ! -e .git"}],
        )
        self.board.dispatch(task_default)
        artifact = self.artifact_for(task_default, {"out.txt": "ok\n"})
        self.board.submit_artifact(task_default, artifact)
        state = GateRunner(self.board).run(task_default)
        self.assertEqual(state["state"], "VERIFYING")

        # Opt-in: fresh single-commit synthetic .git for the snapshot tree only.
        task_enabled = "task-git-enabled-run"
        self.create_task(
            task_enabled,
            gate_git_metadata=True,
            commands=[
                {
                    "id": "synthetic-git",
                    "command": (
                        'test -d .git && '
                        'test "$(git rev-list --all --count)" = "1" && '
                        'test "$(git rev-list --count HEAD)" = "1" && '
                        'test -z "$(git remote)" && '
                        'test "$(git log -1 --format=%s)" = "synthetic snapshot" && '
                        'test "$(git rev-parse HEAD^{tree})" = "$(git write-tree)" && '
                        'test "$(git status --porcelain)" = "" && '
                        'test ! -e .git/objects/info/alternates && '
                        'test ! -e history.jsonl && test ! -e state.json'
                    ),
                }
            ],
        )
        self.board.dispatch(task_enabled)
        artifact2 = self.artifact_for(task_enabled, {"out.txt": "ok\n"})
        self.board.submit_artifact(task_enabled, artifact2)
        state2 = GateRunner(self.board).run(task_enabled)
        self.assertEqual(state2["state"], "VERIFYING")

        # Snapshot files matched by the snapshot's own .gitignore must still be
        # represented in the synthetic single commit.
        task_ignored = "task-git-enabled-ignored"
        self.create_task(
            task_ignored,
            gate_git_metadata=True,
            commands=[
                {
                    "id": "ignored-file-committed",
                    "command": (
                        'test -f ignored.txt && '
                        'git ls-files --error-unmatch ignored.txt && '
                        'test "$(git show HEAD:ignored.txt)" = "kept"'
                    ),
                }
            ],
        )
        self.board.dispatch(task_ignored)
        artifact3 = self.artifact_for(
            task_ignored,
            {".gitignore": "ignored.txt\n", "ignored.txt": "kept\n"},
        )
        self.board.submit_artifact(task_ignored, artifact3)
        state3 = GateRunner(self.board).run(task_ignored)
        self.assertEqual(state3["state"], "VERIFYING")

    def test_task_locks_cover_parent_and_existing_children(self):
        parent_id = "task-lock-parent"
        child_a = "task-lock-child-a"
        child_b = "task-lock-child-b"
        self.create_task(parent_id, children=[child_b, child_a])
        self.create_task(child_a, parent=parent_id)
        self.create_task(child_b, parent=parent_id)
        contender = Board(
            self.board_root, clock=fixed_clock, lock_timeout=0.05
        )
        with self.board._acquire_task_locks(parent_id):
            for target in (parent_id, child_a, child_b):
                with self.assertRaises(LockTimeout):
                    with contender._acquire_locks([target]):
                        pass
        # All locks are released on exit.
        with contender._acquire_task_locks(parent_id):
            pass

    def test_task_lock_targets_recomputed_under_parent_lock(self):
        parent_id = "task-lock-recheck"
        child_id = "task-lock-recheck-child"
        self.create_task(parent_id, children=[child_id])
        self.create_task(child_id, parent=parent_id)
        calls: list[str] = []
        real = self.board._existing_child_lock_targets_locked

        def stale_first(task_id):
            calls.append(task_id)
            if len(calls) == 1:
                # Simulate a child appearing after an unsafe pre-lock read.
                return []
            return real(task_id)

        contender = Board(
            self.board_root, clock=fixed_clock, lock_timeout=0.05
        )
        with mock.patch.object(
            self.board,
            "_existing_child_lock_targets_locked",
            side_effect=stale_first,
        ):
            with self.board._acquire_task_locks(parent_id):
                with self.assertRaises(LockTimeout):
                    with contender._acquire_locks([child_id]):
                        pass
        # Stale read, recheck, then recomputed read + final recheck.
        self.assertGreaterEqual(len(calls), 4)

    def test_synthetic_gate_pass_verdict_rejected(self):
        task_id = "task-forged-gate"
        self.create_task(task_id, commands=[{"id": "ok", "command": "true"}])
        self.board.dispatch(task_id)
        artifact = self.artifact_for(task_id, {"out.txt": "ok\n"})
        self.board.submit_artifact(task_id, artifact)
        spec = self.board.get_spec(task_id)
        task_dir = self.board.task_dir(task_id)
        for check_id in ("baseline-integrity", "frozen-boundaries"):
            forged = make_gate_verdict(
                task_id,
                artifact["artifact_id"],
                f"att-{task_id}-r001-gate",
                1,
                exit_code=0,
                checks=[{"id": check_id, "exit_code": 0}],
                verdict_id=f"v-forged-{check_id}",
            )
            with self.assertRaises(ValidationError):
                validate_verdict_aggregate(spec, forged, task_dir)
            with self.assertRaises(ValidationError):
                self.board.record_verdict(task_id, forged)
        self.assertEqual(self.board.get_task(task_id)["state"], "GATE_CHECKING")

    def test_gate_aggregate_consistency_and_log_escape(self):
        spec = make_spec(
            "task-agg",
            self.repo,
            self.base,
            commands=[
                {"id": "a", "command": "true"},
                {"id": "b", "command": "true"},
                {"id": "c", "command": "true"},
            ],
        )
        task_dir = self.tmp / "agg-task"
        logs_dir = task_dir / "logs"
        logs_dir.mkdir(parents=True)
        log_file = logs_dir / "ok.log"
        log_file.write_text("hello\n", encoding="utf-8")
        log_sha = sha256_hex(log_file.read_bytes())
        outside = self.tmp / "outside.log"
        outside.write_text("outside\n", encoding="utf-8")
        symlink_made = False
        try:
            os.symlink(outside, task_dir / "link.log")
            symlink_made = True
        except OSError:
            symlink_made = False

        def gate(checks, exit_code=0, verdict_id="v-agg-1"):
            return {
                "schema_version": "1.0.0",
                "verdict_id": verdict_id,
                "task_id": "task-agg",
                "artifact_id": "art-agg",
                "attempt_id": "att-task-agg-r001-gate",
                "round": 1,
                "stage": "gate",
                "exit_code": exit_code,
                "result": {0: "PASS", 1: "BLOCK", 2: "UNDECIDABLE"}[exit_code],
                "reason": "aggregate test",
                "produced_by": "gate_runner",
                "created_at": FIXED_TS,
                "checks": checks,
            }

        valid_fail = gate(
            [
                {"id": "a", "exit_code": 0, "log": {"path": "logs/ok.log", "sha256": log_sha}},
                {"id": "b", "exit_code": 1},
            ],
            1,
        )
        validate_verdict_aggregate(spec, valid_fail, task_dir)
        valid_pass = gate(
            [{"id": cid, "exit_code": 0} for cid in ("a", "b", "c")], 0
        )
        validate_verdict_aggregate(spec, valid_pass, task_dir)
        valid_synthetic = gate(
            [{"id": "baseline-integrity", "exit_code": 2}], 2
        )
        validate_verdict_aggregate(spec, valid_synthetic, task_dir)
        valid_frozen = gate(
            [{"id": "frozen-boundaries", "exit_code": 1}], 1
        )
        validate_verdict_aggregate(spec, valid_frozen, task_dir)

        invalid_cases = [
            gate([{"id": "a", "exit_code": 0}, {"id": "c", "exit_code": 1}], 1),
            gate(
                [
                    {"id": "a", "exit_code": 0},
                    {"id": "a", "exit_code": 1},
                ],
                1,
            ),
            gate(
                [
                    {"id": "a", "exit_code": 0},
                    {"id": "b", "exit_code": 1},
                ],
                0,
            ),
            gate([{"id": "a", "exit_code": 0}, {"id": "b", "exit_code": 0}], 0),
            gate(
                [
                    {"id": "a", "exit_code": 0},
                    {"id": "b", "exit_code": 0},
                    {"id": "c", "exit_code": 1},
                ],
                0,
            ),
            gate([{"id": "baseline-integrity", "exit_code": 0}], 0),
            gate([{"id": "frozen-boundaries", "exit_code": 0}], 0),
            gate(
                [
                    {"id": "baseline-integrity", "exit_code": 1},
                    {"id": "frozen-boundaries", "exit_code": 1},
                ],
                1,
            ),
            gate(
                [
                    {"id": "a", "exit_code": 0},
                    {"id": "frozen-boundaries", "exit_code": 1},
                ],
                1,
            ),
            gate(
                [
                    {
                        "id": "a",
                        "exit_code": 1,
                        "log": {"path": "../outside.log"},
                    }
                ],
                1,
            ),
            gate(
                [
                    {
                        "id": "a",
                        "exit_code": 1,
                        "log": {"path": "logs/missing.log", "sha256": "0" * 64},
                    }
                ],
                1,
            ),
            gate(
                [
                    {
                        "id": "a",
                        "exit_code": 1,
                        "log": {"path": "logs/ok.log", "sha256": "0" * 64},
                    }
                ],
                1,
            ),
        ]
        if symlink_made:
            invalid_cases.append(
                gate(
                    [
                        {
                            "id": "a",
                            "exit_code": 1,
                            "log": {"path": "link.log", "sha256": log_sha},
                        }
                    ],
                    1,
                )
            )
        for idx, bad in enumerate(invalid_cases):
            with self.assertRaises(ValidationError, msg=f"gate invalid case {idx}"):
                validate_verdict_aggregate(spec, bad, task_dir)

        def verify(checks, exit_code, verdict_id="v-agg-verify"):
            return {
                "schema_version": "1.0.0",
                "verdict_id": verdict_id,
                "task_id": "task-agg",
                "artifact_id": "art-agg",
                "attempt_id": "att-task-agg-r001-verify",
                "round": 1,
                "stage": "verify",
                "exit_code": exit_code,
                "result": {0: "PASS", 1: "BLOCK", 2: "UNDECIDABLE"}[exit_code],
                "reason": "verify aggregate test",
                "produced_by": "independent_subagent",
                "producer_session_id": "sess-agg",
                "created_at": FIXED_TS,
                "checks": checks,
            }

        validate_verdict_aggregate(
            spec,
            verify(
                [
                    {"id": "independent-verify", "exit_code": 0},
                    {"id": "extra-check", "exit_code": 0},
                ],
                0,
            ),
            task_dir,
        )
        validate_verdict_aggregate(
            spec,
            verify(
                [
                    {"id": "first", "exit_code": 1},
                    {"id": "second", "exit_code": 2},
                ],
                1,
            ),
            task_dir,
        )
        for bad_verify in [
            verify(
                [
                    {"id": "first", "exit_code": 1},
                    {"id": "second", "exit_code": 2},
                ],
                2,
            ),
            verify([{"id": "independent-verify", "exit_code": 0}], 1),
            verify([{"id": "independent-verify", "exit_code": 1}], 0),
            verify(
                [
                    {"id": "same", "exit_code": 0},
                    {"id": "same", "exit_code": 0},
                ],
                0,
            ),
        ]:
            with self.assertRaises(ValidationError):
                validate_verdict_aggregate(spec, bad_verify, task_dir)

    def test_verify_duplicate_check_ids_rejected_by_board(self):
        task_id = "task-verify-dup"
        self.create_task(task_id)
        self.board.dispatch(task_id)
        artifact = self.artifact_for(task_id, {"out.txt": "ok\n"})
        self.board.submit_artifact(task_id, artifact)
        state = GateRunner(self.board).run(task_id)
        self.assertEqual(state["state"], "VERIFYING")
        bad_verdict = make_verify_verdict(
            task_id,
            artifact,
            state["active_attempt_id"],
            state["round"],
            checks=[
                {"id": "independent-verify", "exit_code": 0},
                {"id": "independent-verify", "exit_code": 0},
            ],
        )
        with self.assertRaises(ValidationError):
            self.board.record_verdict(task_id, bad_verdict)
        missing_session = make_verify_verdict(
            task_id, artifact, state["active_attempt_id"], state["round"]
        )
        del missing_session["producer_session_id"]
        with self.assertRaises(ValidationError):
            self.board.record_verdict(task_id, missing_session)

    # ------------------------------------------------------------------ brief/notifications/adapters

    def test_brief_length_and_whitespace(self):
        short = format_brief("DONE", "task-abc")
        self.assertIn("DONE", short)
        self.assertIn("task-abc", short)
        self.assertLessEqual(len(short), 150)
        long_reason = ("multi\n   line\t reason " * 30).strip()
        long_brief = format_brief("BLOCKED_FOR_HUMAN", "task-abc", long_reason)
        self.assertLessEqual(len(long_brief), 150)
        self.assertEqual(len(long_brief), 148)
        self.assertTrue(long_brief.endswith("…"))
        self.assertNotIn("\n", long_brief)
        self.assertNotIn("  ", long_brief)
        self.assertIn("BLOCKED_FOR_HUMAN", long_brief)
        self.assertIn("task-abc", long_brief)
        collapsed = format_brief("BLOCKED_FOR_HUMAN", "task-x", "  a\n b  c ")
        self.assertIn("a b c", collapsed)

    def test_notification_pending_survives_restart_and_retry(self):
        task_id = "task-notify"
        self.create_task(task_id)
        self.board.dispatch(task_id)
        artifact = self.artifact_for(task_id, {"out.txt": "ok\n"})
        self.board.submit_artifact(task_id, artifact)
        state = GateRunner(self.board).run(task_id)
        self.assertEqual(state["state"], "VERIFYING")
        verify_verdict = make_verify_verdict(
            task_id, artifact, state["active_attempt_id"], state["round"]
        )
        done_state = self.board.record_verdict(task_id, verify_verdict)
        self.assertEqual(done_state["state"], "DONE")
        self.assertTrue(done_state["notification"]["pending"])
        event_id = done_state["notification"]["event_id"]
        seq_terminal = done_state["seq"]

        adapter = FakeAdapter()
        adapter.fail_notify_remaining = 1
        dispatcher = Dispatcher(self.board, adapter)
        failed_state = dispatcher.run(task_id)
        self.assertEqual(failed_state["state"], "DONE")
        self.assertTrue(failed_state["notification"]["pending"])
        self.assertEqual(failed_state["seq"], seq_terminal)
        self.assertEqual(len(adapter.notifications), 1)
        self.assertEqual(len(adapter.delivered), 0)

        fresh_board = Board(self.board_root, clock=fixed_clock)
        pending_state = fresh_board.get_task(task_id)
        self.assertTrue(pending_state["notification"]["pending"])
        adapter2 = FakeAdapter()
        dispatcher2 = Dispatcher(fresh_board, adapter2)
        final_state = dispatcher2.run(task_id)
        self.assertFalse(final_state["notification"]["pending"])
        self.assertEqual(final_state["seq"], seq_terminal + 1)
        self.assertEqual(len(adapter2.notifications), 1)
        self.assertEqual(adapter2.notifications[0]["event_id"], event_id)
        self.assertEqual(len(adapter2.delivered), 1)
        events = [r["event"] for r in fresh_board.get_history(task_id)]
        self.assertEqual(events[-1], "NOTIFY_ACK")
        # Third run does not notify again.
        state_again = dispatcher2.run(task_id)
        self.assertEqual(state_again["seq"], final_state["seq"])
        self.assertEqual(len(adapter2.notifications), 1)
        # mark_notified validation and idempotence.
        with self.assertRaises(ValidationError):
            fresh_board.mark_notified(task_id, "wrong-event-id")
        idempotent = fresh_board.mark_notified(task_id, event_id)
        self.assertEqual(idempotent["seq"], final_state["seq"])

    def test_circuit_breaker_bounds(self):
        self.assertEqual(breaker_decide(0, 2), "RETRY")
        self.assertEqual(breaker_decide(1, 2), "RETRY")
        self.assertEqual(breaker_decide(2, 2), "BLOCK")
        self.assertEqual(breaker_decide(3, 2), "BLOCK")
        with self.assertRaises(ValidationError):
            breaker_decide(-1, 2)
        with self.assertRaises(ValidationError):
            breaker_decide(1, 0)
        with self.assertRaises(ValidationError):
            breaker_decide(True, 2)

    def test_codync_outreach_ledger_at_most_once(self):
        ledger = self.tmp / "outreach-ledger.jsonl"
        stale_state = {"task_id": "task-x", "state": "DONE"}

        # Clean failure: ledger is written before transport; retry skips transport.
        calls = []
        sent_payloads = []

        def fail_send(payload):
            calls.append(payload)
            # Ledger must already contain the event before transport is invoked.
            ledger_text = ledger.read_text(encoding="utf-8")
            self.assertIn(payload["event_id"], ledger_text)
            raise RuntimeError("network down")

        adapter = CodyncOutreachAdapter(send_brief=fail_send, ledger_path=ledger)
        with self.assertRaises(DeliveryUncertain):
            adapter.notify_human("evt-1", "task-x", stale_state, "brief one")
        self.assertEqual(len(calls), 1)
        self.assertIsNone(
            adapter.notify_human("evt-1", "task-x", stale_state, "brief one")
        )
        self.assertEqual(len(calls), 1)
        rows = [
            json.loads(line)
            for line in ledger.read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]
        self.assertEqual([row["event_id"] for row in rows], ["evt-1"])
        self.assertIn("at", rows[0])

        # Accept-then-raise is also at-most-once.
        accepted = []

        def accept_then_raise(payload):
            accepted.append(payload)
            raise RuntimeError("timeout after accept")

        adapter2 = CodyncOutreachAdapter(
            send_brief=accept_then_raise, ledger_path=ledger
        )
        with self.assertRaises(DeliveryUncertain):
            adapter2.notify_human("evt-2", "task-x", stale_state, "brief two")
        self.assertIsNone(
            adapter2.notify_human("evt-2", "task-x", stale_state, "brief two")
        )
        self.assertEqual(len(accepted), 1)

        # Payload fields.
        payloads = []

        def capture(payload):
            payloads.append(payload)

        adapter3 = CodyncOutreachAdapter(send_brief=capture, ledger_path=ledger)
        adapter3.notify_human("evt-3", "task-y", stale_state, "stable brief")
        self.assertEqual(
            set(payloads[0].keys()), {"event_id", "task_id", "state", "brief"}
        )
        self.assertEqual(payloads[0]["event_id"], "evt-3")
        self.assertEqual(payloads[0]["task_id"], "task-y")
        self.assertEqual(payloads[0]["state"], stale_state)
        self.assertEqual(payloads[0]["brief"], "stable brief")

        # Pre-populated ledger simulates a crash after ledger append: no transport.
        prepop = self.tmp / "prepop-ledger.jsonl"
        prepop.write_text(
            json.dumps({"event_id": "evt-pre", "at": FIXED_TS}) + "\n",
            encoding="utf-8",
        )
        prepop_calls = []
        adapter4 = CodyncOutreachAdapter(
            send_brief=lambda payload: prepop_calls.append(payload),
            ledger_path=prepop,
        )
        self.assertIsNone(
            adapter4.notify_human("evt-pre", "task-z", stale_state, "brief")
        )
        self.assertEqual(prepop_calls, [])

        # Concurrent same event_id: transport is invoked exactly once.
        conc_ledger = self.tmp / "conc-ledger.jsonl"
        conc_lock = threading.Lock()
        conc_calls = []
        barrier = threading.Barrier(2)

        def slow_send(payload):
            with conc_lock:
                conc_calls.append(payload["event_id"])
            time.sleep(0.15)

        adapter5 = CodyncOutreachAdapter(
            send_brief=slow_send, ledger_path=conc_ledger
        )
        errors = []

        def worker():
            try:
                barrier.wait(timeout=5)
                adapter5.notify_human("evt-conc", "task-c", stale_state, "brief")
            except Exception as exc:  # pragma: no cover
                errors.append(exc)

        threads = [threading.Thread(target=worker) for _ in range(2)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=5)
        self.assertEqual(errors, [])
        self.assertEqual(conc_calls, ["evt-conc"])
        conc_rows = [
            json.loads(line)
            for line in conc_ledger.read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]
        self.assertEqual([row["event_id"] for row in conc_rows], ["evt-conc"])

        # External command transport and delegate behavior.
        out_file = self.tmp / "cmd-payload.json"
        script = self.tmp / "transport.py"
        script.write_text(
            "import json, sys\n"
            "payload = json.load(sys.stdin)\n"
            f"open({str(out_file)!r}, 'w', encoding='utf-8').write(json.dumps(payload))\n",
            encoding="utf-8",
        )
        cmd_ledger = self.tmp / "cmd-ledger.jsonl"
        adapter6 = CodyncOutreachAdapter(
            command=[sys.executable, str(script)], ledger_path=cmd_ledger
        )
        adapter6.notify_human("evt-cmd", "task-cmd", stale_state, "cmd brief")
        cmd_payload = json.loads(out_file.read_text(encoding="utf-8"))
        self.assertEqual(cmd_payload["event_id"], "evt-cmd")
        self.assertEqual(cmd_payload["brief"], "cmd brief")

        delegate = FakeAdapter()
        adapter7 = CodyncOutreachAdapter(delegate=delegate)
        with self.assertRaises(NotImplementedError):
            CodyncOutreachAdapter().spawn_subagent(
                "developer", task="t", state={"round": 1}, attempt_id="a"
            )
        self.assertIs(adapter7.delegate, delegate)

    def test_default_board_root_and_repo_guard(self):
        fake_home = self.tmp / "home"
        one = self.tmp / "one" / "work"
        two = self.tmp / "two" / "work"
        one.mkdir(parents=True)
        two.mkdir(parents=True)
        original_cwd = os.getcwd()
        try:
            with mock.patch.dict(
                os.environ,
                {"HOME": str(fake_home), "AGENT_BLACKBOARD_PROJECT": ""},
                clear=False,
            ):
                os.chdir(one)
                board_one = Board(clock=fixed_clock)
                os.chdir(two)
                board_two = Board(clock=fixed_clock)
                self.assertNotEqual(board_one.root, board_two.root)
                for board in (board_one, board_two):
                    self.assertEqual(
                        board.root.parent,
                        fake_home / ".agent-blackboard" / "boards",
                    )
                    self.assertTrue(board.root.name.startswith("work-"))
                    suffix = board.root.name.rsplit("-", 1)[1]
                    self.assertEqual(len(suffix), 8)
                    self.assertRegex(suffix, r"^[0-9a-f]{8}$")
                    self.assertFalse(
                        board.root.resolve().is_relative_to(one.resolve())
                    )
                    self.assertFalse(
                        board.root.resolve().is_relative_to(two.resolve())
                    )
                # Project sanitization and default fallback.
                self.assertEqual(
                    Board(project="../evil", clock=fixed_clock).root.name, "default"
                )
                self.assertEqual(
                    Board(project="bad name!", clock=fixed_clock).root.name,
                    "bad-name-",
                )
                self.assertEqual(
                    Board(project="", clock=fixed_clock).root.name, "default"
                )
                self.assertEqual(
                    Board(project="..", clock=fixed_clock).root.name, "default"
                )
                os.environ["AGENT_BLACKBOARD_PROJECT"] = "env-proj"
                self.assertEqual(
                    Board(clock=fixed_clock).root.name, "env-proj"
                )
        finally:
            os.chdir(original_cwd)

        # Board root inside repo is rejected by create_task.
        inside_root = self.repo / ".blackboard"
        board_inside = Board(inside_root, clock=fixed_clock)
        spec = make_spec("task-inside", self.repo, self.base)
        with self.assertRaises(ValidationError):
            board_inside.create_task(spec)
        # Explicit root outside repo is accepted.
        explicit = Board(self.tmp / "explicit-board", clock=fixed_clock)
        created = explicit.create_task(make_spec("task-explicit", self.repo, self.base))
        self.assertEqual(created["state"], "SPEC_READY")

    def test_cli_adapter_payload_outbox_and_errors(self):
        task_id = "task-cli"
        self.create_task(task_id)
        spec = self.board.get_spec(task_id)
        state = self.board.dispatch(task_id)
        payload_out = self.tmp / "cli-payload.json"
        script = self.tmp / "cli_echo.py"
        script.write_text(
            "import json, os, sys\n"
            "payload = json.load(sys.stdin)\n"
            "open(sys.argv[1], 'w', encoding='utf-8').write(json.dumps({'payload': payload, 'cwd': os.getcwd()}))\n"
            "print(json.dumps({'ok': True}))\n",
            encoding="utf-8",
        )
        outbox = self.tmp / "outbox" / "notifications.jsonl"
        adapter = CLIAdapter(
            developer_cmd=[sys.executable, str(script), str(payload_out)],
            verifier_cmd=[sys.executable, str(script), str(payload_out)],
            outbox_path=outbox,
            timeout=30,
        )
        result = adapter.spawn_subagent(
            "developer",
            task=task_id,
            state=state,
            attempt_id=state["active_attempt_id"],
            spec=spec,
        )
        self.assertEqual(result, {"ok": True})
        recorded = json.loads(payload_out.read_text(encoding="utf-8"))
        payload = recorded["payload"]
        self.assertEqual(payload["role"], "developer")
        self.assertEqual(payload["task"], task_id)
        self.assertEqual(payload["task_id"], task_id)
        self.assertEqual(payload["attempt_id"], state["active_attempt_id"])
        self.assertEqual(payload["spec"]["task_id"], task_id)
        self.assertEqual(
            Path(recorded["cwd"]).resolve(), self.repo.resolve()
        )

        sandbox = self.tmp / "sandbox"
        sandbox.mkdir()
        artifact = make_artifact(
            task_id, 1, self.repo, self.base, "dev-branch", "2" * 40, [], summary="secret"
        )
        adapter.spawn_subagent(
            "verifier",
            task=task_id,
            state=state,
            attempt_id="att-task-cli-r001-verify",
            sandbox_dir=str(sandbox),
            spec=spec,
            artifact=artifact,
        )
        recorded_v = json.loads(payload_out.read_text(encoding="utf-8"))
        self.assertEqual(recorded_v["payload"]["role"], "verifier")
        self.assertEqual(
            Path(recorded_v["cwd"]).resolve(), sandbox.resolve()
        )
        self.assertEqual(recorded_v["payload"]["artifact"]["artifact_id"], artifact["artifact_id"])
        self.assertNotIn("summary", recorded_v["payload"]["artifact"])

        notify_state = {"task_id": task_id, "state": "DONE"}
        adapter.notify_human("evt-a", task_id, notify_state, "brief a")
        adapter.notify_human("evt-b", task_id, notify_state, "brief b")
        lines = outbox.read_text(encoding="utf-8").splitlines()
        self.assertEqual(len(lines), 2)
        first = json.loads(lines[0])
        self.assertEqual(
            set(first.keys()), {"event_id", "task_id", "state", "brief"}
        )
        self.assertEqual(first["event_id"], "evt-a")
        self.assertEqual(first["task_id"], task_id)
        self.assertEqual(first["state"], notify_state)
        self.assertEqual(first["brief"], "brief a")
        raw = outbox.read_bytes()
        self.assertFalse(raw.startswith(b"\xef\xbb\xbf"))
        self.assertNotIn(b"\r\n", raw)

        # String command form.
        payload_out2 = self.tmp / "cli-payload2.json"
        adapter_str = CLIAdapter(
            developer_cmd=f"{sys.executable} {script} {payload_out2}"
        )
        self.assertEqual(
            adapter_str.spawn_subagent(
                "developer",
                task=task_id,
                state=state,
                attempt_id=state["active_attempt_id"],
                spec=spec,
            ),
            {"ok": True},
        )
        self.assertTrue(payload_out2.is_file())

        # Non-zero command and invalid JSON raise RuntimeError with stderr.
        failing = CLIAdapter(
            developer_cmd=[
                sys.executable,
                "-c",
                "import sys; sys.stderr.write('boom'); sys.exit(2)",
            ]
        )
        with self.assertRaises(RuntimeError) as ctx:
            failing.spawn_subagent(
                "developer",
                task=task_id,
                state=state,
                attempt_id="att-x",
                spec=spec,
            )
        self.assertIn("boom", str(ctx.exception))
        bad_json = CLIAdapter(
            developer_cmd=[sys.executable, "-c", "print('not json')"]
        )
        with self.assertRaises(RuntimeError):
            bad_json.spawn_subagent(
                "developer",
                task=task_id,
                state=state,
                attempt_id="att-x",
                spec=spec,
            )
        with self.assertRaises(NotImplementedError):
            adapter.ask_decision(question="?")
        # notify_cmd may succeed without printing JSON.
        notify_out = self.tmp / "notify-cmd.json"
        notify_script = self.tmp / "notify_cmd.py"
        notify_script.write_text(
            "import json, sys\n"
            "payload = json.load(sys.stdin)\n"
            f"open({str(notify_out)!r}, 'w', encoding='utf-8').write(json.dumps(payload))\n",
            encoding="utf-8",
        )
        notify_adapter = CLIAdapter(
            notify_cmd=[sys.executable, str(notify_script)],
            outbox_path=self.tmp / "unused-outbox.jsonl",
        )
        notify_adapter.notify_human("evt-cmd", task_id, notify_state, "cmd brief")
        recorded_notify = json.loads(notify_out.read_text(encoding="utf-8"))
        self.assertEqual(recorded_notify["event_id"], "evt-cmd")
        self.assertEqual(recorded_notify["brief"], "cmd brief")

    def test_fan_in_conflict_escalates_parent(self):
        parent_id = "task-parent-conflict"
        child_a = "task-conflict-a"
        child_b = "task-conflict-b"
        self.create_task(
            parent_id,
            commands=[{"id": "ok", "command": "true"}],
            children=[child_a, child_b],
        )
        self.create_task(
            child_a,
            parent=parent_id,
            commands=[{"id": "has", "command": "test -f shared.txt"}],
        )
        self.create_task(
            child_b,
            parent=parent_id,
            commands=[{"id": "has", "command": "test -f shared.txt"}],
        )

        def developer(ctx):
            task = ctx["task"]
            state = ctx["state"]
            spec = ctx["spec"]
            round_num = state["round"]
            repo = Path(spec["workspace"]["repo_root"])
            base = spec["workspace"]["base_commit"]
            branch = f"dev-{task}-r{round_num}"
            content = "A\n" if task == child_a else "B\n"
            commit, changed = make_commit(
                repo, base, branch, {"shared.txt": content}
            )
            return make_artifact(task, round_num, repo, base, branch, commit, changed)

        adapter = FakeAdapter(developer=developer)
        state = Dispatcher(self.board, adapter).run(parent_id)
        self.assertEqual(state["state"], "BLOCKED_FOR_HUMAN")
        self.assertIn("fan-in merge conflict", state["blocked_reason"])
        self.assertEqual(self.board.get_task(child_a)["state"], "DONE")
        self.assertEqual(self.board.get_task(child_b)["state"], "DONE")
        events = [r["event"] for r in self.board.get_history(parent_id)]
        self.assertIn("ESCALATE", events)
        self.assertNotIn("SUBMIT_ARTIFACT", events)
        worktrees = run_git(self.repo, "worktree", "list", "--porcelain").stdout.decode()
        self.assertNotIn("agent-blackboard-fanin", worktrees)
        parent_notifications = [n for n in adapter.delivered if n["task_id"] == parent_id]
        self.assertEqual(len(parent_notifications), 1)

    # ------------------------------------------------------------------ schemas / format

    def test_schema_validation_with_jsonschema(self):
        try:
            import jsonschema
            from jsonschema import Draft202012Validator
        except ImportError:
            self.skipTest("jsonschema is not installed")
        schema_paths = {
            "spec": ROOT / "schema" / "spec.schema.json",
            "artifact": ROOT / "schema" / "artifact.schema.json",
            "verdict": ROOT / "schema" / "verdict.schema.json",
            "state": ROOT / "core" / "schemas" / "state.schema.json",
            "history": ROOT / "core" / "schemas" / "history-event.schema.json",
        }
        schemas = {
            name: json.loads(path.read_text(encoding="utf-8"))
            for name, path in schema_paths.items()
        }
        for schema in schemas.values():
            Draft202012Validator.check_schema(schema)

        def make_validator(schema):
            try:
                from referencing import Registry, Resource

                registry = Registry().with_resources(
                    [
                        (s["$id"], Resource.from_contents(s))
                        for s in schemas.values()
                    ]
                )
                return Draft202012Validator(schema, registry=registry)
            except ImportError:  # pragma: no cover
                resolver = jsonschema.RefResolver.from_schema(
                    schema,
                    store={s["$id"]: s for s in schemas.values()},
                )
                return Draft202012Validator(schema, resolver=resolver)

        task_id = "task-schema"
        self.create_task(task_id)
        adapter = FakeAdapter()
        Dispatcher(self.board, adapter).run(task_id)
        task_dir = self.board.task_dir(task_id)
        make_validator(schemas["spec"]).validate(
            json.loads((task_dir / "spec.json").read_text(encoding="utf-8"))
        )
        state_envelope = json.loads(
            (task_dir / "state.json").read_text(encoding="utf-8")
        )
        make_validator(schemas["state"]).validate(state_envelope["state"])
        history_validator = make_validator(schemas["history"])
        for line in (task_dir / "history.jsonl").read_text(encoding="utf-8").splitlines():
            history_validator.validate(json.loads(line))
        artifact_validator = make_validator(schemas["artifact"])
        artifact_files = list(task_dir.glob("artifacts/round-*/*.json"))
        self.assertGreaterEqual(len(artifact_files), 1)
        for path in artifact_files:
            artifact_validator.validate(
                json.loads(path.read_text(encoding="utf-8"))
            )
        verdict_validator = make_validator(schemas["verdict"])
        verdict_files = list(task_dir.glob("verdicts/round-*/*.json"))
        self.assertGreaterEqual(len(verdict_files), 2)
        for path in verdict_files:
            verdict_validator.validate(
                json.loads(path.read_text(encoding="utf-8"))
            )
        # Schema rejects parent+child combination.
        bad_spec = make_spec(
            "task-schema-bad",
            self.repo,
            self.base,
            parent="task-p",
            children=["task-c"],
        )
        with self.assertRaises(jsonschema.ValidationError):
            make_validator(schemas["spec"]).validate(bad_spec)

    def test_source_files_lf_no_bom(self):
        allowed_suffixes = {
            ".py",
            ".sh",
            ".json",
            ".jsonl",
            ".md",
            ".yaml",
            ".yml",
            ".txt",
        }
        extra_names = {".gitattributes", ".gitignore", "LICENSE"}
        problems = []
        for path in sorted(ROOT.rglob("*")):
            if not path.is_file() or ".git" in path.parts:
                continue
            if path.suffix not in allowed_suffixes and path.name not in extra_names:
                continue
            data = path.read_bytes()
            if data.startswith(b"\xef\xbb\xbf"):
                problems.append(f"{path}: BOM")
            if b"\r\n" in data or b"\r" in data:
                problems.append(f"{path}: CRLF/CR")
            try:
                data.decode("utf-8")
            except UnicodeDecodeError:
                problems.append(f"{path}: not UTF-8")
        self.assertEqual(problems, [])


if __name__ == "__main__":
    unittest.main()
