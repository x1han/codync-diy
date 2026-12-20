"""End-to-end tests for `codync-diy collab run` with a fake claude CLI."""

from __future__ import annotations

import json
import os
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

BLACKBOARD_ROOT = Path(__file__).resolve().parents[1]
REPO_ROOT = BLACKBOARD_ROOT.parents[1]
if str(BLACKBOARD_ROOT) not in sys.path:
    sys.path.insert(0, str(BLACKBOARD_ROOT))

from core.lenses import DIRECT_PATCH, VERDICT_ONLY  # noqa: E402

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
import uuid
from pathlib import Path


def log_event(event):
    log_dir = os.environ.get("FAKE_CLAUDE_LOG_DIR")
    if not log_dir:
        return
    out = Path(log_dir) / (uuid.uuid4().hex + ".json")
    out.write_text(json.dumps(event, ensure_ascii=False) + "\n", encoding="utf-8")


def main():
    args = sys.argv[1:]
    prompt = args[args.index("-p") + 1] if "-p" in args else ""
    mode = os.environ.get("FAKE_CLAUDE_MODE", "pass")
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
        self.log_dir = self.tmp / "fake-logs"
        self.log_dir.mkdir()

    def tearDown(self):
        self._tmp.cleanup()

    def run_collab(self, spec: dict, *, fake_mode: str = "pass") -> tuple[subprocess.CompletedProcess, Path]:
        spec_path = self.tmp / f"{spec['task_id']}.json"
        spec_path.write_text(
            json.dumps(spec, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
        env = os.environ.copy()
        env.update(
            {
                "COLLAB_CLAUDE_BIN": str(self.fake_claude),
                "COLLAB_CLAUDE_TIMEOUT": "60",
                "FAKE_CLAUDE_MODE": fake_mode,
                "FAKE_CLAUDE_LOG_DIR": str(self.log_dir),
                "PYTHONDONTWRITEBYTECODE": "1",
            }
        )
        proc = subprocess.run(
            [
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
            ],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            env=env,
            timeout=120,
        )
        task_dir = self.codync_home / "blackboard" / "tasks" / spec["task_id"]
        return proc, task_dir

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


if __name__ == "__main__":
    unittest.main()
