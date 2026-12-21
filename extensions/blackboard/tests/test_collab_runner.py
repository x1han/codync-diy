"""End-to-end tests for `codync-diy collab run` with a fake claude CLI."""

from __future__ import annotations

import contextlib
import importlib.util
import io
import json
import os
import stat
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

BLACKBOARD_ROOT = Path(__file__).resolve().parents[1]
REPO_ROOT = BLACKBOARD_ROOT.parents[1]
if str(BLACKBOARD_ROOT) not in sys.path:
    sys.path.insert(0, str(BLACKBOARD_ROOT))

from core.lenses import DIRECT_PATCH, VERDICT_ONLY  # noqa: E402
from core.storage import file_lock  # noqa: E402

FIXED_TS = "2026-12-20T12:00:00Z"


def git_env() -> dict:
    env = os.environ.copy()
    env.update(
        {
            "GIT_AUTHOR_NAME": "Collab Runner Test",
            "GIT_AUTHOR_EMAIL": "collab-runner@example.invalid",
            "GIT_COMMITTER_NAME": "Collab Runner Test",
            "GIT_COMMITTER_EMAIL": "collab-runner@example.invalid",
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_CONFIG_GLOBAL": os.devnull,
            "GIT_TERMINAL_PROMPT": "0",
        }
    )
    return env


def run_git(repo: Path, *args: str) -> subprocess.CompletedProcess:
    proc = subprocess.run(
        ["git", "-C", str(repo), *args],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        env=git_env(),
    )
    if proc.returncode != 0:
        raise AssertionError(
            f"git {' '.join(args)} failed ({proc.returncode}): {proc.stderr}"
        )
    return proc


def init_repo(repo: Path) -> str:
    repo.mkdir(parents=True)
    run_git(repo, "init", "-q", "-b", "main")
    (repo / "README.md").write_text("# Base\n", encoding="utf-8")
    docs = repo / "docs"
    docs.mkdir()
    (docs / "guide.md").write_text("base guide\n", encoding="utf-8")
    run_git(repo, "add", "-A")
    run_git(repo, "commit", "-qm", "base")
    return run_git(repo, "rev-parse", "HEAD").stdout.strip()


def make_profile() -> dict:
    members = {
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
            "name": "Worker One",
            "title": "Worker",
            "governance_role": "member",
            "capabilities": ["worker:code"],
            "identity_anchor": "Execute assigned work directly and report observed evidence.",
        },
        "verdict-lens": {
            "name": "Verdict Lens",
            "title": "Lens",
            "governance_role": "member",
            "capabilities": ["lens:verdict_only"],
            "identity_anchor": "Review independently and report observed evidence.",
        },
        "patch-lens": {
            "name": "Patch Lens",
            "title": "Lens",
            "governance_role": "member",
            "capabilities": ["lens:direct_patch"],
            "identity_anchor": "Review independently and report observed evidence.",
        },
    }
    return {
        "schema": "bpc.manage/v1",
        "organization": {"id": "example-org", "name": "Example Organization"},
        "company": {"id": "example-org", "name": "Example Organization"},
        "members": members,
        "blackboard": {
            "primary_group": "example-team",
            "quiet_when_human_away": True,
            "terminal_brief_max_chars": 150,
            "lenses": {
                "verdict-lens": {
                    "bot": "verdict-lens",
                    "mode": VERDICT_ONLY,
                    "scope_globs": ["**"],
                    "allowed_patch_globs": [],
                },
                "patch-lens": {
                    "bot": "patch-lens",
                    "mode": DIRECT_PATCH,
                    "scope_globs": ["**"],
                    "allowed_patch_globs": ["README.md", "docs/**"],
                },
            },
            "transport": {
                "allow_message_bot_for_formal_deliverables": False,
                "allow_brief_in_pair_groups": False,
            },
        },
    }


def make_spec(task_id: str, repo: Path, base: str, *, max_failed_rounds: int = 1) -> dict:
    return {
        "schema_version": "1.1.0",
        "task_id": task_id,
        "title": "Collab runner integration test",
        "objective": "Add app.txt and improve the user guide.",
        "workspace": {"repo_root": str(repo.resolve()), "base_commit": base},
        "frozen_boundaries": {"paths": []},
        "acceptance_commands": [
            {"id": "check-app", "command": "test -f app.txt"}
        ],
        "max_failed_rounds": max_failed_rounds,
        "created_at": FIXED_TS,
    }


