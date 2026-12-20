"""Deterministic tests for the Claude worker developer retry loop."""

from __future__ import annotations

import copy
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from adapters.base import BaseAdapter
from benchmarks import claude_worker as CW
from core.board import Board, sha256_hex
from core.collaboration import HighSpeedRunner

FIXED_TS = "2026-12-19T12:00:00Z"


def fixed_clock() -> str:
    return FIXED_TS


def git_env() -> dict:
    env = os.environ.copy()
    env.update(
        {
            "GIT_AUTHOR_NAME": "AB Worker Test",
            "GIT_AUTHOR_EMAIL": "ab-worker@example.invalid",
            "GIT_COMMITTER_NAME": "AB Worker Test",
            "GIT_COMMITTER_EMAIL": "ab-worker@example.invalid",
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
    run_git(repo, "add", ".")
    run_git(repo, "commit", "-qm", "base")
    return run_git(repo, "rev-parse", "HEAD").stdout.decode().strip()


def make_profile() -> dict:
    return {
        "schema": "bpc.manage/v1",
        "organization": {"id": "example-org", "name": "Example Organization"},
        "company": {"id": "example-org", "name": "Example Organization"},
        "members": {
            "admin-bot": {
                "name": "Admin Bot",
                "title": "Team Administrator",
                "governance_role": "admin",
                "capabilities": [],
                "identity_anchor": "Maintain team configuration and deployment hygiene.",
            },
            "lead-bot": {
                "name": "Lead Bot",
                "title": "Team Lead",
                "governance_role": "lead",
                "capabilities": [],
                "identity_anchor": "Coordinate bounded work and surface unresolved conflicts.",
            },
            "worker-1": {
                "name": "worker-1",
                "title": "Worker",
                "governance_role": "member",
                "capabilities": ["worker:code"],
                "identity_anchor": "Execute assigned work directly and report observed evidence.",
            },
            "lens-1": {
                "name": "lens-1",
                "title": "Lens",
                "governance_role": "member",
                "capabilities": ["lens:verdict_only"],
                "identity_anchor": "Review independently and report observed evidence.",
            },
        },
        "blackboard": {
            "primary_group": "example-team",
            "quiet_when_human_away": True,
            "terminal_brief_max_chars": 150,
            "lenses": {
                "lens-1": {
                    "bot": "lens-1",
                    "mode": "VERDICT_ONLY",
                    "scope_globs": ["**"],
                    "allowed_patch_globs": [],
                }
            },
            "transport": {
                "allow_message_bot_for_formal_deliverables": False,
                "allow_brief_in_pair_groups": False,
            },
        },
    }


def make_spec(task_id: str, repo: Path, base: str, commands: list[dict] | None = None) -> dict:
    return {
        "schema_version": "1.1.0",
        "task_id": task_id,
        "title": "Claude worker retry test",
        "objective": "Exercise round-2 feedback in the Claude developer worker",
        "workspace": {"repo_root": str(repo), "base_commit": base},
        "frozen_boundaries": {"paths": []},
        "acceptance_commands": commands
        or [{"id": "check-app", "command": "test -f app.txt && test -f prior_valid.txt"}],
        "max_failed_rounds": 2,
        "created_at": FIXED_TS,
    }


class WorkerAdapter(BaseAdapter):
    """In-process adapter that delegates developer calls to claude_worker."""

    def __init__(self, lens_cb=None):
        self.lens_cb = lens_cb
        self.calls: list[dict] = []
        self.developer_states: list[dict] = []
        self.notifications: list[dict] = []
        self.delivered: list[dict] = []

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
        self.calls.append(
            {
                "role": role,
                "task": task,
                "state": copy.deepcopy(state),
                "attempt_id": attempt_id,
            }
        )
        if role == "developer":
            self.developer_states.append(copy.deepcopy(state))
            payload = {
                "role": "developer",
                "task_id": task,
                "state": copy.deepcopy(state),
                "attempt_id": attempt_id,
                "spec": copy.deepcopy(spec),
            }
            old_cwd = os.getcwd()
            os.chdir(Path(spec["workspace"]["repo_root"]).resolve())
            try:
                return CW.handle_developer(payload)
            finally:
                os.chdir(old_cwd)
        if role == "lens":
            ctx = {
                "role": role,
                "task": task,
                "state": copy.deepcopy(state),
                "attempt_id": attempt_id,
                "sandbox_dir": sandbox_dir,
                "spec": copy.deepcopy(spec),
                "artifact": copy.deepcopy(artifact),
            }
            if self.lens_cb is not None:
                return self.lens_cb(ctx)
            return {
                "role_id": state["lens"]["role_id"],
                "exit_code": 0,
                "defects": [],
                "patch_diff": "",
                "session_id": "fake-lens-session",
            }
        raise NotImplementedError(f"unsupported role {role}")

    def notify_human(self, event_id, task_id, state, brief):
        record = {
            "event_id": event_id,
            "task_id": task_id,
            "state": state["state"],
            "brief": brief,
        }
        self.notifications.append(record)
        self.delivered.append(record)


class FakeClaude:
    def __init__(self, handler):
        self.handler = handler
        self.calls: list[dict] = []

    def __call__(
        self, role, task_id, attempt_id, prompt, cwd, *, timeout=None, extra_args=None
    ) -> dict:
        self.calls.append(
            {
                "role": role,
                "task_id": task_id,
                "attempt_id": attempt_id,
                "prompt": prompt,
                "cwd": str(cwd),
                "timeout": timeout,
            }
        )
        self.handler(len(self.calls), Path(cwd), prompt)
        return {
            "session_id": f"fake-session-{len(self.calls)}",
            "result": "done",
            "is_error": False,
        }


class ClaudeWorkerRetryTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="ab-cw-test-")
        self.tmp = Path(self._tmp.name)
        self.repo = self.tmp / "repo"
        self.base = init_repo(self.repo)
        self.board = Board(self.tmp / "board", clock=fixed_clock)

    def tearDown(self):
        self._tmp.cleanup()

    def test_worker_round2_uses_feedback_and_previous_commit_cumulatively(self):
        task_id = "task-cw-retry"
        self.board.create_task(make_spec(task_id, self.repo, self.base))
        observations: list[dict] = []

        def handler(call_index, cwd, prompt):
            if call_index == 1:
                (cwd / "app.txt").write_text("v1\n", encoding="utf-8")
                (cwd / "prior_valid.txt").write_text("valid\n", encoding="utf-8")
                return
            if call_index == 2:
                observations.append(
                    {
                        "head": run_git(cwd, "rev-parse", "HEAD").stdout.decode().strip(),
                        "branch": run_git(cwd, "rev-parse", "--abbrev-ref", "HEAD")
                        .stdout.decode()
                        .strip(),
                        "prior_valid": (cwd / "prior_valid.txt").read_text(encoding="utf-8"),
                    }
                )
                (cwd / "app.txt").write_text("v2\n", encoding="utf-8")
                (cwd / "second.txt").write_text("new\n", encoding="utf-8")

        fake = FakeClaude(handler)

        def lens(ctx):
            if ctx["state"]["round"] == 1:
                return {
                    "role_id": ctx["state"]["lens"]["role_id"],
                    "exit_code": 1,
                    "defects": [
                        {
                            "file": "app.txt",
                            "line": 1,
                            "rule_id": "lint",
                            "summary": "round1 worker defect",
                            "repro_cmd": "cat app.txt",
                        }
                    ],
                    "patch_diff": "",
                    "session_id": "lens-r1",
                }
            return {
                "role_id": ctx["state"]["lens"]["role_id"],
                "exit_code": 0,
                "defects": [],
                "patch_diff": "",
                "session_id": "lens-r2",
            }

        adapter = WorkerAdapter(lens_cb=lens)
        with mock.patch.object(CW, "run_claude", side_effect=fake):
            state = HighSpeedRunner(
                self.board, adapter, make_profile()
            ).run(task_id)
        self.assertEqual(state["state"], "DONE")
        self.assertEqual(state["round"], 2)
        self.assertEqual(len(fake.calls), 2)
        prompt1 = fake.calls[0]["prompt"]
        prompt2 = fake.calls[1]["prompt"]
        self.assertNotIn("Feedback from the previous round", prompt1)
        self.assertIn("Feedback from the previous round", prompt2)
        self.assertIn("round1 worker defect", prompt2)
        self.assertIn("lens lens-1 blocked", prompt2)
        self.assertIn("reviews/round-001/lens-1.json", prompt2)
        self.assertIn("cat app.txt", prompt2)

        final_refs = state["final_artifact"]
        final_artifact = self.board.get_artifact(
            task_id, final_refs["artifact_id"]
        )
        self.assertEqual(final_artifact["workspace"]["base_commit"], self.base)
        self.assertEqual(len(observations), 1)
        self.assertEqual(observations[0]["branch"], f"dev-{task_id}-r002")
        self.assertEqual(observations[0]["prior_valid"], "valid\n")
        round2_state = adapter.developer_states[1]
        feedback = round2_state["feedback"]
        commit1_from_feedback = feedback["previous_artifact"]["commit_sha"]
        self.assertEqual(observations[0]["head"], commit1_from_feedback)
        self.assertNotEqual(
            final_artifact["workspace"]["commit_sha"], commit1_from_feedback
        )
        feedback_file = (
            self.board.task_dir(task_id) / feedback["feedback_path"]
        )
        feedback_sha = sha256_hex(feedback_file.read_bytes())
        self.assertEqual(feedback["feedback_bundle_sha256"], feedback_sha)
        self.assertIn(feedback_sha, prompt2)
        self.assertIn(commit1_from_feedback, prompt2)

        # Round-2 artifact changed files are cumulative vs the spec base.
        self.assertEqual(
            sorted(entry["path"] for entry in final_artifact["changed_files"]),
            ["app.txt", "prior_valid.txt", "second.txt"],
        )
        parent = run_git(
            self.repo, "rev-parse", f"{final_refs['commit_sha']}^"
        ).stdout.decode().strip()
        self.assertEqual(parent, commit1_from_feedback)
        shown = run_git(
            self.repo, "show", f"{final_refs['commit_sha']}:prior_valid.txt"
        ).stdout.decode()
        self.assertEqual(shown, "valid\n")

    def test_worker_round2_gate_failure_without_bundle_continues(self):
        task_id = "task-cw-gate"
        commands = [
            {
                "id": "need-app",
                "command": "test -f app.txt || { echo WORKER_GATE_FAIL; exit 1; }",
            }
        ]
        self.board.create_task(make_spec(task_id, self.repo, self.base, commands))
        observations: list[dict] = []

        def handler(call_index, cwd, prompt):
            if call_index == 1:
                (cwd / "other.txt").write_text("round1\n", encoding="utf-8")
                return
            observations.append(
                {
                    "head": run_git(cwd, "rev-parse", "HEAD").stdout.decode().strip(),
                    "other": (cwd / "other.txt").read_text(encoding="utf-8"),
                }
            )
            (cwd / "app.txt").write_text("fixed\n", encoding="utf-8")

        fake = FakeClaude(handler)
        adapter = WorkerAdapter()
        with mock.patch.object(CW, "run_claude", side_effect=fake):
            state = HighSpeedRunner(
                self.board, adapter, make_profile()
            ).run(task_id)
        self.assertEqual(state["state"], "DONE")
        self.assertEqual(len(fake.calls), 2)
        prompt2 = fake.calls[1]["prompt"]
        self.assertIn("Feedback from the previous round", prompt2)
        self.assertIn("WORKER_GATE_FAIL", prompt2)
        self.assertIn("check need-app failed", prompt2)
        feedback = adapter.developer_states[1]["feedback"]
        self.assertIsNone(feedback["bundle_path"])
        self.assertIsNone(feedback["bundle_sha256"])
        self.assertEqual(feedback["defects"], [])
        self.assertEqual(feedback["verdict"]["stage"], "gate")
        self.assertEqual(len(feedback["gate_logs"]), 1)
        commit1 = feedback["previous_artifact"]["commit_sha"]
        self.assertEqual(observations[0]["head"], commit1)
        self.assertEqual(observations[0]["other"], "round1\n")
        self.assertIn(commit1, prompt2)
        final_artifact = self.board.get_artifact(
            task_id, state["final_artifact"]["artifact_id"]
        )
        self.assertEqual(final_artifact["workspace"]["base_commit"], self.base)
        self.assertEqual(
            sorted(entry["path"] for entry in final_artifact["changed_files"]),
            ["app.txt", "other.txt"],
        )
        parent = run_git(
            self.repo, "rev-parse", f"{state['final_artifact']['commit_sha']}^"
        ).stdout.decode().strip()
        self.assertEqual(parent, commit1)

    def test_worker_round2_missing_or_inconsistent_feedback_fails_clearly(self):
        task_id = "task-cw-missing"
        spec = make_spec(task_id, self.repo, self.base)
        self.board.create_task(spec)
        tree = run_git(self.repo, "write-tree").stdout.decode().strip()
        orphan = (
            run_git(self.repo, "commit-tree", tree, "-m", "orphan")
            .stdout.decode()
            .strip()
        )
        payload_base = {
            "role": "developer",
            "task_id": task_id,
            "attempt_id": "att-task-cw-missing-r002-develop",
            "spec": spec,
        }

        def check_failure(state, expected_substrings):
            payload = dict(payload_base)
            payload["state"] = state
            old_cwd = os.getcwd()
            os.chdir(self.repo.resolve())
            try:
                with mock.patch.object(CW, "run_claude", new=mock.Mock()) as run_claude:
                    with self.assertRaises(RuntimeError) as ctx:
                        CW.handle_developer(payload)
                    run_claude.assert_not_called()
            finally:
                os.chdir(old_cwd)
            message = str(ctx.exception)
            for token in expected_substrings:
                self.assertIn(token, message)
            self.assertEqual(
                run_git(self.repo, "rev-parse", "HEAD").stdout.decode().strip(),
                self.base,
            )
            self.assertEqual(
                run_git(self.repo, "rev-parse", "--abbrev-ref", "HEAD")
                .stdout.decode()
                .strip(),
                "main",
            )
            probe = run_git(
                self.repo,
                "show-ref",
                "--verify",
                f"refs/heads/dev-{task_id}-r002",
                check=False,
            )
            self.assertNotEqual(probe.returncode, 0)

        check_failure(
            {"round": 2},
            ["state.feedback.previous_artifact", "refusing to fall back"],
        )
        check_failure(
            {"round": 2, "feedback": {}},
            ["state.feedback.previous_artifact", "refusing to fall back"],
        )
        check_failure(
            {"round": 2, "feedback": {"previous_artifact": {}}},
            ["commit_sha", "refusing to fall back"],
        )
        check_failure(
            {
                "round": 2,
                "feedback": {"previous_artifact": {"commit_sha": "a" * 40}},
            },
            ["does not exist in the repository"],
        )
        check_failure(
            {
                "round": 2,
                "feedback": {"previous_artifact": {"commit_sha": orphan}},
            },
            ["is not an ancestor"],
        )
        # Older round-2 payloads without feedback keep the old prompt text.
        old_prompt = CW.developer_prompt(
            {
                "task_id": task_id,
                "spec": spec,
                "state": {"round": 2},
            }
        )
        self.assertNotIn("Feedback from the previous round", old_prompt)
        self.assertNotIn("Retry feedback", old_prompt)


if __name__ == "__main__":
    unittest.main()
