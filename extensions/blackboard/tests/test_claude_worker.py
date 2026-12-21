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
from adapters.cli_adapter import CLIAdapter
from benchmarks import claude_worker as CW
from core.board import Board, sha256_hex
from core.collaboration import HighSpeedRunner
from core.lenses import validate_lens_output, validate_patch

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


def make_lens_state(role_id: str = "lens-1") -> dict:
    return {
        "state": "VERIFYING",
        "round": 1,
        "lens": {
            "role_id": role_id,
            "bot": role_id,
            "mode": "VERDICT_ONLY",
            "scope_globs": ["**"],
            "allowed_patch_globs": [],
            "rubric_path": None,
        },
    }


def make_lens_payload(repo: Path, base: str, task_id: str = "task-lens") -> dict:
    return {
        "role": "lens",
        "task_id": task_id,
        "attempt_id": f"att-{task_id}-r001-lens",
        "state": make_lens_state(),
        "spec": make_spec(task_id, repo, base),
        "artifact": {
            "schema_version": "1.0.0",
            "artifact_id": f"art-{task_id}-r001",
            "task_id": task_id,
            "round": 1,
            "producer": "claude-cli-developer",
            "workspace": {
                "repo_root": str(repo),
                "base_commit": base,
                "branch": f"dev-{task_id}-r001",
                "commit_sha": base,
            },
            "changed_files": [],
            "artifacts": [],
            "created_at": FIXED_TS,
        },
    }


VALID_LENS_CONFIG = {
    "id": "lens-1",
    "bot": "lens-1",
    "mode": "VERDICT_ONLY",
    "scope_globs": ["**"],
    "allowed_patch_globs": [],
}


class ClaudeWorkerLensTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="ab-cw-lens-test-")
        self.tmp = Path(self._tmp.name)
        self.repo = self.tmp / "repo"
        self.base = init_repo(self.repo)
        self.payload = make_lens_payload(self.repo, self.base)

    def tearDown(self):
        self._tmp.cleanup()

    def invoke_lens(
        self,
        decision,
        *,
        session_id="cli-lens-session",
        is_error=False,
        payload=None,
        cwd=None,
    ):
        parsed = {
            "is_error": is_error,
            "result": decision if isinstance(decision, str) else json.dumps(decision),
        }
        if session_id is not None:
            parsed["session_id"] = session_id
        old_cwd = os.getcwd()
        if cwd is not None:
            os.chdir(cwd)
        try:
            with mock.patch.object(CW, "run_claude", return_value=parsed) as run_claude:
                output = CW.handle_lens(payload or self.payload)
        finally:
            if cwd is not None:
                os.chdir(old_cwd)
        return output, run_claude

    def test_lens_prompt_includes_no_full_rerun_rule_and_context(self):
        prompt = CW.lens_prompt(self.payload)
        self.assertIn(
            "mechanical gate already executed the full acceptance suite on this exact commit",
            prompt,
        )
        self.assertIn(
            "do NOT re-run the full acceptance suite or long self-test commands",
            prompt,
        )
        self.assertIn("listed for reference only", prompt)
        self.assertIn("targeted lightweight commands", prompt)
        self.assertIn("grep/sed", prompt)
        self.assertIn("diff/semantics/boundary review", prompt)
        self.assertIn("Lens role_id: lens-1", prompt)
        self.assertIn("Scope globs: **", prompt)
        self.assertIn(self.payload["spec"]["objective"], prompt)
        self.assertIn(
            self.payload["spec"]["acceptance_commands"][0]["command"], prompt
        )
        for token in (
            '"role_id"',
            '"exit_code"',
            '"defects"',
            '"file"',
            '"line"',
            '"rule_id"',
            '"summary"',
            '"repro_cmd"',
            '"patch_diff"',
            '"session_id"',
        ):
            self.assertIn(token, prompt)
        self.assertIn("patch_diff` MUST be an empty string", prompt)

    def test_lens_prompt_lists_direct_patch_globs_and_suppresses_false_blocks(self):
        payload = copy.deepcopy(self.payload)
        payload["state"]["lens"]["direct_patch_globs"] = ["README.md", "docs/**"]
        prompt = CW.lens_prompt(payload)
        self.assertIn(
            "Direct patch globs owned by parallel DIRECT_PATCH lenses: README.md, docs/**",
            prompt,
        )
        self.assertIn("owned by parallel DIRECT_PATCH lenses", prompt)
        self.assertIn("NOT verdict-blocking defects by themselves", prompt)
        self.assertIn("do not return BLOCK solely for outdated or missing", prompt)
        default_prompt = CW.lens_prompt(self.payload)
        self.assertIn(
            "Direct patch globs owned by parallel DIRECT_PATCH lenses: (none)",
            default_prompt,
        )

    def test_lens_runs_in_sandbox_cwd_and_uses_cli_session(self):
        sandbox = self.tmp / "lens-sandbox"
        sandbox.mkdir()
        decision = {
            "role_id": "lens-1",
            "exit_code": 0,
            "defects": [
                {
                    "file": "ignored.txt",
                    "line": 1,
                    "rule_id": "ignored",
                    "summary": "ignored on pass",
                    "repro_cmd": "",
                }
            ],
            "patch_diff": "diff --git a/app.txt b/app.txt\n",
            "session_id": "model-supplied-placeholder",
        }
        output, run_claude = self.invoke_lens(
            decision, session_id="cli-session-123", cwd=sandbox
        )
        args = run_claude.call_args.args
        self.assertEqual(args[0], "lens")
        self.assertEqual(args[1], self.payload["task_id"])
        self.assertEqual(args[2], self.payload["attempt_id"])
        self.assertEqual(args[3], CW.lens_prompt(self.payload))
        self.assertEqual(Path(args[4]).resolve(), sandbox.resolve())
        self.assertNotEqual(sandbox.resolve(), self.repo.resolve())
        self.assertEqual(
            output,
            {
                "role_id": "lens-1",
                "exit_code": 0,
                "defects": [],
                "patch_diff": "",
                "session_id": "cli-session-123",
            },
        )
        validate_lens_output(output, lens=VALID_LENS_CONFIG)

    def test_lens_block_and_undecidable_normalization(self):
        block_decision = {
            "role_id": "lens-1",
            "exit_code": 1,
            "defects": [
                "not-a-dict",
                {
                    "file": "../escape.txt",
                    "line": 0,
                    "rule_id": "",
                    "summary": "S" * 3000,
                    "repro_cmd": "R" * 3000,
                },
                {
                    "file": "ok/file.py",
                    "line": 2,
                    "rule_id": "r1",
                    "summary": "valid defect",
                    "repro_cmd": "grep valid ok/file.py",
                },
            ],
            "patch_diff": "should be dropped",
        }
        output, _ = self.invoke_lens(block_decision)
        validate_lens_output(output, lens=VALID_LENS_CONFIG)
        self.assertEqual(output["exit_code"], 1)
        self.assertEqual(output["role_id"], "lens-1")
        self.assertEqual(output["patch_diff"], "")
        self.assertEqual(len(output["defects"]), 3)
        fallback = output["defects"][0]
        self.assertEqual(fallback["file"], "spec.json")
        self.assertEqual(fallback["line"], 1)
        self.assertTrue(fallback["rule_id"])
        self.assertLessEqual(len(fallback["summary"]), 2000)
        self.assertEqual(fallback["repro_cmd"], "")
        bounded = output["defects"][1]
        self.assertEqual(bounded["file"], "spec.json")
        self.assertEqual(bounded["line"], 1)
        self.assertTrue(bounded["rule_id"])
        self.assertLessEqual(len(bounded["summary"]), 2000)
        self.assertLessEqual(len(bounded["repro_cmd"]), 2000)
        self.assertEqual(output["defects"][2]["file"], "ok/file.py")
        self.assertEqual(output["defects"][2]["rule_id"], "r1")

        # exit 1 with no defects synthesizes a fallback from reason.
        empty_block, _ = self.invoke_lens(
            {"role_id": "lens-1", "exit_code": 1, "defects": [], "reason": "missing edge"}
        )
        validate_lens_output(empty_block, lens=VALID_LENS_CONFIG)
        self.assertEqual(len(empty_block["defects"]), 1)
        self.assertIn("missing edge", empty_block["defects"][0]["summary"])
        self.assertEqual(empty_block["defects"][0]["file"], "spec.json")

        # Undecidable normalizes missing fields and synthesizes when empty.
        undecidable, _ = self.invoke_lens(
            {
                "exit_code": 2,
                "defects": [{"file": "/abs/path.py", "line": -3}],
                "reason": "ambiguous spec",
            }
        )
        validate_lens_output(undecidable, lens=VALID_LENS_CONFIG)
        self.assertEqual(undecidable["exit_code"], 2)
        self.assertEqual(undecidable["role_id"], "lens-1")
        self.assertEqual(undecidable["defects"][0]["file"], "spec.json")
        self.assertEqual(undecidable["defects"][0]["line"], 1)

        empty_undecidable, _ = self.invoke_lens(
            {"exit_code": 2, "defects": [], "reason": "cannot determine"}
        )
        validate_lens_output(empty_undecidable, lens=VALID_LENS_CONFIG)
        self.assertIn("cannot determine", empty_undecidable["defects"][0]["summary"])

    def test_lens_invalid_exit_code_fails(self):
        for bad_code in (3, -1, True, "1", None):
            with self.subTest(exit_code=bad_code):
                with self.assertRaises(RuntimeError) as ctx:
                    self.invoke_lens({"role_id": "lens-1", "exit_code": bad_code})
                self.assertIn("invalid exit_code", str(ctx.exception))

    def test_lens_unknown_mode_rejected(self):
        payload = copy.deepcopy(self.payload)
        payload["state"]["lens"]["mode"] = "UNSUPPORTED_MODE"
        with self.assertRaises(RuntimeError) as ctx:
            self.invoke_lens({"exit_code": 0}, payload=payload)
        self.assertIn("unsupported", str(ctx.exception))
        self.assertIn("VERDICT_ONLY", str(ctx.exception))
        self.assertIn("DIRECT_PATCH", str(ctx.exception))

    def make_direct_patch_sandbox(self) -> tuple[Path, dict]:
        sandbox = self.tmp / "direct-patch-sandbox"
        sandbox.mkdir()
        (sandbox / "spec.json").write_text('{"schema_version": "1.1.0"}\n', encoding="utf-8")
        (sandbox / "diff.patch").write_text(
            "diff --git a/base.txt b/base.txt\n", encoding="utf-8"
        )
        (sandbox / "lens.json").write_text(
            '{"role_id": "lens-1", "mode": "DIRECT_PATCH"}\n', encoding="utf-8"
        )
        (sandbox / "README.md").write_text("# Old\n", encoding="utf-8")
        (sandbox / "docs").mkdir()
        (sandbox / "docs" / "guide.md").write_text("old guide\n", encoding="utf-8")
        (sandbox / "src").mkdir()
        (sandbox / "src" / "app.py").write_text("value = 1\n", encoding="utf-8")
        payload = copy.deepcopy(self.payload)
        payload["state"]["lens"]["mode"] = "DIRECT_PATCH"
        payload["state"]["lens"]["allowed_patch_globs"] = ["README.md", "docs/**"]
        return sandbox, payload

    def invoke_direct_patch(self, sandbox: Path, payload: dict, side_effect):
        parsed = {"is_error": False, "session_id": "cli-direct-session", "result": ""}

        def wrapped(role, task_id, attempt_id, prompt, cwd, **kwargs):
            updated = dict(parsed)
            result = side_effect(Path(cwd), prompt)
            if isinstance(result, str):
                updated["result"] = result
            elif result is not None:
                updated["result"] = json.dumps(result)
            return updated

        old_cwd = os.getcwd()
        os.chdir(sandbox)
        try:
            with mock.patch.object(
                CW, "run_claude", side_effect=wrapped
            ) as run_claude:
                output = CW.handle_lens(payload)
        finally:
            os.chdir(old_cwd)
        return output, run_claude

    def test_direct_patch_returns_worktree_diff_and_drops_harness_and_caches(self):
        sandbox, payload = self.make_direct_patch_sandbox()
        payload["state"]["lens"]["rubric_path"] = "rubrics/patch.md"
        seen_cwd: list[Path] = []

        def edit(work: Path, prompt: str):
            seen_cwd.append(work)
            self.assertNotEqual(work.resolve(), sandbox.resolve())
            self.assertIn("Allowed patch globs", prompt)
            self.assertIn("README.md", prompt)
            self.assertIn("Rubric path (relative to the snapshot): rubrics/patch.md", prompt)
            self.assertIn("Read `lens.json`", prompt)
            (work / "README.md").write_text("# New\n", encoding="utf-8")
            (work / "docs" / "guide.md").write_text("new guide\n", encoding="utf-8")
            cache = work / "__pycache__"
            cache.mkdir()
            (cache / "ignored.pyc").write_bytes(b"cache")
            return {
                "role_id": "lens-1",
                "exit_code": 0,
                "defects": [],
                "patch_diff": "model-proposed-diff-must-not-be-used",
                "session_id": "placeholder",
            }

        output, run_claude = self.invoke_direct_patch(sandbox, payload, edit)
        self.assertEqual(run_claude.call_count, 1)
        self.assertEqual(output["role_id"], "lens-1")
        self.assertEqual(output["exit_code"], 0)
        self.assertEqual(output["defects"], [])
        self.assertEqual(output["session_id"], "cli-direct-session")
        patch = output["patch_diff"]
        self.assertIn("diff --git a/README.md b/README.md", patch)
        self.assertIn("diff --git a/docs/guide.md b/docs/guide.md", patch)
        self.assertNotIn("spec.json", patch)
        self.assertNotIn("diff.patch", patch)
        self.assertNotIn("lens.json", patch)
        self.assertNotIn("__pycache__", patch)
        self.assertNotIn("model-proposed-diff-must-not-be-used", patch)
        check = validate_patch(
            patch,
            allowed_patch_globs=["README.md", "docs/**"],
            frozen_globs=["frozen/**"],
        )
        self.assertEqual(check["errors"], [])
        self.assertEqual(set(check["paths"]), {"README.md", "docs/guide.md"})
        validate_lens_output(
            output,
            lens={
                "id": "lens-1",
                "bot": "lens-1",
                "mode": "DIRECT_PATCH",
                "scope_globs": ["**"],
                "allowed_patch_globs": ["README.md", "docs/**"],
            },
        )
        self.assertEqual((sandbox / "README.md").read_text(encoding="utf-8"), "# Old\n")
        self.assertEqual(
            (sandbox / "docs" / "guide.md").read_text(encoding="utf-8"), "old guide\n"
        )

    def test_direct_patch_out_of_scope_and_frozen_paths_are_caught_by_validation(self):
        sandbox, payload = self.make_direct_patch_sandbox()
        payload["spec"]["frozen_boundaries"]["paths"] = ["docs/**"]

        def edit(work: Path, prompt: str):
            (work / "src" / "app.py").write_text("value = 2\n", encoding="utf-8")
            (work / "docs" / "guide.md").write_text("frozen change\n", encoding="utf-8")
            return {"role_id": "lens-1", "exit_code": 0, "defects": []}

        output, _ = self.invoke_direct_patch(sandbox, payload, edit)
        self.assertEqual(output["exit_code"], 0)
        check = validate_patch(
            output["patch_diff"],
            allowed_patch_globs=["README.md", "docs/**"],
            frozen_globs=["docs/**"],
        )
        self.assertTrue(
            any("not allowed by allowed_patch_globs: src/app.py" in error for error in check["errors"])
        )
        self.assertTrue(
            any("frozen boundary docs/**" in error for error in check["errors"])
        )

    def test_direct_patch_harness_input_modification_is_blocked(self):
        sandbox, payload = self.make_direct_patch_sandbox()

        def tamper(work: Path, prompt: str):
            (work / "lens.json").write_text('{"tampered": true}\n', encoding="utf-8")
            (work / "README.md").write_text("# Tampered\n", encoding="utf-8")
            return {"role_id": "lens-1", "exit_code": 0, "defects": []}

        output, _ = self.invoke_direct_patch(sandbox, payload, tamper)
        self.assertEqual(output["exit_code"], 1)
        self.assertEqual(output["patch_diff"], "")
        self.assertEqual(output["session_id"], "cli-direct-session")
        self.assertEqual(output["defects"][0]["rule_id"], "lens-input-modified")
        self.assertIn("lens.json", output["defects"][0]["summary"])
        self.assertEqual((sandbox / "lens.json").read_text(encoding="utf-8"), '{"role_id": "lens-1", "mode": "DIRECT_PATCH"}\n')

    def test_direct_patch_nonzero_exit_drops_edits(self):
        sandbox, payload = self.make_direct_patch_sandbox()

        def edit_then_block(work: Path, prompt: str):
            (work / "README.md").write_text("# New\n", encoding="utf-8")
            return {
                "role_id": "lens-1",
                "exit_code": 1,
                "defects": [],
                "reason": "cannot patch safely",
            }

        output, _ = self.invoke_direct_patch(sandbox, payload, edit_then_block)
        self.assertEqual(output["exit_code"], 1)
        self.assertEqual(output["patch_diff"], "")
        self.assertEqual(output["defects"][0]["summary"], "cannot patch safely")

    def test_direct_patch_empty_edit_returns_pass_with_empty_patch(self):
        sandbox, payload = self.make_direct_patch_sandbox()
        output, run_claude = self.invoke_direct_patch(
            sandbox,
            payload,
            lambda work, prompt: {"role_id": "lens-1", "exit_code": 0, "defects": []},
        )
        self.assertEqual(run_claude.call_count, 1)
        self.assertEqual(output["exit_code"], 0)
        self.assertEqual(output["patch_diff"], "")
        self.assertEqual(output["defects"], [])

    def test_claude_child_env_strict_allowlist_keeps_runtime_and_auth_only(self):
        env = {
            "CLAUDECODE": "1",
            "CLAUDE_CODE_ENTRYPOINT": "cli",
            "CLAUDE_CODE_SESSION_ID": "nested-session",
            "CLAUDE_CODE_SSE_PORT": "12345",
            "CLAUDE_CODE_OAUTH_TOKEN": "keep-token",
            "ANTHROPIC_API_KEY": "keep-anthropic",
            "PATH": "/usr/bin",
            "HOME": "/home/example",
            "LANG": "C.UTF-8",
            "LC_ALL": "C.UTF-8",
            "XDG_CONFIG_HOME": "/home/example/.config",
            "HTTPS_PROXY": "http://proxy.example:8080",
            "https_proxy": "http://proxy.example:8080",
            "NO_COLOR": "1",
            "SSL_CERT_FILE": "/etc/ssl/cert.pem",
            "SYSTEMROOT": r"C:\Windows",
            "PROGRAMFILES(X86)": r"C:\Program Files (x86)",
            "AWS_SECRET_ACCESS_KEY": "secret",
            "GITHUB_TOKEN": "ghp_secret",
            "GH_TOKEN": "gh_secret",
            "OPENAI_API_KEY": "sk-secret",
            "ARBITRARY_KEY": "nope",
            "BENCH_CLAUDE_BIN": "/bin/claude",
            "COLLAB_CLAUDE_BIN": "/bin/claude",
        }
        child = CW.claude_child_env(env)
        self.assertEqual(
            child,
            {
                "CLAUDE_CODE_OAUTH_TOKEN": "keep-token",
                "ANTHROPIC_API_KEY": "keep-anthropic",
                "PATH": "/usr/bin",
                "HOME": "/home/example",
                "LANG": "C.UTF-8",
                "LC_ALL": "C.UTF-8",
                "XDG_CONFIG_HOME": "/home/example/.config",
                "HTTPS_PROXY": "http://proxy.example:8080",
                "https_proxy": "http://proxy.example:8080",
                "NO_COLOR": "1",
                "SSL_CERT_FILE": "/etc/ssl/cert.pem",
                "SYSTEMROOT": r"C:\Windows",
                "PROGRAMFILES(X86)": r"C:\Program Files (x86)",
            },
        )

    def test_run_claude_passes_scrubbed_env_to_child_process(self):
        fake_proc = mock.Mock()
        fake_proc.pid = 99999999
        fake_proc.returncode = 0
        fake_proc.communicate.return_value = (
            json.dumps(
                {
                    "is_error": False,
                    "result": "ok",
                    "session_id": "scrubbed-session",
                }
            ),
            "",
        )
        env_patch = {
            "CLAUDECODE": "1",
            "CLAUDE_CODE_ENTRYPOINT": "cli",
            "CLAUDE_CODE_SESSION_ID": "nested-session",
            "CLAUDE_CODE_SSE_PORT": "12345",
            "CLAUDE_CODE_OAUTH_TOKEN": "keep-token",
            "ANTHROPIC_API_KEY": "keep-anthropic",
            "PATH": "/usr/bin",
            "AWS_SECRET_ACCESS_KEY": "secret",
            "GITHUB_TOKEN": "ghp_secret",
            "GH_TOKEN": "gh_secret",
            "OPENAI_API_KEY": "sk-secret",
            "ARBITRARY_KEY": "nope",
        }
        with mock.patch.dict(os.environ, env_patch):
            with mock.patch.object(
                CW.subprocess, "Popen", return_value=fake_proc
            ) as popen:
                parsed = CW.run_claude(
                    "developer", "task-env", "attempt-env", "prompt", self.tmp
                )
        child_env = popen.call_args.kwargs["env"]
        for key in (
            "CLAUDECODE",
            "CLAUDE_CODE_ENTRYPOINT",
            "CLAUDE_CODE_SESSION_ID",
            "CLAUDE_CODE_SSE_PORT",
            "AWS_SECRET_ACCESS_KEY",
            "GITHUB_TOKEN",
            "GH_TOKEN",
            "OPENAI_API_KEY",
            "ARBITRARY_KEY",
        ):
            self.assertNotIn(key, child_env)
        self.assertEqual(child_env.get("CLAUDE_CODE_OAUTH_TOKEN"), "keep-token")
        self.assertEqual(child_env.get("ANTHROPIC_API_KEY"), "keep-anthropic")
        self.assertEqual(child_env.get("PATH"), "/usr/bin")
        self.assertEqual(parsed["session_id"], "scrubbed-session")

    def test_lens_is_error_fails(self):
        with self.assertRaises(RuntimeError) as ctx:
            self.invoke_lens(
                {"exit_code": 0},
                is_error=True,
            )
        self.assertIn("reported an error", str(ctx.exception))

    def test_lens_missing_cli_session_id_fails(self):
        with self.assertRaises(RuntimeError) as ctx:
            self.invoke_lens(
                {
                    "role_id": "lens-1",
                    "exit_code": 0,
                    "session_id": "model-supplied-placeholder",
                },
                session_id=None,
            )
        self.assertIn("no session_id", str(ctx.exception))

    def test_lens_role_id_mismatch_fails(self):
        with self.assertRaises(RuntimeError) as ctx:
            self.invoke_lens({"role_id": "other-lens", "exit_code": 0})
        self.assertIn("role_id", str(ctx.exception))
        self.assertIn("other-lens", str(ctx.exception))
        # Absent role_id is allowed and emitted from the lens config.
        output, _ = self.invoke_lens({"exit_code": 0})
        self.assertEqual(output["role_id"], "lens-1")
        validate_lens_output(output, lens=VALID_LENS_CONFIG)

    def test_cli_adapter_lens_payload_path_validates_output(self):
        adapter = CLIAdapter(
            developer_cmd=["dev-worker"],
            verifier_cmd=["verify-worker"],
            lens_cmd=["lens-worker"],
        )
        sandbox = self.tmp / "adapter-sandbox"
        sandbox.mkdir()
        captured: dict = {}
        decision = {
            "role_id": "lens-1",
            "exit_code": 1,
            "defects": [
                {
                    "file": "../bad/path.py",
                    "line": -2,
                    "rule_id": "rule-1",
                    "summary": "bad boundary",
                    "repro_cmd": "grep bad app.txt",
                }
            ],
            "patch_diff": "",
            "session_id": "ignored-model-session",
        }
        parsed = {
            "session_id": "cli-lens-9",
            "is_error": False,
            "result": json.dumps(decision),
        }

        def fake_run_json(command, payload, cwd=None):
            captured["command"] = command
            captured["payload"] = copy.deepcopy(payload)
            captured["cwd"] = cwd
            old_cwd = os.getcwd()
            if cwd is not None:
                os.chdir(cwd)
            try:
                with mock.patch.object(CW, "run_claude", return_value=parsed):
                    return CW.handle_lens(payload)
            finally:
                os.chdir(old_cwd)

        with mock.patch.object(
            adapter, "_run_json_command", side_effect=fake_run_json
        ):
            output = adapter.spawn_subagent(
                "lens",
                task=self.payload["task_id"],
                state=self.payload["state"],
                attempt_id=self.payload["attempt_id"],
                sandbox_dir=str(sandbox),
                spec=self.payload["spec"],
                artifact=self.payload["artifact"],
            )
        self.assertEqual(captured["command"], ["lens-worker"])
        self.assertEqual(captured["payload"]["role"], "lens")
        self.assertEqual(captured["payload"]["task_id"], self.payload["task_id"])
        self.assertEqual(
            captured["payload"]["state"]["lens"]["role_id"], "lens-1"
        )
        self.assertEqual(Path(captured["cwd"]).resolve(), sandbox.resolve())
        validate_lens_output(output, lens=VALID_LENS_CONFIG)
        self.assertEqual(output["session_id"], "cli-lens-9")
        self.assertEqual(output["defects"][0]["file"], "spec.json")

    def test_developer_prompt_labels_task_dir_relative_paths(self):
        state = {
            "round": 2,
            "feedback": {
                "previous_artifact": {
                    "artifact_id": "art-task-x-r001",
                    "branch": "dev-task-x-r001",
                    "commit_sha": self.base,
                    "base_commit": self.base,
                    "repo_root": str(self.repo),
                },
                "bundle_path": "reviews/round-001/lens-1.json",
                "bundle_sha256": "a" * 64,
                "feedback_path": "feedback/round-001.json",
                "feedback_bundle_sha256": "b" * 64,
                "verdict": {
                    "stage": "lens",
                    "exit_code": 1,
                    "result": "BLOCK",
                    "reason": "lens lens-1 blocked",
                    "checks": [
                        {
                            "id": "lens-1",
                            "exit_code": 1,
                            "reason": "blocked",
                            "log": {
                                "path": "logs/round-001/lens-1.log",
                                "sha256": "c" * 64,
                            },
                        }
                    ],
                },
                "defects": [
                    {
                        "rule_id": "r1",
                        "file": "app.txt",
                        "line": 2,
                        "summary": "defect summary text",
                        "repro_cmd": "grep -n x app.txt",
                    }
                ],
                "gate_logs": [
                    {
                        "check_id": "unit-tests",
                        "exit_code": 1,
                        "path": "logs/gate.txt",
                        "sha256": "d" * 64,
                        "tail": "line one\nTAIL_MARKER",
                    }
                ],
            },
        }
        prompt = CW.developer_prompt(
            {
                "task_id": "task-x",
                "spec": make_spec("task-x", self.repo, self.base),
                "state": state,
            }
        )
        self.assertIn("paths are task-dir-relative", prompt)
        self.assertIn("task-dir-relative, not a repo-cwd path", prompt)
        self.assertIn("not directly openable from the repo cwd", prompt)
        self.assertIn("key defect details and log tails are inlined", prompt)
        self.assertIn("reviews/round-001/lens-1.json", prompt)
        self.assertIn("feedback/round-001.json", prompt)
        self.assertIn("logs/round-001/lens-1.log", prompt)
        self.assertIn("logs/gate.txt", prompt)
        self.assertIn("TAIL_MARKER", prompt)
        self.assertIn("defect summary text", prompt)
        self.assertIn("grep -n x app.txt", prompt)


if __name__ == "__main__":
    unittest.main()