FAKE_CLAUDE = r'''#!/usr/bin/env python3
import json
import os
import re
import sys
import time
import uuid
from pathlib import Path

CONFIG_PATH = Path(__file__).resolve().with_suffix(".json")


def load_config():
    try:
        data = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


CFG = load_config()


def log_event(event):
    log_dir = CFG.get("log_dir")
    if not log_dir:
        return
    out = Path(log_dir) / (uuid.uuid4().hex + ".json")
    out.write_text(json.dumps(event, ensure_ascii=False) + "\n", encoding="utf-8")


def wait_for_release():
    started = CFG.get("started_file")
    release = CFG.get("release_file")
    if started:
        Path(started).write_text(str(os.getpid()), encoding="utf-8")
    if release:
        deadline = time.monotonic() + 30
        while not Path(release).exists():
            if time.monotonic() > deadline:
                return False
            time.sleep(0.05)
    return True


def main():
    args = sys.argv[1:]
    prompt = args[args.index("-p") + 1] if "-p" in args else ""
    mode = str(CFG.get("mode") or "pass")
    cwd = Path.cwd()
    if "You are the developer subagent" in prompt:
        if mode == "error_after_edit":
            (cwd / "app.txt").write_text("partial\n", encoding="utf-8")
            (cwd / "README.md").write_text("# Dirty partial\n", encoding="utf-8")
            log_event({"kind": "developer_error", "cwd": str(cwd)})
            print(
                json.dumps(
                    {
                        "is_error": True,
                        "error": "deliberate developer failure after partial edit",
                        "session_id": "fake-dev-error-" + str(os.getpid()),
                    }
                )
            )
            return 0
        if mode == "hold_developer":
            if not wait_for_release():
                print(
                    json.dumps(
                        {
                            "is_error": True,
                            "error": "fake developer timed out waiting for release",
                            "session_id": "fake-dev-timeout-" + str(os.getpid()),
                        }
                    )
                )
                return 0
        (cwd / "app.txt").write_text("hello\n", encoding="utf-8")
        log_event({"kind": "developer", "cwd": str(cwd)})
        print(
            json.dumps(
                {
                    "is_error": False,
                    "result": "implemented app.txt",
                    "session_id": "fake-dev-session-" + str(os.getpid()),
                }
            )
        )
        return 0
    if "Lens mode:" in prompt:
        role_id = re.search(r"Lens role_id:\s*(\S+)", prompt).group(1)
        lens_mode = re.search(r"Lens mode:\s*(\S+)", prompt).group(1)
        log_event(
            {
                "kind": "lens",
                "role_id": role_id,
                "mode": lens_mode,
                "cwd": str(cwd),
            }
        )
        if mode == "block":
            decision = {
                "role_id": role_id,
                "exit_code": 1,
                "defects": [
                    {
                        "file": "app.txt",
                        "line": 1,
                        "rule_id": "blocked-by-test",
                        "summary": "deliberate test block",
                        "repro_cmd": "",
                    }
                ],
                "patch_diff": "",
                "session_id": "fake-lens-session",
            }
        else:
            if lens_mode == "DIRECT_PATCH":
                (cwd / "README.md").write_text("# Improved\n", encoding="utf-8")
                (cwd / "docs").mkdir(exist_ok=True)
                (cwd / "docs" / "guide.md").write_text(
                    "guide v2\n", encoding="utf-8"
                )
            decision = {
                "role_id": role_id,
                "exit_code": 0,
                "defects": [],
                "patch_diff": "",
                "session_id": "fake-lens-session",
            }
        print(
            json.dumps(
                {
                    "is_error": False,
                    "result": json.dumps(decision),
                    "session_id": "fake-lens-session-" + str(os.getpid()),
                }
            )
        )
        return 0
    print(
        json.dumps(
            {
                "is_error": True,
                "error": "unrecognized fake claude prompt",
                "session_id": "fake-error-session",
            }
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
'''


class CollabRunnerTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="collab-runner-test-")
        self.tmp = Path(self._tmp.name)
        self.repo = self.tmp / "repo"
        self.base = init_repo(self.repo)
        self.codync_home = self.tmp / "codync-home"
        profile_path = self.codync_home / "diy" / "team_profile.json"
        profile_path.parent.mkdir(parents=True)
        profile_path.write_text(
            json.dumps(make_profile(), ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
        self.profile_path = profile_path
        self.fake_claude = self.tmp / "fake_claude.py"
        self.fake_claude.write_text(FAKE_CLAUDE, encoding="utf-8", newline="\n")
        self.fake_claude.chmod(self.fake_claude.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
        self.fake_claude_config = self.fake_claude.with_suffix(".json")
        self.log_dir = self.tmp / "fake-logs"
        self.log_dir.mkdir()

    def tearDown(self):
        self._tmp.cleanup()

    def write_fake_config(
        self, *, fake_mode: str = "pass", barrier: dict | None = None
    ) -> None:
        config = {"mode": fake_mode, "log_dir": str(self.log_dir)}
        if barrier:
            config.update(barrier)
        self.fake_claude_config.write_text(
            json.dumps(config, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
            newline="\n",
        )

    def collab_env(self) -> dict:
        env = os.environ.copy()
        env.update(
            {
                "COLLAB_CLAUDE_BIN": str(self.fake_claude),
                "COLLAB_CLAUDE_TIMEOUT": "60",
                "PYTHONDONTWRITEBYTECODE": "1",
            }
        )
        return env

    def collab_command(self, spec_path: Path) -> list[str]:
        return [
            sys.executable,
            str(REPO_ROOT / "tools" / "cli.py"),
            "collab",
            "run",
            "--repo",
            str(self.repo),
            "--spec",
            str(spec_path),
            "--codync-home",
            str(self.codync_home),
            "--profile",
            str(self.profile_path),
            "--timeout",
            "60",
        ]

    def start_collab(
        self,
        spec: dict,
        *,
        fake_mode: str = "pass",
        barrier: dict | None = None,
    ) -> tuple[subprocess.Popen, Path]:
        spec_path = self.tmp / f"{spec['task_id']}.json"
        spec_path.write_text(
            json.dumps(spec, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
        self.write_fake_config(fake_mode=fake_mode, barrier=barrier)
        proc = subprocess.Popen(
            self.collab_command(spec_path),
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
            env=self.collab_env(),
        )
        task_dir = self.codync_home / "blackboard" / "tasks" / spec["task_id"]
        return proc, task_dir

    def run_collab(
        self,
        spec: dict,
        *,
        fake_mode: str = "pass",
        barrier: dict | None = None,
    ) -> tuple[subprocess.CompletedProcess, Path]:
        proc, task_dir = self.start_collab(
            spec, fake_mode=fake_mode, barrier=barrier
        )
        stdout, stderr = proc.communicate(timeout=120)
        return (
            subprocess.CompletedProcess(
                proc.args, proc.returncode, stdout, stderr
            ),
            task_dir,
        )

    def load_collab_runner(self):
        spec = importlib.util.spec_from_file_location(
            "collab_runner_for_tests", BLACKBOARD_ROOT / "collab_runner.py"
        )
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return module

    def read_events(self) -> list[dict]:
        events = []
        for path in sorted(self.log_dir.glob("*.json")):
            events.append(json.loads(path.read_text(encoding="utf-8")))
        return events

    def test_collab_run_done_merges_direct_patch_and_reports_structured_state(self):
        spec = make_spec("task-collab-pass", self.repo, self.base)
        proc, task_dir = self.run_collab(spec)
        self.assertEqual(proc.returncode, 0, proc.stderr + "\n" + proc.stdout)
        lines = [line for line in proc.stdout.splitlines() if line.strip()]
        self.assertEqual(len(lines), 1)
        report = json.loads(lines[0])
        self.assertEqual(report["schema_version"], "1.0.0")
        self.assertEqual(report["status"], "DONE")
        self.assertEqual(report["state"], "DONE")
        self.assertEqual(report["task_id"], "task-collab-pass")
        self.assertEqual(report["repo_root"], str(self.repo.resolve()))
        self.assertEqual(report["target_branch"], "main")
        self.assertEqual(report["base_commit"], self.base)
        self.assertEqual(report["round"], 1)
        self.assertEqual(report["blocked_reason"], None)
        self.assertIsNotNone(report["final_artifact"])
        self.assertEqual(report["branch_after"], "main")
        self.assertTrue(report["repo_clean_after"])
        self.assertEqual(report["repo_status_after"], [])
        self.assertIsNone(report["error"])
        self.assertIsNotNone(report["merge_back"])
        self.assertEqual(report["merge_back"]["target_branch"], "main")
        self.assertEqual(report["merge_back"]["merged_commit"], report["head_after"])
        self.assertEqual(report["duration_s"] >= 0, True)

        saved = json.loads((task_dir / "terminal_report.json").read_text(encoding="utf-8"))
        self.assertEqual(saved["status"], report["status"])
        self.assertEqual(saved["task_id"], report["task_id"])
        self.assertEqual(saved["task_dir"], str(task_dir.resolve()))
        self.assertEqual(saved["head_after"], report["head_after"])
        self.assertEqual(saved["merge_back"], report["merge_back"])

        bundle = report["review_bundle"]
        self.assertIsNotNone(bundle)
        self.assertEqual(bundle["status"], "PASS")
        self.assertEqual(bundle["defect_count"], 0)
        modes = {entry["role_id"]: entry["mode"] for entry in bundle["lenses"]}
        self.assertEqual(
            modes, {"verdict-lens": VERDICT_ONLY, "patch-lens": DIRECT_PATCH}
        )
        self.assertTrue(all(entry["exit_code"] == 0 for entry in bundle["lenses"]))
        self.assertEqual(len(bundle["applied_patches"]), 1)
        verdict = report["latest_verdict"]
        self.assertIsNotNone(verdict)
        self.assertEqual(verdict["exit_code"], 0)
        self.assertEqual({check["id"] for check in verdict["checks"]}, set(modes))

        events = self.read_events()
        self.assertEqual(len(events), 3)
        lens_events = [event for event in events if event["kind"] == "lens"]
        self.assertEqual({event["role_id"] for event in lens_events}, {"verdict-lens", "patch-lens"})
        self.assertEqual({event["mode"] for event in lens_events}, {VERDICT_ONLY, DIRECT_PATCH})
        self.assertEqual(sum(1 for event in events if event["kind"] == "developer"), 1)

        self.assertEqual((self.repo / "app.txt").read_text(encoding="utf-8"), "hello\n")
        self.assertEqual((self.repo / "README.md").read_text(encoding="utf-8"), "# Improved\n")
        self.assertEqual((self.repo / "docs" / "guide.md").read_text(encoding="utf-8"), "guide v2\n")
        status = run_git(self.repo, "status", "--porcelain").stdout
        self.assertEqual(status, "")
        branch = run_git(self.repo, "symbolic-ref", "--quiet", "--short", "HEAD").stdout.strip()
        self.assertEqual(branch, "main")
        head = run_git(self.repo, "rev-parse", "HEAD").stdout.strip()
        self.assertEqual(head, report["head_after"])
        self.assertNotEqual(head, self.base)
        run_git(self.repo, "merge-base", "--is-ancestor", self.base, head)

    def test_collab_run_blocked_reports_terminal_state_and_leaves_target_clean(self):
        spec = make_spec("task-collab-block", self.repo, self.base, max_failed_rounds=1)
        proc, task_dir = self.run_collab(spec, fake_mode="block")
        self.assertEqual(proc.returncode, 1, proc.stderr + "\n" + proc.stdout)
        lines = [line for line in proc.stdout.splitlines() if line.strip()]
        self.assertEqual(len(lines), 1)
        report = json.loads(lines[0])
        self.assertEqual(report["status"], "BLOCKED_FOR_HUMAN")
        self.assertEqual(report["state"], "BLOCKED_FOR_HUMAN")
        self.assertEqual(report["failed_rounds"], 1)
        self.assertEqual(report["max_failed_rounds"], 1)
        self.assertIsNotNone(report["blocked_reason"])
        self.assertIsNone(report["final_artifact"])
        self.assertIsNone(report["merge_back"])
        self.assertEqual(report["branch_after"], "main")
        self.assertTrue(report["repo_clean_after"])
        self.assertEqual(report["repo_status_after"], [])
        self.assertEqual(report["latest_verdict"]["exit_code"], 1)
        bundle = report["review_bundle"]
        self.assertIsNotNone(bundle)
        self.assertTrue(any(d["rule_id"] == "blocked-by-test" for d in bundle["defects"]))
        saved = json.loads((task_dir / "terminal_report.json").read_text(encoding="utf-8"))
        self.assertEqual(saved["status"], report["status"])
        self.assertEqual(saved["task_id"], report["task_id"])
        self.assertEqual(saved["task_dir"], str(task_dir.resolve()))
        self.assertEqual(saved["head_after"], report["head_after"])
        self.assertEqual(saved["merge_back"], report["merge_back"])

        self.assertEqual(run_git(self.repo, "symbolic-ref", "--quiet", "--short", "HEAD").stdout.strip(), "main")
        self.assertEqual(run_git(self.repo, "rev-parse", "HEAD").stdout.strip(), self.base)
        self.assertFalse((self.repo / "app.txt").exists())
        self.assertEqual((self.repo / "README.md").read_text(encoding="utf-8"), "# Base\n")
        self.assertEqual(run_git(self.repo, "status", "--porcelain").stdout, "")

    def test_collab_run_developer_error_restores_clean_target_worktree(self):
        spec = make_spec("task-collab-error", self.repo, self.base, max_failed_rounds=1)
        proc, task_dir = self.run_collab(spec, fake_mode="error_after_edit")
        self.assertEqual(proc.returncode, 1, proc.stderr + "\n" + proc.stdout)
        lines = [line for line in proc.stdout.splitlines() if line.strip()]
        self.assertEqual(len(lines), 1)
        report = json.loads(lines[0])
        self.assertEqual(report["status"], "ERROR")
        self.assertEqual(report["state"], "IN_PROGRESS")
        self.assertEqual(report["task_id"], "task-collab-error")
        self.assertEqual(report["branch_after"], "main")
        self.assertEqual(report["head_after"], self.base)
        self.assertTrue(report["repo_clean_after"])
        self.assertEqual(report["repo_status_after"], [])
        self.assertIsNone(report["merge_back"])
        self.assertIsNone(report["final_artifact"])
        self.assertIn("deliberate developer failure after partial edit", report["error"])
        saved = json.loads((task_dir / "terminal_report.json").read_text(encoding="utf-8"))
        self.assertEqual(saved["status"], "ERROR")
        self.assertEqual(saved["task_id"], "task-collab-error")
        self.assertEqual(saved["repo_status_after"], [])

        self.assertEqual(run_git(self.repo, "symbolic-ref", "--quiet", "--short", "HEAD").stdout.strip(), "main")
        self.assertEqual(run_git(self.repo, "rev-parse", "HEAD").stdout.strip(), self.base)
        self.assertEqual(run_git(self.repo, "status", "--porcelain").stdout, "")
        self.assertFalse((self.repo / "app.txt").exists())
        self.assertEqual((self.repo / "README.md").read_text(encoding="utf-8"), "# Base\n")
        self.assertEqual((self.repo / "docs" / "guide.md").read_text(encoding="utf-8"), "base guide\n")
        events = self.read_events()
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0]["kind"], "developer_error")

    def test_collab_run_preflight_rejects_dirty_repo_without_creating_task(self):
        (self.repo / "README.md").write_text("# Dirty\n", encoding="utf-8")
        spec = make_spec("task-collab-dirty", self.repo, self.base)
        proc, task_dir = self.run_collab(spec)
        self.assertEqual(proc.returncode, 2, proc.stderr + "\n" + proc.stdout)
        lines = [line for line in proc.stdout.splitlines() if line.strip()]
        self.assertEqual(len(lines), 1)
        report = json.loads(lines[0])
        self.assertEqual(report["status"], "PRECHECK_FAILED")
        self.assertIn("clean", report["error"])
        self.assertFalse(task_dir.exists())
        self.assertEqual(run_git(self.repo, "rev-parse", "HEAD").stdout.strip(), self.base)
        self.assertEqual(self.read_events(), [])

    def test_collab_run_preflight_fails_when_repo_lock_is_busy(self):
        lock_path = self.repo / ".git" / "codync-collab.lock"
        spec = make_spec("task-collab-lock-held", self.repo, self.base)
        with file_lock(lock_path, timeout=0, name="held-by-test"):
            proc, task_dir = self.run_collab(spec)
        self.assertEqual(proc.returncode, 2, proc.stderr + "\n" + proc.stdout)
        lines = [line for line in proc.stdout.splitlines() if line.strip()]
        self.assertEqual(len(lines), 1)
        report = json.loads(lines[0])
        self.assertEqual(report["status"], "PRECHECK_FAILED")
        error = report["error"].lower()
        self.assertIn("lock", error)
        self.assertIn("busy", error)
        self.assertFalse(task_dir.exists())
        self.assertEqual(self.read_events(), [])

    def test_collab_run_concurrent_lock_blocks_second_and_releases(self):
        started = self.tmp / "worker-started"
        release = self.tmp / "worker-release"
        spec1 = make_spec("task-collab-lock-first", self.repo, self.base)
        proc1, task_dir1 = self.start_collab(
            spec1,
            fake_mode="hold_developer",
            barrier={
                "started_file": str(started),
                "release_file": str(release),
            },
        )
        try:
            deadline = time.monotonic() + 30
            while not started.exists():
                if proc1.poll() is not None:
                    out, err = proc1.communicate()
                    self.fail(f"first run exited early: {out}\n{err}")
                if time.monotonic() > deadline:
                    self.fail("first collab run never started fake worker")
                time.sleep(0.05)

            spec2 = make_spec("task-collab-lock-second", self.repo, self.base)
            proc2, task_dir2 = self.run_collab(spec2, fake_mode="pass")
            self.assertEqual(proc2.returncode, 2, proc2.stderr + "\n" + proc2.stdout)
            lines = [line for line in proc2.stdout.splitlines() if line.strip()]
            self.assertEqual(len(lines), 1)
            report2 = json.loads(lines[0])
            self.assertEqual(report2["status"], "PRECHECK_FAILED")
            error = report2["error"].lower()
            self.assertIn("lock", error)
            self.assertIn("busy", error)
            self.assertFalse(task_dir2.exists())

            release.write_text("go\n", encoding="utf-8")
            out1, err1 = proc1.communicate(timeout=120)
        finally:
            if proc1.poll() is None:
                try:
                    release.write_text("go\n", encoding="utf-8")
                except OSError:
                    pass
                proc1.kill()
                proc1.communicate()

        self.assertEqual(proc1.returncode, 0, err1 + "\n" + out1)
        lines1 = [line for line in out1.splitlines() if line.strip()]
        self.assertEqual(len(lines1), 1)
        report1 = json.loads(lines1[0])
        self.assertEqual(report1["status"], "DONE")
        self.assertEqual(report1["task_id"], "task-collab-lock-first")
        self.assertTrue(task_dir1.is_dir())
        events = self.read_events()
        self.assertEqual(len(events), 3)
        self.assertEqual(
            sum(1 for event in events if event["kind"] == "developer"), 1
        )

        lock_path = self.repo / ".git" / "codync-collab.lock"
        with file_lock(lock_path, timeout=0, name="reacquire-after-first"):
            pass

    def test_linked_worktree_lock_path_resolves_to_common_git_dir(self):
        worktree = self.tmp / "linked-worktree"
        run_git(
            self.repo,
            "worktree",
            "add",
            "-q",
            "-b",
            "linked-branch",
            str(worktree),
            self.base,
        )
        module = self.load_collab_runner()
        lock_path = module._lock_path_for_repo(worktree.resolve())
        expected = (self.repo / ".git" / "codync-collab.lock").resolve()
        self.assertEqual(lock_path, expected)
        self.assertFalse(
            lock_path.is_relative_to((self.repo / ".git" / "worktrees").resolve())
        )

    def _run_collab_in_process(self, spec: dict, patch_factory):
        spec_path = self.tmp / f"{spec['task_id']}.json"
        spec_path.write_text(
            json.dumps(spec, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
        self.write_fake_config(fake_mode="pass")
        module = self.load_collab_runner()
        argv = [
            "run",
            "--repo",
            str(self.repo),
            "--spec",
            str(spec_path),
            "--codync-home",
            str(self.codync_home),
            "--profile",
            str(self.profile_path),
            "--timeout",
            "60",
        ]
        env = {
            "COLLAB_CLAUDE_BIN": str(self.fake_claude),
            "PYTHONDONTWRITEBYTECODE": "1",
        }
        stdout = io.StringIO()
        with mock.patch.dict(os.environ, env):
            with patch_factory(module):
                with contextlib.redirect_stdout(stdout):
                    rc = module.main(argv)
        return rc, stdout.getvalue()

    def _assert_merge_failed_cleanup(
        self,
        spec: dict,
        rc: int,
        stdout: str,
        expected_error: str,
    ) -> dict:
        self.assertEqual(rc, 1, stdout)
        lines = [line for line in stdout.splitlines() if line.strip()]
        self.assertEqual(len(lines), 1)
        report = json.loads(lines[0])
        self.assertEqual(report["status"], "MERGE_FAILED")
        self.assertEqual(report["state"], "DONE")
        self.assertIn(expected_error, report["error"])
        task_id = spec["task_id"]
        task_dir = self.codync_home / "blackboard" / "tasks" / task_id
        saved = json.loads(
            (task_dir / "terminal_report.json").read_text(encoding="utf-8")
        )
        self.assertEqual(saved["status"], "MERGE_FAILED")
        self.assertEqual(saved["error"], report["error"])
        self.assertEqual(saved["task_id"], task_id)

        self.assertEqual(
            run_git(self.repo, "symbolic-ref", "--quiet", "--short", "HEAD")
            .stdout.strip(),
            "main",
        )
        self.assertEqual(
            run_git(self.repo, "rev-parse", "HEAD").stdout.strip(), self.base
        )
        self.assertEqual(run_git(self.repo, "status", "--porcelain").stdout, "")
        self.assertFalse((self.repo / "app.txt").exists())
        self.assertEqual(
            (self.repo / "README.md").read_text(encoding="utf-8"), "# Base\n"
        )
        self.assertEqual(
            (self.repo / "docs" / "guide.md").read_text(encoding="utf-8"),
            "base guide\n",
        )
        final_artifact = report["final_artifact"]
        self.assertIsNotNone(final_artifact)
        run_git(
            self.repo,
            "rev-parse",
            "--verify",
            f"refs/heads/{final_artifact['branch']}",
        )
        run_git(
            self.repo,
            "rev-parse",
            "--verify",
            f"refs/heads/dev-{task_id}-r001",
        )
        return report

    def test_collab_run_merge_failed_on_checkout_restores_target_clean(self):
        spec = make_spec("task-collab-checkout-fail", self.repo, self.base)

        def patch_factory(module):
            real_checkout = module._checkout_target
            calls = {"count": 0}

            def flaky_checkout(repo, branch):
                calls["count"] += 1
                if calls["count"] == 1:
                    return "injected checkout failure"
                return real_checkout(repo, branch)

            return mock.patch.object(
                module, "_checkout_target", side_effect=flaky_checkout
            )

        rc, stdout = self._run_collab_in_process(spec, patch_factory)
        report = self._assert_merge_failed_cleanup(
            spec,
            rc,
            stdout,
            "could not check out target branch: injected checkout failure",
        )
        self.assertEqual(report["branch_after"], "main")
        self.assertEqual(report["head_after"], self.base)
        self.assertTrue(report["repo_clean_after"])

    def test_collab_run_merge_failed_on_merge_restores_target_clean(self):
        spec = make_spec("task-collab-merge-fail", self.repo, self.base)

        def patch_factory(module):
            return mock.patch.object(
                module,
                "merge_patch_back",
                side_effect=RuntimeError("injected merge failure"),
            )

        rc, stdout = self._run_collab_in_process(spec, patch_factory)
        report = self._assert_merge_failed_cleanup(
            spec,
            rc,
            stdout,
            "RuntimeError: injected merge failure",
        )
        self.assertEqual(report["branch_after"], "main")
        self.assertEqual(report["head_after"], self.base)
        self.assertTrue(report["repo_clean_after"])


if __name__ == "__main__":
    unittest.main()
