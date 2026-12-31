#!/usr/bin/env python3
"""Focused tests for extensions/wt.manage/wt_manage.py (stdlib only)."""

from __future__ import annotations

import copy
import io
import json
import os
import sqlite3
import stat
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

ROOT = Path(__file__).resolve().parents[3]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from core import profile as core_profile  # noqa: E402
import importlib.util  # noqa: E402

_WT_SCRIPT = ROOT / "extensions" / "wt.manage" / "wt_manage.py"
_spec = importlib.util.spec_from_file_location("wt_manage_under_test", _WT_SCRIPT)
wt_manage = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(wt_manage)

FAKE_AM_SCRIPT = """#!/usr/bin/env python3
import json
import os
import sys

variant = os.environ.get("FAKE_AM_VARIANT", "062")
log_path = os.environ.get("FAKE_AM_LOG")
if log_path:
    with open(log_path, "a", encoding="utf-8") as handle:
        handle.write(json.dumps({"argv": sys.argv[1:], "path": os.environ.get("PATH", "")}) + "\\n")

argv = sys.argv[1:]


def repo_arg():
    if "--repo" in argv:
        index = argv.index("--repo")
        if index + 1 < len(argv):
            return argv[index + 1]
    return ""


def unknown(choice, choices):
    quoted = ", ".join(repr(item) for item in choices)
    print(
        f"am: error: argument command: invalid choice: {choice!r} (choose from {quoted})",
        file=sys.stderr,
    )
    return 2


def emit(payload):
    print(json.dumps(payload))


def fail_if_requested(command):
    fail_cmd = os.environ.get("FAKE_AM_FAIL_CMD", "")
    if fail_cmd and fail_cmd == command:
        emit({"status": "failed"})
        sys.exit(int(os.environ.get("FAKE_AM_FAIL_RC", "1")))


def default_attach_payload():
    payload = {
        "command": "attach",
        "repo": repo_arg(),
        "local": True,
        "exit_code": 0,
        "git_hook": {"status": "skipped", "exit_code": 0},
        "hosts": {"claude": {"status": "ok", "exit_code": 0}},
        "reminder_sync": {"status": "ok"},
        "probes": [],
        "warnings": [],
        "doctor": {"exit_code": 0, "notes": []},
    }
    if variant == "070" and "--mode" in argv:
        index = argv.index("--mode")
        if index + 1 < len(argv):
            payload["mode"] = argv[index + 1]
    return payload


def default_status_payload():
    repo = repo_arg()
    return {
        "command": "status",
        "repo": repo,
        "project_root": repo,
        "exit_code": 0,
        "git_state": {"branch": None, "detached": False},
        "config": {"status": "ok"},
        "agents_md": {"status": "ok"},
        "reminder": {"status": "ok", "notes": []},
        "hooks": {"status": "ok"},
        "ci": {"status": "ok"},
        "topology": {
            "worktrees": [
                {
                    "path": repo,
                    "head": "",
                    "branch": None,
                    "detached": False,
                    "bare": False,
                    "prunable": False,
                    "is_default_branch": False,
                    "clean": True,
                    "ahead": 0,
                    "behind": 0,
                    "ignored": False,
                    "unlanded": False,
                }
            ]
        },
        "unlanded": [],
        "excludes": [],
    }


def default_payload():
    if command == "attach":
        return default_attach_payload()
    if command == "status":
        return default_status_payload()
    return {"status": "ok", "exit_code": 0}


if os.environ.get("FAKE_AM_HELP_FAIL") and "--help" in argv:
    print("help probe exploded", file=sys.stderr)
    sys.exit(2)

if argv[:1] == ["attach"] and "--help" in argv[1:]:
    if variant == "070":
        print(
            "usage: am attach [-h] --repo REPO [-m MODE] "
            "--actor ACTOR --task-id TASK [--local] [--json]"
        )
        print("")
        print("options:")
        print("  --repo REPO   repository root")
        print("  -m, --mode {dev,readonly}   attach mode")
        print("  --actor ACTOR   actor id")
        print("  --task-id TASK   task id")
        print("  --local   local worktree")
        print("  --json   json output")
        sys.exit(0)
    if variant == "062":
        print("usage: am attach [-h] --repo REPO [--local] [--json]")
        print("")
        print("options:")
        print("  --repo REPO   repository root")
        print("  --local   local worktree")
        print("  --json   json output")
        sys.exit(0)
    sys.exit(unknown("attach", ["doctor", "status", "log", "local"]))

if argv[:2] == ["worktree", "check-close"] and "--help" in argv[2:]:
    if variant == "070":
        print("usage: am worktree check-close [-h] --repo REPO [--json]")
        print("")
        print("options:")
        print("  --repo REPO   worktree root")
        print("  --json   json output")
        sys.exit(0)
    sys.exit(unknown("worktree", ["attach", "doctor", "status", "log", "local"]))

if not argv:
    sys.exit(unknown("", ["attach", "doctor", "status", "log", "local"]))

command = argv[0]
mode = os.environ.get("FAKE_AM_MODE", "ok")

if variant == "noattach":
    if command == "attach":
        sys.exit(unknown(command, ["doctor", "status", "log", "local"]))
    if command not in ("doctor", "status", "log", "local"):
        sys.exit(unknown(command, ["doctor", "status", "log", "local"]))

if variant != "noattach" and command == "attach":
    fail_if_requested("attach")
    if variant == "062" and ("--mode" in argv or "--actor" in argv):
        print("am: error: unrecognized arguments", file=sys.stderr)
        sys.exit(2)
elif variant == "070" and command == "worktree":
    if argv[1:2] == ["check-close"]:
        fail_if_requested("check-close")
        emit({"status": "ok"})
        sys.exit(0)
    sys.exit(unknown(argv[1] if len(argv) > 1 else "", ["check-close"]))
elif command not in ("doctor", "status", "log", "local"):
    sys.exit(unknown(command, ["attach", "doctor", "status", "log", "local"]))
elif command in ("doctor", "status", "log", "local"):
    fail_if_requested(command)

if mode == "nonzero":
    emit({"status": "failed"})
    sys.exit(1)
if mode == "rc2":
    emit({"status": "failed"})
    sys.exit(2)
if mode == "malformed":
    print("this is not json")
    sys.exit(0)

prefix = {"attach": "ATTACH", "status": "STATUS"}.get(command)
if prefix and mode == "ok":
    raw_stdout = os.environ.get(f"FAKE_AM_{prefix}_STDOUT")
    if raw_stdout is not None:
        sys.stdout.write(raw_stdout.replace("{repo}", repo_arg()))
        sys.exit(int(os.environ.get(f"FAKE_AM_{prefix}_RC", "0")))
    raw_payload = os.environ.get(f"FAKE_AM_{prefix}_PAYLOAD")
    if raw_payload is not None:
        sys.stdout.write(raw_payload.replace("{repo}", repo_arg()))
        sys.exit(int(os.environ.get(f"FAKE_AM_{prefix}_RC", "0")))
    payload = default_payload()
    exit_env = os.environ.get(f"FAKE_AM_{prefix}_EXIT_CODE")
    if exit_env is not None:
        payload["exit_code"] = int(exit_env)
    if command == "status" and os.environ.get("FAKE_AM_STATUS_REMINDER_DRIFT"):
        payload["reminder"] = {
            "status": "REMINDER_DRIFT",
            "notes": ["reminder drift detected"],
        }
    rc_env = os.environ.get(f"FAKE_AM_{prefix}_RC")
    rc = int(rc_env) if rc_env is not None else 0
    emit(payload)
    sys.exit(rc)

payload = default_payload()
if mode == "exit-code":
    payload["exit_code"] = 2
elif mode == "exit-code-1":
    payload["exit_code"] = 1
elif mode == "exit-code-bool":
    payload["exit_code"] = False
emit(payload)
sys.exit(0)
"""


def am_commands(log_path: Path, *, include_help: bool = False) -> list[dict]:
    if not log_path.exists():
        return []
    calls = []
    for line in log_path.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        entry = json.loads(line)
        if not include_help and "--help" in entry["argv"]:
            continue
        calls.append(entry)
    return calls


def am_attach_payload(**overrides) -> dict:
    payload = {
        "command": "attach",
        "repo": "{repo}",
        "local": True,
        "exit_code": 0,
        "git_hook": {"status": "skipped", "exit_code": 0},
        "hosts": {"claude": {"status": "ok", "exit_code": 0}},
        "reminder_sync": {"status": "ok"},
        "probes": [],
        "warnings": [],
        "doctor": {"exit_code": 0, "notes": []},
    }
    payload.update(overrides)
    return payload


def am_worktree_row(path: str = "{repo}", **overrides) -> dict:
    row = {
        "path": path,
        "head": "",
        "branch": None,
        "detached": False,
        "bare": False,
        "prunable": False,
        "is_default_branch": False,
        "clean": True,
        "ahead": 0,
        "behind": 0,
        "ignored": False,
        "unlanded": False,
    }
    row.update(overrides)
    return row


def am_status_payload(**overrides) -> dict:
    payload = {
        "command": "status",
        "repo": "{repo}",
        "project_root": "{repo}",
        "exit_code": 0,
        "git_state": {"branch": None, "detached": False},
        "config": {"status": "ok"},
        "agents_md": {"status": "ok"},
        "reminder": {"status": "ok", "notes": []},
        "hooks": {"status": "ok"},
        "ci": {"status": "ok"},
        "topology": {"worktrees": [am_worktree_row()]},
        "unlanded": [],
        "excludes": [],
    }
    payload.update(overrides)
    return payload


def json_env(payload: dict) -> str:
    return json.dumps(payload)


def run_git(cwd, *args, check=True):
    env = os.environ.copy()
    env["GIT_TERMINAL_PROMPT"] = "0"
    env["LC_ALL"] = "C"
    proc = subprocess.run(
        ["git", "-C", str(cwd), *args],
        capture_output=True,
        text=True,
        encoding="utf-8",
        env=env,
    )
    if check and proc.returncode != 0:
        raise AssertionError(
            f"git {' '.join(args)} failed rc={proc.returncode}: {proc.stderr}"
        )
    return proc


def advance_remote(fx, name="remote-advance.txt"):
    other = fx.base / "other-clone"
    run_git(fx.base, "clone", "-b", "main", str(fx.remote), str(other))
    run_git(other, "config", "user.email", "test@example.invalid")
    run_git(other, "config", "user.name", "Test User")
    (other / name).write_text("remote advance\n", encoding="utf-8")
    run_git(other, "add", name)
    run_git(other, "commit", "-m", "remote advance")
    run_git(other, "push", "origin", "main")
    return run_git(other, "rev-parse", "HEAD").stdout.strip()


class Fixture:
    def __init__(
        self,
        testcase: unittest.TestCase,
        *,
        with_am: bool = False,
        with_remote: bool = True,
        project_overrides: dict | None = None,
    ):
        self.td = tempfile.TemporaryDirectory(prefix="wt-manage-test-")
        testcase.addCleanup(self.td.cleanup)
        self.base = Path(self.td.name)
        self.home = self.base / "home"
        self.worktrees = self.base / "worktrees"
        self.remote = self.base / "remote.git"
        self.repo = self.base / "repo"
        self.bin_dir = self.base / "bin"
        self.am_bin = self.bin_dir / "am"
        self.profile_path = self.home / "diy" / "team_profile.json"
        self.overrides = dict(project_overrides or {})
        self.with_remote = with_remote
        self._setup_repo(with_am=with_am)
        self._setup_am()
        self.write_profile()

    def _setup_repo(self, *, with_am: bool) -> None:
        if self.with_remote:
            run_git(self.base, "init", "--bare", str(self.remote))
        self.repo.mkdir()
        run_git(self.repo, "init")
        run_git(self.repo, "symbolic-ref", "HEAD", "refs/heads/main")
        run_git(self.repo, "config", "user.email", "test@example.invalid")
        run_git(self.repo, "config", "user.name", "Test User")
        (self.repo / "README.md").write_text("hello\n", encoding="utf-8")
        (self.repo / ".gitignore").write_text("ignored/\nlogs/\n", encoding="utf-8")
        if with_am:
            (self.repo / ".am").mkdir()
            (self.repo / ".am" / "project.json").write_text(
                '{"name":"example"}\n', encoding="utf-8"
            )
        run_git(self.repo, "add", ".")
        run_git(self.repo, "commit", "-m", "initial commit")
        if self.with_remote:
            run_git(self.repo, "remote", "add", "origin", str(self.remote))
            run_git(self.repo, "push", "-u", "origin", "main")

    def _setup_am(self) -> None:
        self.bin_dir.mkdir(parents=True, exist_ok=True)
        self.am_bin.write_text(FAKE_AM_SCRIPT, encoding="utf-8")
        os.chmod(self.am_bin, 0o755)

    def project_config(self) -> dict:
        cfg = {
            "repo": str(self.repo),
            "am_bin": str(self.am_bin),
        }
        cfg.update(self.overrides)
        return cfg

    def write_profile(self, *, include_projects: bool = True) -> None:
        profile = {
            "schema": "bpc.manage/v1",
            "company": {"id": "example-org", "name": "Example Org"},
            "members": {
                "example-admin": {
                    "name": "Example Admin",
                    "title": "Admin",
                    "identity_anchor": "Admin anchor.",
                    "governance_role": "admin",
                },
                "worker-one": {
                    "name": "Worker One",
                    "title": "Worker",
                    "identity_anchor": "Worker anchor.",
                    "governance_role": "member",
                    "capabilities": ["worker:code"],
                },
            },
            "worktree_root": str(self.worktrees),
        }
        if include_projects:
            profile["projects"] = {"demo": self.project_config()}
        self.profile_path.parent.mkdir(parents=True, exist_ok=True)
        self.profile_path.write_text(
            json.dumps(profile, indent=2) + "\n", encoding="utf-8"
        )

    def base_args(self, command: str) -> list[str]:
        return [
            command,
            "--profile",
            str(self.profile_path),
            "--codync-home",
            str(self.home),
        ]

    def open_args(self, task="task-1", bot="worker-one", mode="dev", extra=None):
        return self.base_args("open") + [
            "--project",
            "demo",
            "--bot",
            bot,
            "--task",
            task,
            "--mode",
            mode,
        ] + list(extra or [])

    def open_dev(self, task="task-1", extra=None):
        code, out, err = run_wt(self.open_args(task=task, extra=extra))
        if code != 0:
            raise AssertionError(f"open failed rc={code}: {err}\n{out}")
        return json.loads(out), code, err

    @property
    def ledger_path(self) -> Path:
        return self.home / "diy" / "worktrees.json"

    def read_ledger(self) -> dict:
        return json.loads(self.ledger_path.read_text(encoding="utf-8"))

    def write_ledger(self, doc: dict) -> None:
        self.ledger_path.write_text(
            json.dumps(doc, indent=2, sort_keys=True) + "\n", encoding="utf-8"
        )


def run_wt(args, extra_env=None):
    out = io.StringIO()
    err = io.StringIO()
    old_env = os.environ.copy()
    if extra_env:
        os.environ.update(extra_env)
    try:
        with redirect_stdout(out), redirect_stderr(err):
            try:
                code = wt_manage.main(list(args))
            except SystemExit as exc:
                code = int(exc.code) if isinstance(exc.code, int) else 2
    finally:
        os.environ.clear()
        os.environ.update(old_env)
    return code, out.getvalue(), err.getvalue()


POSIX_ONLY = unittest.skipUnless(
    os.name == "posix", "worktree lifecycle requires POSIX/Linux semantics"
)


@POSIX_ONLY
class WorktreeOpenTests(unittest.TestCase):
    def test_open_dev_fetch_base_branch_path_lease_mode_and_json(self):
        fx = Fixture(self)
        payload, code, err = fx.open_dev()
        self.assertEqual(code, 0)
        self.assertEqual(err, "")
        required = {
            "pathA",
            "path",
            "project",
            "bot",
            "task",
            "mode",
            "branch",
            "base_ref",
            "base_sha",
            "am_status",
            "fetch",
            "links",
            "warnings",
        }
        self.assertEqual(set(payload), required)
        self.assertEqual(payload["warnings"], [])
        self.assertEqual(payload["pathA"], payload["path"])
        expected_path = fx.worktrees / "demo" / "worker-one" / "task-1"
        self.assertEqual(payload["path"], str(expected_path))
        self.assertEqual(payload["project"], "demo")
        self.assertEqual(payload["bot"], "worker-one")
        self.assertEqual(payload["task"], "task-1")
        self.assertEqual(payload["mode"], "dev")
        self.assertEqual(payload["branch"], "wt/worker-one/task-1")
        self.assertEqual(payload["base_ref"], "refs/remotes/origin/main")
        self.assertEqual(payload["am_status"], "not_configured")
        self.assertEqual(payload["fetch"], "fetched")
        self.assertEqual(payload["links"], [])
        main_sha = run_git(fx.repo, "rev-parse", "refs/remotes/origin/main").stdout.strip()
        self.assertEqual(payload["base_sha"], main_sha)
        self.assertTrue(expected_path.is_dir())
        head = run_git(expected_path, "rev-parse", "HEAD").stdout.strip()
        self.assertEqual(head, main_sha)
        branch = run_git(expected_path, "rev-parse", "--abbrev-ref", "HEAD").stdout.strip()
        self.assertEqual(branch, "wt/worker-one/task-1")
        self.assertTrue(fx.ledger_path.is_file())
        lock_path = fx.home / "diy" / "worktrees.lock"
        self.assertTrue(lock_path.is_file())
        if os.name == "posix":
            self.assertEqual(stat.S_IMODE(fx.ledger_path.stat().st_mode), 0o600)
            self.assertEqual(stat.S_IMODE(lock_path.stat().st_mode), 0o600)
        ledger = fx.read_ledger()
        self.assertEqual(ledger["schema"], "codync-diy/worktree-leases/v1")
        self.assertEqual(len(ledger["leases"]), 1)
        lease = ledger["leases"][0]
        self.assertEqual(lease["status"], "open")
        self.assertEqual(lease["base_ref"], "refs/remotes/origin/main")
        self.assertEqual(lease["base_sha"], main_sha)
        self.assertEqual(lease["path"], str(expected_path))
        self.assertIsNone(lease["close_reason"])
        self.assertIsNone(lease["closed_at"])
        self.assertIsNone(lease["closing_at"])
        self.assertFalse(lease["branch_deleted"])
        self.assertTrue(lease["created_at"].endswith("Z"))

        # Verify mode: detached HEAD, null branch, no pre-existing branch.
        vm = json.loads(
            run_wt(fx.open_args(task="task-verify", mode="verify"))[1]
        )
        self.assertEqual(vm["mode"], "verify")
        self.assertIsNone(vm["branch"])
        vpath = Path(vm["path"])
        self.assertTrue(vpath.is_dir())
        sym = run_git(vpath, "symbolic-ref", "-q", "HEAD", check=False)
        self.assertNotEqual(sym.returncode, 0)
        abbrev = run_git(vpath, "rev-parse", "--abbrev-ref", "HEAD").stdout.strip()
        self.assertEqual(abbrev, "HEAD")
        lease2 = fx.read_ledger()["leases"][1]
        self.assertIsNone(lease2["branch"])
        self.assertEqual(lease2["mode"], "verify")

        # Duplicate active task is rejected without removing existing state.
        dup_code, dup_out, dup_err = run_wt(fx.open_args(task="task-1"))
        self.assertEqual(dup_code, 1)
        self.assertIn("active lease", dup_err)
        self.assertEqual(len(fx.read_ledger()["leases"]), 2)
        self.assertTrue(expected_path.is_dir())

    def test_open_no_fetch_and_no_remote_status(self):
        fx = Fixture(self)
        code, out, err = run_wt(fx.open_args(task="no-fetch", extra=["--no-fetch"]))
        self.assertEqual(code, 0, err)
        payload = json.loads(out)
        self.assertEqual(payload["fetch"], "skipped_disabled")
        self.assertEqual(payload["base_ref"], "refs/remotes/origin/main")

        fx2 = Fixture(self, with_remote=False)
        code2, out2, err2 = run_wt(fx2.open_args(task="local-base"))
        self.assertEqual(code2, 0, err2)
        payload2 = json.loads(out2)
        self.assertEqual(payload2["fetch"], "skipped_no_remote")
        self.assertEqual(payload2["base_ref"], "refs/heads/main")

    def test_open_rejects_dirty_or_wrong_branch_main(self):
        fx = Fixture(self)
        readme = fx.repo / "README.md"
        original = readme.read_text(encoding="utf-8")
        readme.write_text(original + "dirty\n", encoding="utf-8")
        dest = fx.worktrees / "demo" / "worker-one" / "task-1"
        code, out, err = run_wt(fx.open_args(task="task-1"))
        self.assertEqual(code, 1)
        self.assertIn("dirty", err)
        self.assertFalse(dest.exists())
        self.assertFalse(fx.ledger_path.exists())
        branch = run_git(
            fx.repo, "show-ref", "--verify", "--quiet", "refs/heads/wt/worker-one/task-1", check=False
        )
        self.assertNotEqual(branch.returncode, 0)

        readme.write_text(original, encoding="utf-8")
        run_git(fx.repo, "checkout", "-b", "other-branch")
        code2, out2, err2 = run_wt(fx.open_args(task="task-1"))
        self.assertEqual(code2, 1)
        self.assertIn("expected 'main'", err2)
        self.assertFalse(dest.exists())
        self.assertFalse(fx.ledger_path.exists())
        run_git(fx.repo, "checkout", "main")

    def test_bootstrap_links_reject_unignored_and_cleanup(self):
        fx = Fixture(
            self,
            project_overrides={
                "bootstrap_links": [
                    {"source": "README.md", "target": "link.txt", "mode": "symlink"}
                ]
            },
        )
        dest = fx.worktrees / "demo" / "worker-one" / "task-1"
        code, out, err = run_wt(fx.open_args(task="task-1"))
        self.assertEqual(code, 1)
        self.assertIn("not ignored", err)
        self.assertFalse(dest.exists())
        self.assertFalse(fx.ledger_path.exists())
        branch = run_git(
            fx.repo, "show-ref", "--verify", "--quiet", "refs/heads/wt/worker-one/task-1", check=False
        )
        self.assertNotEqual(branch.returncode, 0)
        worktrees = run_git(fx.repo, "worktree", "list", "--porcelain").stdout
        self.assertEqual(worktrees.count("worktree "), 1)

    def test_bootstrap_links_optional_required_and_modes(self):
        fx = Fixture(
            self,
            project_overrides={
                "bootstrap_links": [
                    {
                        "source": "missing.txt",
                        "target": "ignored/opt.txt",
                        "optional": True,
                    },
                    {
                        "source": "README.md",
                        "target": "ignored/readme-link.txt",
                        "mode": "symlink",
                    },
                    {
                        "source": "README.md",
                        "target": "ignored/readme-copy.txt",
                        "mode": "copy",
                    },
                ]
            },
        )
        payload, _, _ = fx.open_dev(task="task-links")
        dest = Path(payload["path"])
        statuses = {item["target"]: item["status"] for item in payload["links"]}
        self.assertEqual(statuses["ignored/opt.txt"], "skipped_optional")
        self.assertEqual(statuses["ignored/readme-link.txt"], "created")
        self.assertEqual(statuses["ignored/readme-copy.txt"], "created")
        self.assertFalse((dest / "ignored" / "opt.txt").exists())
        link_path = dest / "ignored" / "readme-link.txt"
        self.assertTrue(link_path.is_symlink())
        self.assertEqual(
            os.path.realpath(str(link_path)),
            os.path.realpath(str(fx.repo / "README.md")),
        )
        copy_path = dest / "ignored" / "readme-copy.txt"
        self.assertFalse(copy_path.is_symlink())
        self.assertEqual(copy_path.read_text(encoding="utf-8"), "hello\n")
        lease = fx.read_ledger()["leases"][0]
        self.assertEqual(len(lease["bootstrap_links"]), 3)

        # A required missing source fails and cleans up this invocation only.
        fx2 = Fixture(
            self,
            project_overrides={
                "bootstrap_links": [
                    {"source": "missing.txt", "target": "ignored/required.txt"}
                ]
            },
        )
        dest2 = fx2.worktrees / "demo" / "worker-one" / "task-1"
        code, out, err = run_wt(fx2.open_args(task="task-1"))
        self.assertEqual(code, 1)
        self.assertIn("missing", err)
        self.assertFalse(dest2.exists())
        self.assertFalse(fx2.ledger_path.exists())

        # Symlink sources are rejected.
        fx3 = Fixture(self)
        outside = fx3.base / "outside.txt"
        outside.write_text("outside\n", encoding="utf-8")
        os.symlink(str(outside), str(fx3.repo / "linked-source"))
        run_git(fx3.repo, "add", "linked-source")
        run_git(fx3.repo, "commit", "-m", "add symlink source")
        fx3.overrides = {
            "bootstrap_links": [
                {"source": "linked-source", "target": "ignored/linked.txt"}
            ]
        }
        fx3.write_profile()
        code3, out3, err3 = run_wt(fx3.open_args(task="task-1"))
        self.assertEqual(code3, 1)
        self.assertIn("symlink", err3)
        self.assertFalse((fx3.worktrees / "demo" / "worker-one" / "task-1").exists())

    def test_bootstrap_copy_rejects_nested_symlink(self):
        fx = Fixture(
            self,
            project_overrides={
                "bootstrap_links": [
                    {"source": "conf", "target": "ignored/conf", "mode": "copy"}
                ]
            },
        )
        outside = fx.base / "secret.txt"
        outside.write_text("secret\n", encoding="utf-8")
        conf = fx.repo / "conf"
        conf.mkdir()
        (conf / "ok.txt").write_text("ok\n", encoding="utf-8")
        os.symlink(str(outside), str(conf / "leak.txt"))
        run_git(fx.repo, "add", "conf")
        run_git(fx.repo, "commit", "-m", "add conf directory with symlink")
        dest = fx.worktrees / "demo" / "worker-one" / "task-copy"
        code, out, err = run_wt(fx.open_args(task="task-copy"))
        self.assertEqual(code, 1)
        self.assertIn("contains a symlink", err)
        self.assertFalse(dest.exists())
        self.assertFalse(fx.ledger_path.exists())

    def test_am_hook_ok_missing_nonzero_malformed(self):
        fx = Fixture(
            self,
            with_am=True,
            project_overrides={"am": "auto"},
        )
        log_path = fx.base / "am-calls.log"
        code, out, err = run_wt(
            fx.open_args(task="am-ok"),
            extra_env={
                "FAKE_AM_LOG": str(log_path),
                "FAKE_AM_VARIANT": "062",
            },
        )
        self.assertEqual(code, 0, err)
        payload = json.loads(out)
        self.assertEqual(payload["am_status"], "ok")
        self.assertEqual(payload["warnings"], [])
        calls = am_commands(log_path)
        self.assertEqual([c["argv"][0] for c in calls], ["attach"])
        self.assertEqual(
            calls[0]["argv"],
            ["attach", "--repo", payload["path"], "--local", "--json"],
        )
        self.assertTrue(calls[0]["path"].startswith(str(fx.bin_dir)))

        # Missing AM binary: fail before create, exit 2.
        fx.overrides["am_bin"] = str(fx.bin_dir / "missing-am")
        fx.write_profile()
        dest_missing = fx.worktrees / "demo" / "worker-one" / "am-missing"
        code, out, err = run_wt(fx.open_args(task="am-missing"))
        self.assertEqual(code, 2)
        self.assertFalse(dest_missing.exists())
        self.assertNotIn(
            "am-missing", [l["task"] for l in fx.read_ledger()["leases"]]
        )

        # Nonzero AM process exit: exit 1 and cleanup worktree and branch.
        fx.overrides["am_bin"] = str(fx.am_bin)
        fx.write_profile()
        dest_nonzero = fx.worktrees / "demo" / "worker-one" / "am-nonzero"
        code, out, err = run_wt(
            fx.open_args(task="am-nonzero"),
            extra_env={"FAKE_AM_MODE": "nonzero"},
        )
        self.assertEqual(code, 1)
        self.assertFalse(dest_nonzero.exists())
        branch = run_git(
            fx.repo,
            "show-ref",
            "--verify",
            "--quiet",
            "refs/heads/wt/worker-one/am-nonzero",
            check=False,
        )
        self.assertNotEqual(branch.returncode, 0)
        self.assertNotIn(
            "am-nonzero", [l["task"] for l in fx.read_ledger()["leases"]]
        )

        # Malformed AM JSON: exit 2 and cleanup.
        dest_malformed = fx.worktrees / "demo" / "worker-one" / "am-malformed"
        code, out, err = run_wt(
            fx.open_args(task="am-malformed"),
            extra_env={"FAKE_AM_MODE": "malformed"},
        )
        self.assertEqual(code, 2)
        self.assertFalse(dest_malformed.exists())
        self.assertNotIn(
            "am-malformed", [l["task"] for l in fx.read_ledger()["leases"]]
        )

        # Process rc=0 JSON exit_code mapping: 2 -> 2, bool -> 2;
        # structured exit_code 1 is accepted as a non-mount warning.
        for task, mode_name, expected in (
            ("am-exit-code", "exit-code", 2),
            ("am-exit-code-bool", "exit-code-bool", 2),
        ):
            dest_exit_code = fx.worktrees / "demo" / "worker-one" / task
            code, out, err = run_wt(
                fx.open_args(task=task),
                extra_env={"FAKE_AM_MODE": mode_name},
            )
            self.assertEqual(code, expected, err)
            self.assertFalse(dest_exit_code.exists())
            self.assertNotIn(
                task, [l["task"] for l in fx.read_ledger()["leases"]]
            )
        code, out, err = run_wt(
            fx.open_args(task="am-exit-code-1"),
            extra_env={"FAKE_AM_MODE": "exit-code-1"},
        )
        self.assertEqual(code, 0, err)
        flagged = json.loads(out)
        self.assertIn(
            "am attach reported non-mount warnings (exit 1)",
            flagged["warnings"],
        )

        # Unexpected help probe failure: exit 2, no silent downgrade, cleanup.
        dest_help_fail = fx.worktrees / "demo" / "worker-one" / "am-help-fail"
        code, out, err = run_wt(
            fx.open_args(task="am-help-fail"),
            extra_env={"FAKE_AM_HELP_FAIL": "1"},
        )
        self.assertEqual(code, 2, err)
        self.assertIn("help failed unexpectedly", err)
        self.assertFalse(dest_help_fail.exists())
        self.assertNotIn(
            "am-help-fail", [l["task"] for l in fx.read_ledger()["leases"]]
        )

    def test_am_required_base_missing_and_off(self):
        fx = Fixture(self)
        # Create a base commit before .am/project.json exists on main.
        pre_am_sha = run_git(fx.repo, "rev-parse", "HEAD").stdout.strip()
        run_git(fx.repo, "branch", "pre-am", pre_am_sha)
        (fx.repo / ".am").mkdir()
        (fx.repo / ".am" / "project.json").write_text(
            '{"name":"example"}\n', encoding="utf-8"
        )
        run_git(fx.repo, "add", ".am/project.json")
        run_git(fx.repo, "commit", "-m", "add am project")
        fx.overrides["am"] = "auto"
        fx.write_profile()
        dest = fx.worktrees / "demo" / "worker-one" / "task-pre-am"
        code, out, err = run_wt(
            fx.open_args(task="task-pre-am", extra=["--base", "pre-am"])
        )
        self.assertEqual(code, 1)
        self.assertIn(".am/project.json", err)
        self.assertFalse(dest.exists())

        fx.overrides["am"] = "required"
        fx.write_profile()
        dest_req = fx.worktrees / "demo" / "worker-one" / "task-required-pre-am"
        code, out, err = run_wt(
            fx.open_args(task="task-required-pre-am", extra=["--base", "pre-am"])
        )
        self.assertEqual(code, 2)
        self.assertIn(".am/project.json", err)
        self.assertFalse(dest_req.exists())

        fx.overrides["am"] = "off"
        fx.overrides["am_bin"] = str(fx.bin_dir / "missing-am")
        fx.write_profile()
        payload, code, err = fx.open_dev(task="task-am-off")
        self.assertEqual(payload["am_status"], "disabled")
        self.assertEqual(payload["base_ref"], "refs/remotes/origin/main")

    def test_am_062_open_attach_only_and_rollback_on_failure(self):
        fx = Fixture(self, with_am=True, project_overrides={"am": "auto"})
        log_path = fx.base / "am-062.log"
        code, out, err = run_wt(
            fx.open_args(task="am-062-ok"),
            extra_env={"FAKE_AM_VARIANT": "062", "FAKE_AM_LOG": str(log_path)},
        )
        self.assertEqual(code, 0, err)
        payload = json.loads(out)
        self.assertEqual(payload["am_status"], "ok")
        self.assertEqual(payload["warnings"], [])
        calls = am_commands(log_path)
        self.assertEqual([c["argv"][0] for c in calls], ["attach"])
        self.assertEqual(
            calls[0]["argv"],
            ["attach", "--repo", payload["path"], "--local", "--json"],
        )

        for fail_rc in ("1", "2"):
            task = f"am-fail-attach-{fail_rc}"
            fail_log = fx.base / f"{task}.log"
            code, out, err = run_wt(
                fx.open_args(task=task),
                extra_env={
                    "FAKE_AM_VARIANT": "062",
                    "FAKE_AM_LOG": str(fail_log),
                    "FAKE_AM_FAIL_CMD": "attach",
                    "FAKE_AM_FAIL_RC": fail_rc,
                },
            )
            self.assertEqual(code, int(fail_rc), err)
            dest = fx.worktrees / "demo" / "worker-one" / task
            self.assertFalse(dest.exists())
            branch = run_git(
                fx.repo,
                "show-ref",
                "--verify",
                "--quiet",
                f"refs/heads/wt/worker-one/{task}",
                check=False,
            )
            self.assertNotEqual(branch.returncode, 0)
            self.assertNotIn(
                task, [lease["task"] for lease in fx.read_ledger()["leases"]]
            )
            self.assertEqual(
                [c["argv"][0] for c in am_commands(fail_log)], ["attach"]
            )

    def test_am_062_attach_warnings_dedup_and_unsupported_local(self):
        fx = Fixture(self, with_am=True, project_overrides={"am": "auto"})
        log_path = fx.base / "am-warn.log"
        payload = am_attach_payload(
            warnings=["non-mount warning", "shared"],
            doctor={
                "exit_code": 1,
                "notes": ["REMINDER_DRIFT: reminder drift detected", "shared"],
            },
        )
        code, out, err = run_wt(
            fx.open_args(task="am-warn"),
            extra_env={
                "FAKE_AM_VARIANT": "062",
                "FAKE_AM_LOG": str(log_path),
                "FAKE_AM_ATTACH_RC": "1",
                "FAKE_AM_ATTACH_PAYLOAD": json_env(payload),
            },
        )
        self.assertEqual(code, 0, err)
        result = json.loads(out)
        self.assertEqual(
            result["warnings"],
            [
                "non-mount warning",
                "shared",
                "REMINDER_DRIFT: reminder drift detected",
            ],
        )
        self.assertEqual(
            [c["argv"][0] for c in am_commands(log_path)], ["attach"]
        )

        payload2 = am_attach_payload(
            hosts={
                "claude": {"status": "unsupported_local", "exit_code": 0},
                "codex": {"status": "ok", "exit_code": 0},
            },
            git_hook={"status": "skipped", "exit_code": 0},
            warnings=["claude unsupported_local; skipped"],
        )
        code, out, err = run_wt(
            fx.open_args(task="am-unsupported"),
            extra_env={
                "FAKE_AM_VARIANT": "062",
                "FAKE_AM_ATTACH_PAYLOAD": json_env(payload2),
            },
        )
        self.assertEqual(code, 0, err)
        result2 = json.loads(out)
        self.assertEqual(result2["warnings"], ["claude unsupported_local; skipped"])

    def test_am_attach_doctor_warning_and_failures(self):
        fx = Fixture(self, with_am=True, project_overrides={"am": "auto"})
        payload = am_attach_payload(
            doctor={"exit_code": 1, "notes": ["doctor warning note"]}
        )
        code, out, err = run_wt(
            fx.open_args(task="am-doctor-warn"),
            extra_env={
                "FAKE_AM_VARIANT": "062",
                "FAKE_AM_ATTACH_PAYLOAD": json_env(payload),
            },
        )
        self.assertEqual(code, 0, err)
        self.assertEqual(json.loads(out)["warnings"], ["doctor warning note"])

        bad_payloads = (
            ("am-doctor-exit2", am_attach_payload(doctor={"exit_code": 2, "notes": []})),
            ("am-doctor-bool", am_attach_payload(doctor={"exit_code": True, "notes": []})),
            ("am-doctor-str", am_attach_payload(doctor={"exit_code": "1", "notes": []})),
            ("am-doctor-null", am_attach_payload(doctor={"exit_code": None, "notes": []})),
            ("am-doctor-notes", am_attach_payload(doctor={"exit_code": 0, "notes": "bad"})),
        )
        for task, bad in bad_payloads:
            code, out, err = run_wt(
                fx.open_args(task=task),
                extra_env={
                    "FAKE_AM_VARIANT": "062",
                    "FAKE_AM_ATTACH_PAYLOAD": json_env(bad),
                },
            )
            self.assertEqual(code, 2, err)
            dest = fx.worktrees / "demo" / "worker-one" / task
            self.assertFalse(dest.exists())
            branch = run_git(
                fx.repo,
                "show-ref",
                "--verify",
                "--quiet",
                f"refs/heads/wt/worker-one/{task}",
                check=False,
            )
            self.assertNotEqual(branch.returncode, 0)
            self.assertNotIn(
                task, [lease["task"] for lease in fx.read_ledger()["leases"]]
            )

    def test_am_attach_process_json_mismatch_and_mount_failures(self):
        fx = Fixture(self, with_am=True, project_overrides={"am": "auto"})

        def launch(task, env):
            base_env = {"FAKE_AM_VARIANT": "062"}
            base_env.update(env)
            return run_wt(fx.open_args(task=task), extra_env=base_env)

        def assert_cleanup(task):
            dest = fx.worktrees / "demo" / "worker-one" / task
            self.assertFalse(dest.exists())
            branch = run_git(
                fx.repo,
                "show-ref",
                "--verify",
                "--quiet",
                f"refs/heads/wt/worker-one/{task}",
                check=False,
            )
            self.assertNotEqual(branch.returncode, 0)
            if fx.ledger_path.exists():
                self.assertNotIn(
                    task,
                    [lease["task"] for lease in fx.read_ledger()["leases"]],
                )

        # Process/JSON mismatches: non-weakening warning acceptance.
        code, out, err = launch(
            "am-rc1-json0",
            {"FAKE_AM_ATTACH_RC": "1", "FAKE_AM_ATTACH_EXIT_CODE": "0"},
        )
        self.assertEqual(code, 0, err)
        self.assertIn(
            "am attach reported non-mount warnings (exit 1)",
            json.loads(out)["warnings"],
        )
        code, out, err = launch(
            "am-rc0-json1", {"FAKE_AM_ATTACH_EXIT_CODE": "1"}
        )
        self.assertEqual(code, 0, err)
        self.assertIn(
            "am attach reported non-mount warnings (exit 1)",
            json.loads(out)["warnings"],
        )
        code, out, err = launch(
            "am-rc2-json0",
            {"FAKE_AM_ATTACH_RC": "2", "FAKE_AM_ATTACH_EXIT_CODE": "0"},
        )
        self.assertEqual(code, 2, err)
        assert_cleanup("am-rc2-json0")
        code, out, err = launch(
            "am-rc1-bare",
            {
                "FAKE_AM_ATTACH_RC": "1",
                "FAKE_AM_ATTACH_PAYLOAD": json.dumps({"status": "failed"}),
            },
        )
        self.assertEqual(code, 1, err)
        assert_cleanup("am-rc1-bare")

        # Mount failures and malformed top-level reports roll back.
        failure_cases = (
            (
                "am-host-error-2",
                {
                    "FAKE_AM_ATTACH_PAYLOAD": json_env(
                        am_attach_payload(
                            hosts={"claude": {"status": "error", "exit_code": 2}}
                        )
                    )
                },
                2,
            ),
            (
                "am-host-error-1",
                {
                    "FAKE_AM_ATTACH_PAYLOAD": json_env(
                        am_attach_payload(
                            hosts={"claude": {"status": "error", "exit_code": 1}}
                        )
                    )
                },
                2,
            ),
            (
                "am-host-ok-1",
                {
                    "FAKE_AM_ATTACH_PAYLOAD": json_env(
                        am_attach_payload(
                            hosts={"claude": {"status": "ok", "exit_code": 1}}
                        )
                    )
                },
                1,
            ),
            (
                "am-host-nondict",
                {
                    "FAKE_AM_ATTACH_PAYLOAD": json_env(
                        am_attach_payload(hosts={"claude": "bad"})
                    )
                },
                2,
            ),
            (
                "am-hook-error-2",
                {
                    "FAKE_AM_ATTACH_PAYLOAD": json_env(
                        am_attach_payload(
                            git_hook={"status": "error", "exit_code": 2}
                        )
                    )
                },
                2,
            ),
            (
                "am-hook-error-1",
                {
                    "FAKE_AM_ATTACH_PAYLOAD": json_env(
                        am_attach_payload(
                            git_hook={"status": "error", "exit_code": 1}
                        )
                    )
                },
                2,
            ),
            (
                "am-hook-error-missing",
                {
                    "FAKE_AM_ATTACH_PAYLOAD": json_env(
                        am_attach_payload(git_hook={"status": "error"})
                    )
                },
                2,
            ),
            (
                "am-hook-error-zero",
                {
                    "FAKE_AM_ATTACH_PAYLOAD": json_env(
                        am_attach_payload(
                            git_hook={"status": "error", "exit_code": 0}
                        )
                    )
                },
                2,
            ),
            (
                "am-malformed",
                {"FAKE_AM_MODE": "malformed"},
                2,
            ),
            (
                "am-non-object",
                {"FAKE_AM_ATTACH_STDOUT": "[1, 2]"},
                2,
            ),
            (
                "am-exit-bool",
                {"FAKE_AM_MODE": "exit-code-bool"},
                2,
            ),
            (
                "am-exit-two",
                {"FAKE_AM_ATTACH_PAYLOAD": json_env(am_attach_payload(exit_code=2))},
                2,
            ),
            (
                "am-warnings-bad",
                {"FAKE_AM_ATTACH_PAYLOAD": json_env(am_attach_payload(warnings="bad"))},
                2,
            ),
        )
        for task, env, expected in failure_cases:
            code, out, err = launch(task, env)
            self.assertEqual(code, expected, f"{task}: {err}")
            assert_cleanup(task)

        for task, hook in (
            ("am-hook-skipped", {"status": "skipped", "exit_code": 0}),
            ("am-hook-ok", {"status": "ok", "exit_code": 0}),
        ):
            code, out, err = launch(
                task,
                {
                    "FAKE_AM_ATTACH_PAYLOAD": json_env(
                        am_attach_payload(git_hook=hook)
                    )
                },
            )
            self.assertEqual(code, 0, err)
            self.assertEqual(json.loads(out)["warnings"], [])

    def test_am_no_attach_fallback_calls_doctor(self):
        fx = Fixture(self, with_am=True, project_overrides={"am": "auto"})
        log_path = fx.base / "am-noattach.log"
        code, out, err = run_wt(
            fx.open_args(task="am-noattach"),
            extra_env={
                "FAKE_AM_VARIANT": "noattach",
                "FAKE_AM_LOG": str(log_path),
            },
        )
        self.assertEqual(code, 0, err)
        payload = json.loads(out)
        self.assertEqual(payload["am_status"], "ok")
        self.assertEqual(payload["warnings"], [])
        calls = am_commands(log_path)
        self.assertEqual([c["argv"][0] for c in calls], ["doctor"])
        self.assertEqual(
            calls[0]["argv"], ["doctor", "--repo", payload["path"], "--json"]
        )
        for fail_rc in ("1", "2"):
            task = f"am-noattach-fail-{fail_rc}"
            code, out, err = run_wt(
                fx.open_args(task=task),
                extra_env={
                    "FAKE_AM_VARIANT": "noattach",
                    "FAKE_AM_FAIL_CMD": "doctor",
                    "FAKE_AM_FAIL_RC": fail_rc,
                },
            )
            self.assertEqual(code, int(fail_rc), err)
            dest = fx.worktrees / "demo" / "worker-one" / task
            self.assertFalse(dest.exists())
            branch = run_git(
                fx.repo,
                "show-ref",
                "--verify",
                "--quiet",
                f"refs/heads/wt/worker-one/{task}",
                check=False,
            )
            self.assertNotEqual(branch.returncode, 0)
            self.assertNotIn(
                task, [lease["task"] for lease in fx.read_ledger()["leases"]]
            )
        code, out, err = run_wt(
            fx.open_args(task="am-noattach-malformed"),
            extra_env={
                "FAKE_AM_VARIANT": "noattach",
                "FAKE_AM_MODE": "malformed",
            },
        )
        self.assertEqual(code, 2, err)
        self.assertFalse(
            (fx.worktrees / "demo" / "worker-one" / "am-noattach-malformed").exists()
        )

    def test_no_am_auto_full_lifecycle_and_required_fail_closed(self):
        fx = Fixture(self, with_am=False, project_overrides={"am": "auto"})
        fx.overrides["am_bin"] = str(fx.bin_dir / "missing-am")
        fx.write_profile()
        payload, _, _ = fx.open_dev(task="no-am")
        self.assertEqual(payload["am_status"], "not_configured")
        run_git(fx.repo, "merge", "--ff-only", "wt/worker-one/no-am")
        code, out, err = run_wt(
            fx.base_args("close") + ["--task", "no-am", "--json"]
        )
        self.assertEqual(code, 0, err)
        result = json.loads(out)
        self.assertTrue(result["removed"])
        lease = fx.read_ledger()["leases"][0]
        self.assertEqual(lease["status"], "closed")

        fx2 = Fixture(self, with_am=False, project_overrides={"am": "required"})
        dest = fx2.worktrees / "demo" / "worker-one" / "req-none"
        code, out, err = run_wt(fx2.open_args(task="req-none"))
        self.assertEqual(code, 2)
        self.assertIn(".am/project.json", err)
        self.assertFalse(dest.exists())
        self.assertFalse(fx2.ledger_path.exists())

        # Close fails closed with am=required when neither path has .am.
        fx3 = Fixture(self, with_am=False, project_overrides={"am": "off"})
        payload3, _, _ = fx3.open_dev(task="req-close")
        run_git(fx3.repo, "merge", "--ff-only", "wt/worker-one/req-close")
        fx3.overrides["am"] = "required"
        fx3.write_profile()
        path3 = Path(payload3["path"])
        code, out, err = run_wt(
            fx3.base_args("close") + ["--task", "req-close"]
        )
        self.assertEqual(code, 2)
        self.assertIn(".am/project.json", err)
        self.assertTrue(path3.is_dir())
        lease3 = fx3.read_ledger()["leases"][0]
        self.assertEqual(lease3["status"], "open")
        self.assertIsNone(lease3["closing_at"])

    def test_verify_ref_detaches_exact_sha_without_fetch(self):
        fx = Fixture(self)
        old_sha = run_git(fx.repo, "rev-parse", "HEAD").stdout.strip()
        tracking_before = run_git(
            fx.repo, "rev-parse", "refs/remotes/origin/main"
        ).stdout.strip()
        new_remote_sha = advance_remote(fx)
        self.assertNotEqual(new_remote_sha, old_sha)
        code, out, err = run_wt(
            fx.open_args(
                task="task-ref", mode="verify", extra=["--ref", old_sha]
            )
        )
        self.assertEqual(code, 0, err)
        payload = json.loads(out)
        self.assertEqual(payload["fetch"], "skipped_ref")
        self.assertEqual(payload["base_ref"], old_sha)
        self.assertEqual(payload["base_sha"], old_sha)
        path = Path(payload["path"])
        self.assertEqual(
            run_git(path, "rev-parse", "HEAD").stdout.strip(), old_sha
        )
        sym = run_git(path, "symbolic-ref", "-q", "HEAD", check=False)
        self.assertNotEqual(sym.returncode, 0)
        self.assertEqual(
            run_git(
                fx.repo, "rev-parse", "refs/remotes/origin/main"
            ).stdout.strip(),
            tracking_before,
        )
        lease = fx.read_ledger()["leases"][0]
        self.assertEqual(lease["base_ref"], old_sha)
        self.assertEqual(lease["base_sha"], old_sha)

        entries_before = len(
            run_git(
                fx.repo, "worktree", "list", "--porcelain"
            ).stdout.split("worktree ")
        )
        bad_dest = fx.worktrees / "demo" / "worker-one" / "bad-ref"
        code, out, err = run_wt(
            fx.open_args(
                task="bad-ref",
                mode="verify",
                extra=["--ref", "does-not-exist"],
            )
        )
        self.assertEqual(code, 1)
        self.assertIn("--ref", err)
        self.assertFalse(bad_dest.exists())
        self.assertEqual(len(fx.read_ledger()["leases"]), 1)
        self.assertEqual(
            len(
                run_git(
                    fx.repo, "worktree", "list", "--porcelain"
                ).stdout.split("worktree ")
            ),
            entries_before,
        )

        code, out, err = run_wt(
            fx.open_args(task="ref-dev", mode="dev", extra=["--ref", old_sha])
        )
        self.assertEqual(code, 1)
        self.assertIn("--mode verify", err)
        self.assertFalse(
            (fx.worktrees / "demo" / "worker-one" / "ref-dev").exists()
        )

        code, out, err = run_wt(
            fx.open_args(
                task="ref-base",
                mode="verify",
                extra=["--ref", old_sha, "--base", old_sha],
            )
        )
        self.assertEqual(code, 1)
        self.assertIn("mutually exclusive", err)
        self.assertFalse(
            (fx.worktrees / "demo" / "worker-one" / "ref-base").exists()
        )

        for bad in ("", "-foo", "a..b", "a b", "bad\x01ref", "x" * 251):
            code, out, err = run_wt(
                fx.open_args(
                    task="bad-syntax", mode="verify", extra=[f"--ref={bad}"]
                )
            )
            self.assertEqual(code, 1, msg=repr(bad))
            self.assertIn("--ref", err)


@POSIX_ONLY
class WorktreeCloseTests(unittest.TestCase):
    def test_close_rejects_dirty_and_unmerged(self):
        fx = Fixture(self)
        payload, _, _ = fx.open_dev(task="task-1")
        path = Path(payload["path"])
        (path / "dirty.txt").write_text("dirty\n", encoding="utf-8")
        code, out, err = run_wt(fx.base_args("close") + ["--task", "task-1"])
        self.assertEqual(code, 1)
        self.assertIn("not clean", err)
        self.assertTrue(path.is_dir())
        self.assertEqual(fx.read_ledger()["leases"][0]["status"], "open")

        (path / "dirty.txt").unlink()
        run_git(path, "config", "user.email", "test@example.invalid")
        run_git(path, "config", "user.name", "Test User")
        (path / "feature.txt").write_text("feature\n", encoding="utf-8")
        run_git(path, "add", "feature.txt")
        run_git(path, "commit", "-m", "feature commit")
        feature_sha = run_git(path, "rev-parse", "HEAD").stdout.strip()
        main_before = run_git(
            fx.repo, "rev-parse", "refs/heads/main"
        ).stdout.strip()
        code, out, err = run_wt(fx.base_args("close") + ["--task", "task-1"])
        self.assertEqual(code, 1)
        self.assertIn("not merged", err)
        self.assertTrue(path.is_dir())
        self.assertEqual(fx.read_ledger()["leases"][0]["status"], "open")
        self.assertEqual(
            run_git(fx.repo, "rev-parse", "refs/heads/main").stdout.strip(),
            main_before,
        )
        self.assertNotEqual(
            run_git(
                fx.repo,
                "merge-base",
                "--is-ancestor",
                feature_sha,
                "main",
                check=False,
            ).returncode,
            0,
        )

        run_git(fx.repo, "merge", "--ff-only", "wt/worker-one/task-1")
        code, out, err = run_wt(
            fx.base_args("close") + ["--task", "task-1", "--json"]
        )
        self.assertEqual(code, 0, err)
        result = json.loads(out)
        self.assertTrue(result["removed"])
        self.assertFalse(result["branch_deleted"])
        self.assertIn("main_refresh", result)
        self.assertIsInstance(result["warnings"], list)
        self.assertFalse(path.exists())
        lease = fx.read_ledger()["leases"][0]
        self.assertEqual(lease["status"], "closed")
        self.assertEqual(lease["close_reason"], "closed")
        self.assertIsNotNone(lease["closed_at"])
        self.assertFalse(lease["branch_deleted"])
        branch = run_git(
            fx.repo,
            "show-ref",
            "--verify",
            "--quiet",
            "refs/heads/wt/worker-one/task-1",
            check=False,
        )
        self.assertEqual(branch.returncode, 0)

    def test_close_abort_and_delete_branch(self):
        fx = Fixture(self)
        payload, _, _ = fx.open_dev(task="task-abort")
        path = Path(payload["path"])
        (path / "dirty.txt").write_text("dirty\n", encoding="utf-8")
        run_git(path, "config", "user.email", "test@example.invalid")
        run_git(path, "config", "user.name", "Test User")
        run_git(path, "add", "dirty.txt")
        run_git(path, "commit", "-m", "unmerged work")
        code, out, err = run_wt(
            fx.base_args("close")
            + ["--task", "task-abort", "--abort", "--delete-branch", "--json"]
        )
        self.assertEqual(code, 0, err)
        result = json.loads(out)
        self.assertTrue(result["removed"])
        self.assertTrue(result["branch_deleted"])
        self.assertEqual(result["close_reason"], "aborted")
        self.assertEqual(result["main_refresh"], "skipped")
        self.assertTrue(
            any("skipped main refresh" in warning for warning in result["warnings"])
        )
        self.assertFalse(path.exists())
        lease = fx.read_ledger()["leases"][0]
        self.assertEqual(lease["status"], "closed")
        self.assertEqual(lease["close_reason"], "aborted")
        self.assertTrue(lease["branch_deleted"])
        branch = run_git(
            fx.repo,
            "show-ref",
            "--verify",
            "--quiet",
            "refs/heads/wt/worker-one/task-abort",
            check=False,
        )
        self.assertNotEqual(branch.returncode, 0)

        # Normal merged close with --delete-branch uses -d.
        payload2, _, _ = fx.open_dev(task="task-delete")
        run_git(fx.repo, "merge", "--ff-only", "wt/worker-one/task-delete")
        code2, out2, err2 = run_wt(
            fx.base_args("close")
            + ["--task", "task-delete", "--delete-branch", "--json"]
        )
        self.assertEqual(code2, 0, err2)
        result2 = json.loads(out2)
        self.assertTrue(result2["branch_deleted"])
        branch2 = run_git(
            fx.repo,
            "show-ref",
            "--verify",
            "--quiet",
            "refs/heads/wt/worker-one/task-delete",
            check=False,
        )
        self.assertNotEqual(branch2.returncode, 0)

    def test_close_survives_main_refresh_exception(self):
        fx = Fixture(self)
        fx.open_dev(task="task-refresh")
        run_git(fx.repo, "merge", "--ff-only", "wt/worker-one/task-refresh")
        with mock.patch.object(
            wt_manage,
            "_refresh_main_safe",
            side_effect=wt_manage.WtError(2, "simulated refresh timeout"),
        ):
            code, out, err = run_wt(
                fx.base_args("close") + ["--task", "task-refresh", "--json"]
            )
        self.assertEqual(code, 0, err)
        result = json.loads(out)
        self.assertEqual(result["main_refresh"], "failed")
        self.assertTrue(
            any("main refresh failed" in warning for warning in result["warnings"])
        )
        lease = fx.read_ledger()["leases"][0]
        self.assertEqual(lease["status"], "closed")
        self.assertEqual(lease["close_reason"], "closed")

    def test_close_verify_fast_forwards_main_to_origin_default(self):
        fx = Fixture(self)
        code, out, err = run_wt(
            fx.open_args(task="task-verify-refresh", mode="verify")
        )
        self.assertEqual(code, 0, err)
        payload = json.loads(out)
        path = Path(payload["path"])
        new_sha = advance_remote(fx)
        before_main = run_git(
            fx.repo, "rev-parse", "refs/heads/main"
        ).stdout.strip()
        self.assertNotEqual(before_main, new_sha)
        code2, out2, err2 = run_wt(
            fx.base_args("close") + ["--task", "task-verify-refresh", "--json"]
        )
        self.assertEqual(code2, 0, err2)
        result = json.loads(out2)
        self.assertEqual(result["main_refresh"], "fast_forwarded")
        self.assertEqual(
            run_git(fx.repo, "rev-parse", "refs/heads/main").stdout.strip(),
            new_sha,
        )
        self.assertFalse(path.exists())

    def test_refresh_main_never_merges_feature_branch(self):
        fx = Fixture(self)
        payload, _, _ = fx.open_dev(task="task-no-merge")
        path = Path(payload["path"])
        run_git(path, "config", "user.email", "test@example.invalid")
        run_git(path, "config", "user.name", "Test User")
        (path / "feature.txt").write_text("feature\n", encoding="utf-8")
        run_git(path, "add", "feature.txt")
        run_git(path, "commit", "-m", "feature commit")
        feature_sha = run_git(path, "rev-parse", "HEAD").stdout.strip()
        main_before = run_git(
            fx.repo, "rev-parse", "refs/heads/main"
        ).stdout.strip()
        status, warnings = wt_manage._refresh_main_safe(fx.repo, fx.project_config())
        self.assertEqual(status, "up_to_date")
        self.assertEqual(warnings, [])
        self.assertEqual(
            run_git(fx.repo, "rev-parse", "refs/heads/main").stdout.strip(),
            main_before,
        )
        self.assertNotEqual(
            run_git(
                fx.repo,
                "merge-base",
                "--is-ancestor",
                feature_sha,
                "main",
                check=False,
            ).returncode,
            0,
        )

    def test_refresh_main_diverged_and_dirty_skips(self):
        fx_no_remote = Fixture(self, with_remote=False)
        main_before = run_git(
            fx_no_remote.repo, "rev-parse", "refs/heads/main"
        ).stdout.strip()
        status, warnings = wt_manage._refresh_main_safe(
            fx_no_remote.repo, fx_no_remote.project_config()
        )
        self.assertEqual(status, "skipped")
        self.assertTrue(any("no remote" in warning for warning in warnings))
        self.assertEqual(
            run_git(
                fx_no_remote.repo, "rev-parse", "refs/heads/main"
            ).stdout.strip(),
            main_before,
        )

        fx = Fixture(self)
        advance_remote(fx)
        run_git(fx.repo, "config", "user.email", "test@example.invalid")
        run_git(fx.repo, "config", "user.name", "Test User")
        (fx.repo / "local.txt").write_text("local\n", encoding="utf-8")
        run_git(fx.repo, "add", "local.txt")
        run_git(fx.repo, "commit", "-m", "local main commit")
        local_sha = run_git(
            fx.repo, "rev-parse", "refs/heads/main"
        ).stdout.strip()
        status2, warnings2 = wt_manage._refresh_main_safe(
            fx.repo, fx.project_config()
        )
        self.assertEqual(status2, "skipped")
        self.assertTrue(any("diverged" in warning for warning in warnings2))
        self.assertEqual(
            run_git(fx.repo, "rev-parse", "refs/heads/main").stdout.strip(),
            local_sha,
        )

        fx_dirty = Fixture(self)
        advance_remote(fx_dirty)
        readme = fx_dirty.repo / "README.md"
        readme.write_text(
            readme.read_text(encoding="utf-8") + "dirty\n", encoding="utf-8"
        )
        dirty_sha = run_git(
            fx_dirty.repo, "rev-parse", "refs/heads/main"
        ).stdout.strip()
        status3, warnings3 = wt_manage._refresh_main_safe(
            fx_dirty.repo, fx_dirty.project_config()
        )
        self.assertEqual(status3, "skipped")
        self.assertTrue(any("dirty" in warning for warning in warnings3))
        self.assertEqual(
            run_git(
                fx_dirty.repo, "rev-parse", "refs/heads/main"
            ).stdout.strip(),
            dirty_sha,
        )

    def test_refresh_main_wrong_branch_missing_ref_and_local_ahead(self):
        fx = Fixture(self)
        run_git(fx.repo, "checkout", "-b", "other-branch")
        status, warnings = wt_manage._refresh_main_safe(fx.repo, fx.project_config())
        self.assertEqual(status, "skipped")
        self.assertTrue(any("not on the default branch" in w for w in warnings))
        run_git(fx.repo, "checkout", "main")

        run_git(fx.repo, "update-ref", "-d", "refs/remotes/origin/main")
        cfg = fx.project_config()
        cfg["fetch"] = False
        status2, warnings2 = wt_manage._refresh_main_safe(fx.repo, cfg)
        self.assertEqual(status2, "skipped")
        self.assertTrue(any("not found" in w for w in warnings2))

        fx_ahead = Fixture(self)
        run_git(fx_ahead.repo, "config", "user.email", "test@example.invalid")
        run_git(fx_ahead.repo, "config", "user.name", "Test User")
        (fx_ahead.repo / "local-ahead.txt").write_text(
            "local\n", encoding="utf-8"
        )
        run_git(fx_ahead.repo, "add", "local-ahead.txt")
        run_git(fx_ahead.repo, "commit", "-m", "local ahead")
        ahead_sha = run_git(
            fx_ahead.repo, "rev-parse", "refs/heads/main"
        ).stdout.strip()
        status3, warnings3 = wt_manage._refresh_main_safe(
            fx_ahead.repo, fx_ahead.project_config()
        )
        self.assertEqual(status3, "skipped_local_ahead")
        self.assertTrue(any("ahead" in w for w in warnings3))
        self.assertEqual(
            run_git(
                fx_ahead.repo, "rev-parse", "refs/heads/main"
            ).stdout.strip(),
            ahead_sha,
        )

    def test_refresh_main_safe_remote_ff_local_ahead_and_diverged(self):
        fx = Fixture(self)
        new_sha = advance_remote(fx)
        before_sha = run_git(
            fx.repo, "rev-parse", "refs/heads/main"
        ).stdout.strip()
        self.assertNotEqual(before_sha, new_sha)
        status, warnings = wt_manage._refresh_main_safe(
            fx.repo, fx.project_config()
        )
        self.assertEqual(status, "fast_forwarded")
        self.assertEqual(warnings, [])
        self.assertEqual(
            run_git(fx.repo, "rev-parse", "refs/heads/main").stdout.strip(),
            new_sha,
        )

        fx_ahead = Fixture(self)
        run_git(fx_ahead.repo, "config", "user.email", "test@example.invalid")
        run_git(fx_ahead.repo, "config", "user.name", "Test User")
        (fx_ahead.repo / "local-ahead.txt").write_text(
            "local\n", encoding="utf-8"
        )
        run_git(fx_ahead.repo, "add", "local-ahead.txt")
        run_git(fx_ahead.repo, "commit", "-m", "local ahead")
        ahead_sha = run_git(
            fx_ahead.repo, "rev-parse", "refs/heads/main"
        ).stdout.strip()
        status2, warnings2 = wt_manage._refresh_main_safe(
            fx_ahead.repo, fx_ahead.project_config()
        )
        self.assertEqual(status2, "skipped_local_ahead")
        self.assertTrue(any("ahead" in w for w in warnings2))
        self.assertEqual(
            run_git(
                fx_ahead.repo, "rev-parse", "refs/heads/main"
            ).stdout.strip(),
            ahead_sha,
        )

        fx_div = Fixture(self)
        advance_remote(fx_div)
        run_git(fx_div.repo, "config", "user.email", "test@example.invalid")
        run_git(fx_div.repo, "config", "user.name", "Test User")
        (fx_div.repo / "local.txt").write_text("local\n", encoding="utf-8")
        run_git(fx_div.repo, "add", "local.txt")
        run_git(fx_div.repo, "commit", "-m", "diverged local")
        div_sha = run_git(
            fx_div.repo, "rev-parse", "refs/heads/main"
        ).stdout.strip()
        status3, warnings3 = wt_manage._refresh_main_safe(
            fx_div.repo, fx_div.project_config()
        )
        self.assertEqual(status3, "skipped")
        self.assertTrue(any("diverged" in w for w in warnings3))
        self.assertEqual(
            run_git(
                fx_div.repo, "rev-parse", "refs/heads/main"
            ).stdout.strip(),
            div_sha,
        )

    def test_am_070_attach_flags_and_close_check_close(self):
        fx = Fixture(self, with_am=True, project_overrides={"am": "auto"})
        log_path = fx.base / "am-070-verify.log"
        code, out, err = run_wt(
            fx.open_args(task="am-070-verify", mode="verify"),
            extra_env={"FAKE_AM_VARIANT": "070", "FAKE_AM_LOG": str(log_path)},
        )
        self.assertEqual(code, 0, err)
        payload = json.loads(out)
        self.assertEqual(payload["am_status"], "ok")
        calls = am_commands(log_path)
        self.assertEqual([c["argv"][0] for c in calls], ["attach"])
        self.assertEqual(
            calls[0]["argv"],
            [
                "attach",
                "--repo",
                payload["path"],
                "--mode",
                "readonly",
                "--actor",
                "worker-one",
                "--task-id",
                "am-070-verify",
                "--local",
                "--json",
            ],
        )
        close_log = fx.base / "am-070-verify-close.log"
        code, out, err = run_wt(
            fx.base_args("close") + ["--task", "am-070-verify", "--json"],
            extra_env={
                "FAKE_AM_VARIANT": "070",
                "FAKE_AM_LOG": str(close_log),
            },
        )
        self.assertEqual(code, 0, err)
        result = json.loads(out)
        self.assertTrue(result["removed"])
        close_calls = am_commands(close_log)
        self.assertEqual(
            [c["argv"][:2] for c in close_calls],
            [["worktree", "check-close"]],
        )
        self.assertEqual(
            close_calls[0]["argv"],
            ["worktree", "check-close", "--repo", payload["path"], "--json"],
        )
        self.assertFalse(Path(payload["path"]).exists())

        dev_log = fx.base / "am-070-dev.log"
        code, out, err = run_wt(
            fx.open_args(task="am-070-dev"),
            extra_env={"FAKE_AM_VARIANT": "070", "FAKE_AM_LOG": str(dev_log)},
        )
        self.assertEqual(code, 0, err)
        dev_payload = json.loads(out)
        dev_calls = am_commands(dev_log)
        self.assertEqual([c["argv"][0] for c in dev_calls], ["attach"])
        self.assertEqual(
            dev_calls[0]["argv"][:5],
            ["attach", "--repo", dev_payload["path"], "--mode", "dev"],
        )
        self.assertIn("--actor", dev_calls[0]["argv"])
        self.assertIn("worker-one", dev_calls[0]["argv"])
        self.assertIn("--task-id", dev_calls[0]["argv"])
        self.assertIn("am-070-dev", dev_calls[0]["argv"])
        self.assertEqual(dev_calls[0]["argv"][-2:], ["--local", "--json"])

        dev_path = Path(dev_payload["path"])
        run_git(dev_path, "config", "user.email", "test@example.invalid")
        run_git(dev_path, "config", "user.name", "Test User")
        (dev_path / "feature.txt").write_text("feature\n", encoding="utf-8")
        run_git(dev_path, "add", "feature.txt")
        run_git(dev_path, "commit", "-m", "unmerged feature")
        for fail_rc, expected in (("1", 1), ("2", 2)):
            fail_log = fx.base / f"am-070-close-{fail_rc}.log"
            code, out, err = run_wt(
                fx.base_args("close") + ["--task", "am-070-dev"],
                extra_env={
                    "FAKE_AM_VARIANT": "070",
                    "FAKE_AM_LOG": str(fail_log),
                    "FAKE_AM_FAIL_CMD": "check-close",
                    "FAKE_AM_FAIL_RC": fail_rc,
                },
            )
            self.assertEqual(code, expected, err)
            self.assertTrue(dev_path.is_dir())
            lease = fx.read_ledger()["leases"][-1]
            self.assertEqual(lease["task"], "am-070-dev")
            self.assertEqual(lease["status"], "open")
            self.assertIsNone(lease["closing_at"])
            self.assertIn(
                ["worktree", "check-close"],
                [c["argv"][:2] for c in am_commands(fail_log)],
            )
        code, out, err = run_wt(
            fx.base_args("close") + ["--task", "am-070-dev", "--json"],
            extra_env={
                "FAKE_AM_VARIANT": "070",
                "FAKE_AM_LOG": str(fx.base / "am-070-close-ok.log"),
            },
        )
        self.assertEqual(code, 0, err)
        self.assertEqual(json.loads(out)["close_reason"], "closed")
        self.assertFalse(dev_path.exists())

    def test_am_062_close_status_fallback(self):
        fx = Fixture(self, with_am=True, project_overrides={"am": "auto"})
        log_path = fx.base / "am-062-dev-open.log"
        code, out, err = run_wt(
            fx.open_args(task="am-062-dev"),
            extra_env={"FAKE_AM_VARIANT": "062", "FAKE_AM_LOG": str(log_path)},
        )
        self.assertEqual(code, 0, err)
        payload = json.loads(out)
        path = Path(payload["path"])
        run_git(path, "config", "user.email", "test@example.invalid")
        run_git(path, "config", "user.name", "Test User")
        (path / "feature.txt").write_text("feature\n", encoding="utf-8")
        run_git(path, "add", "feature.txt")
        run_git(path, "commit", "-m", "unmerged feature")

        def close_with(env, task="am-062-dev"):
            base_env = {"FAKE_AM_VARIANT": "062"}
            base_env.update(env)
            return run_wt(
                fx.base_args("close") + ["--task", task], extra_env=base_env
            )

        def assert_still_open():
            self.assertTrue(path.is_dir())
            leases = fx.read_ledger()["leases"]
            lease = next(l for l in leases if l["task"] == "am-062-dev")
            self.assertEqual(lease["status"], "open")
            self.assertIsNone(lease["closing_at"])

        # Healthy topology but unmerged dev branch: local ancestry still blocks.
        ahead_log = fx.base / "am-062-ahead.log"
        code, out, err = close_with(
            {
                "FAKE_AM_LOG": str(ahead_log),
                "FAKE_AM_STATUS_RC": "1",
                "FAKE_AM_STATUS_REMINDER_DRIFT": "1",
            }
        )
        self.assertEqual(code, 1)
        self.assertIn("not merged", err)
        assert_still_open()
        self.assertEqual(
            [c["argv"][0] for c in am_commands(ahead_log)], ["status"]
        )
        self.assertEqual(
            am_commands(ahead_log)[0]["argv"],
            ["status", "--repo", payload["path"], "--json"],
        )

        # status process rc 2 and invalid JSON exit_code fail closed.
        for env in (
            {"FAKE_AM_STATUS_RC": "2"},
            {"FAKE_AM_STATUS_EXIT_CODE": "2"},
            {
                "FAKE_AM_STATUS_PAYLOAD": json_env(
                    am_status_payload(exit_code=False)
                )
            },
            {
                "FAKE_AM_STATUS_PAYLOAD": json_env(
                    am_status_payload(exit_code="1")
                )
            },
            {"FAKE_AM_STATUS_STDOUT": "not json"},
            {"FAKE_AM_STATUS_STDOUT": "[1, 2]"},
        ):
            code, out, err = close_with(env)
            self.assertEqual(code, 2, err)
            assert_still_open()

        # Malformed topology and worktree entries fail closed exit 2.
        bad_row = am_worktree_row()
        bad_row.pop("path")
        no_path_related = am_worktree_row(path=str(fx.base / "other-worktree"))
        no_path_related.pop("path")
        missing_topology = am_status_payload()
        missing_topology.pop("topology")
        malformed_topology_cases = (
            missing_topology,
            am_status_payload(topology=None),
            am_status_payload(topology=[]),
            am_status_payload(topology={"worktrees": {}}),
            am_status_payload(topology={"worktrees": ["bad"]}),
            am_status_payload(topology={"worktrees": [bad_row]}),
            am_status_payload(topology={"worktrees": [am_worktree_row(path=123)]}),
            am_status_payload(
                topology={"worktrees": [no_path_related, am_worktree_row()]}
            ),
            am_status_payload(
                topology={
                    "worktrees": [
                        am_worktree_row(path=None),
                        am_worktree_row(),
                    ]
                }
            ),
            am_status_payload(
                topology={
                    "worktrees": [
                        am_worktree_row(path=str(fx.base / "other-worktree"))
                    ]
                }
            ),
            am_status_payload(
                topology={"worktrees": [am_worktree_row(), am_worktree_row()]}
            ),
        )
        for bad in malformed_topology_cases:
            code, out, err = close_with(
                {"FAKE_AM_STATUS_PAYLOAD": json_env(bad)}
            )
            self.assertEqual(code, 2, err)
            assert_still_open()

        # Missing/null/non-bool required topology flags fail closed exit 2.
        for field in ("bare", "prunable", "clean", "unlanded"):
            for value in ("__missing__", None, "false", 1):
                row = am_worktree_row()
                if value == "__missing__":
                    row.pop(field)
                else:
                    row[field] = value
                bad = am_status_payload(
                    topology={"worktrees": [row]}
                )
                code, out, err = close_with(
                    {"FAKE_AM_STATUS_PAYLOAD": json_env(bad)}
                )
                self.assertEqual(code, 2, err)
                assert_still_open()

        # rc1 status with blocking topology flags exits 1.
        for field, value in (
            ("bare", True),
            ("prunable", True),
            ("clean", False),
            ("unlanded", True),
        ):
            row = am_worktree_row(**{field: value})
            blocking = am_status_payload(
                exit_code=1, topology={"worktrees": [row]}
            )
            code, out, err = close_with(
                {
                    "FAKE_AM_STATUS_RC": "1",
                    "FAKE_AM_STATUS_PAYLOAD": json_env(blocking),
                }
            )
            self.assertEqual(code, 1, err)
            self.assertIn("not closeable", err)
            assert_still_open()

        # rc1 + JSON exit_code 0 is not downgraded: blocking topology still fails.
        row = am_worktree_row(unlanded=True)
        code, out, err = close_with(
            {
                "FAKE_AM_STATUS_RC": "1",
                "FAKE_AM_STATUS_PAYLOAD": json_env(
                    am_status_payload(
                        exit_code=0, topology={"worktrees": [row]}
                    )
                ),
            }
        )
        self.assertEqual(code, 1, err)
        self.assertIn("not closeable", err)
        assert_still_open()

        # Merged dev branch + rc1 status + REMINDER_DRIFT note closes.
        run_git(fx.repo, "merge", "--ff-only", "wt/worker-one/am-062-dev")
        code, out, err = close_with(
            {
                "FAKE_AM_STATUS_RC": "1",
                "FAKE_AM_STATUS_EXIT_CODE": "0",
                "FAKE_AM_STATUS_REMINDER_DRIFT": "1",
            }
        )
        self.assertEqual(code, 0, err)
        self.assertFalse(path.exists())
        self.assertEqual(fx.read_ledger()["leases"][-1]["status"], "closed")

        # rc0 status + JSON exit_code 1 with healthy topology succeeds.
        code, out, err = run_wt(
            fx.open_args(task="am-062-json1"),
            extra_env={"FAKE_AM_VARIANT": "062"},
        )
        self.assertEqual(code, 0, err)
        payload2 = json.loads(out)
        path2 = Path(payload2["path"])
        run_git(fx.repo, "merge", "--ff-only", "wt/worker-one/am-062-json1")
        code, out, err = run_wt(
            fx.base_args("close") + ["--task", "am-062-json1", "--json"],
            extra_env={
                "FAKE_AM_VARIANT": "062",
                "FAKE_AM_STATUS_EXIT_CODE": "1",
            },
        )
        self.assertEqual(code, 0, err)
        self.assertEqual(json.loads(out)["close_reason"], "closed")
        self.assertFalse(path2.exists())

    def test_close_verify_head_guard_requires_abort(self):
        configurations = (
            ("no-am", None, None, None),
            ("am-062", "062", "status", ["status"]),
            ("am-070", "070", "check-close", ["worktree", "check-close"]),
        )
        for label, variant, _, expected_close_prefix in configurations:
            with self.subTest(label=label):
                if variant is None:
                    fx = Fixture(self)
                    open_env = {}
                    close_env = {}
                else:
                    fx = Fixture(
                        self, with_am=True, project_overrides={"am": "auto"}
                    )
                    open_env = {
                        "FAKE_AM_VARIANT": variant,
                        "FAKE_AM_LOG": str(fx.base / f"{label}-open.log"),
                    }
                    close_env = {"FAKE_AM_VARIANT": variant}

                task = f"{label}-guard"
                code, out, err = run_wt(
                    fx.open_args(task=task, mode="verify"),
                    extra_env=open_env,
                )
                self.assertEqual(code, 0, err)
                payload = json.loads(out)
                path = Path(payload["path"])
                run_git(path, "config", "user.email", "test@example.invalid")
                run_git(path, "config", "user.name", "Test User")
                (path / "detached.txt").write_text(
                    "detached\n", encoding="utf-8"
                )
                run_git(path, "add", "detached.txt")
                run_git(path, "commit", "-m", "detached commit")

                reject_log = fx.base / f"{label}-reject.log"
                env = dict(close_env)
                env["FAKE_AM_LOG"] = str(reject_log)
                code, out, err = run_wt(
                    fx.base_args("close") + ["--task", task],
                    extra_env=env,
                )
                self.assertEqual(code, 1, err)
                self.assertIn("--abort", err)
                self.assertIn("base_sha", err)
                self.assertTrue(path.is_dir())
                lease = next(
                    l for l in fx.read_ledger()["leases"] if l["task"] == task
                )
                self.assertEqual(lease["status"], "open")
                self.assertIsNone(lease["closing_at"])
                self.assertEqual(am_commands(reject_log), [])

                code, out, err = run_wt(
                    fx.base_args("close")
                    + ["--task", task, "--abort", "--json"],
                    extra_env=close_env,
                )
                self.assertEqual(code, 0, err)
                self.assertEqual(json.loads(out)["close_reason"], "aborted")
                self.assertFalse(path.exists())
                lease = next(
                    l for l in fx.read_ledger()["leases"] if l["task"] == task
                )
                self.assertEqual(lease["status"], "closed")
                self.assertEqual(lease["close_reason"], "aborted")

                clean_task = f"{label}-clean"
                code, out, err = run_wt(
                    fx.open_args(task=clean_task, mode="verify"),
                    extra_env=open_env,
                )
                self.assertEqual(code, 0, err)
                clean_payload = json.loads(out)
                clean_path = Path(clean_payload["path"])
                close_log = fx.base / f"{label}-clean-close.log"
                env = dict(close_env)
                env["FAKE_AM_LOG"] = str(close_log)
                code, out, err = run_wt(
                    fx.base_args("close")
                    + ["--task", clean_task, "--json"],
                    extra_env=env,
                )
                self.assertEqual(code, 0, err)
                self.assertEqual(json.loads(out)["close_reason"], "closed")
                self.assertFalse(clean_path.exists())
                calls = am_commands(close_log)
                if expected_close_prefix is None:
                    self.assertEqual(calls, [])
                else:
                    prefixes = [
                        c["argv"][: len(expected_close_prefix)] for c in calls
                    ]
                    self.assertIn(expected_close_prefix, prefixes)

    def test_abort_dirty_requires_force_and_force_without_abort_rejected(self):
        fx = Fixture(self)
        payload, _, _ = fx.open_dev(task="task-abort-dirty")
        path = Path(payload["path"])
        (path / "dirty.txt").write_text("dirty\n", encoding="utf-8")
        code, out, err = run_wt(
            fx.base_args("close") + ["--task", "task-abort-dirty", "--abort"]
        )
        self.assertEqual(code, 1)
        self.assertIn("not clean", err)
        self.assertTrue(path.exists())
        lease = fx.read_ledger()["leases"][0]
        self.assertEqual(lease["status"], "open")
        self.assertIsNone(lease["closing_at"])

        code, out, err = run_wt(
            fx.base_args("close") + ["--task", "task-abort-dirty", "--force"]
        )
        self.assertEqual(code, 1)
        self.assertIn("--abort", err)
        self.assertTrue(path.exists())
        self.assertEqual(fx.read_ledger()["leases"][0]["status"], "open")

        code, out, err = run_wt(
            fx.base_args("close")
            + [
                "--task",
                "task-abort-dirty",
                "--abort",
                "--force",
                "--json",
            ]
        )
        self.assertEqual(code, 0, err)
        result = json.loads(out)
        self.assertEqual(result["close_reason"], "aborted")
        self.assertFalse(path.exists())
        lease = fx.read_ledger()["leases"][0]
        self.assertEqual(lease["status"], "closed")
        self.assertEqual(lease["close_reason"], "aborted")

    def test_close_remove_exception_restores_open(self):
        fx = Fixture(self)
        payload, _, _ = fx.open_dev(task="task-remove-exc")
        path = Path(payload["path"])
        real_git = wt_manage._git

        def failing_git(args, cwd=None, timeout=wt_manage.GIT_TIMEOUT):
            if args[:2] == ["worktree", "remove"]:
                raise wt_manage.WtError(2, "simulated remove timeout")
            return real_git(args, cwd=cwd, timeout=timeout)

        with mock.patch.object(wt_manage, "_git", side_effect=failing_git):
            code, out, err = run_wt(
                fx.base_args("close") + ["--task", "task-remove-exc"]
            )
        self.assertEqual(code, 2)
        self.assertIn("simulated remove timeout", err)
        self.assertTrue(path.is_dir())
        lease = fx.read_ledger()["leases"][0]
        self.assertEqual(lease["status"], "open")
        self.assertIsNone(lease["closing_at"])

    def test_close_recovers_interrupted_closing_lease(self):
        fx = Fixture(self)
        payload, _, _ = fx.open_dev(task="task-recover")
        path = Path(payload["path"])
        run_git(fx.repo, "worktree", "remove", "--force", str(path))
        ledger = fx.read_ledger()
        lease = ledger["leases"][0]
        lease["status"] = "closing"
        lease["closing_at"] = "2026-01-01T00:00:00Z"
        fx.write_ledger(ledger)
        code, out, err = run_wt(
            fx.base_args("close") + ["--task", "task-recover", "--json"]
        )
        self.assertEqual(code, 0, err)
        result = json.loads(out)
        self.assertTrue(result["removed"])
        self.assertEqual(result["status"], "closed")
        lease = fx.read_ledger()["leases"][0]
        self.assertEqual(lease["status"], "closed")
        self.assertEqual(lease["close_reason"], "closed")

    def test_close_rejects_tampered_foreign_lease_path(self):
        fx = Fixture(self)
        payload = json.loads(
            run_wt(fx.open_args(task="task-verify", mode="verify"))[1]
        )
        original = Path(payload["path"])
        foreign = fx.worktrees / "foreign-worktree"
        run_git(fx.repo, "worktree", "add", "--detach", str(foreign), "main")
        ledger = fx.read_ledger()
        lease = ledger["leases"][0]
        lease["path"] = str(foreign)
        fx.write_ledger(ledger)
        code, out, err = run_wt(fx.base_args("close") + ["--task", "task-verify"])
        self.assertEqual(code, 1)
        self.assertIn("deterministic", err)
        self.assertTrue(foreign.is_dir())
        self.assertTrue(original.is_dir())

        # A repo mismatch is also rejected.
        ledger = fx.read_ledger()
        lease = ledger["leases"][0]
        lease["path"] = str(original)
        lease["repo"] = str(fx.base / "other-repo")
        fx.write_ledger(ledger)
        code2, out2, err2 = run_wt(fx.base_args("close") + ["--task", "task-verify"])
        self.assertEqual(code2, 1)
        self.assertIn("does not match configured repo", err2)
        self.assertTrue(original.is_dir())


@POSIX_ONLY
class WorktreeListDoctorGcTests(unittest.TestCase):
    def test_list_fields_and_read_only(self):
        fx = Fixture(self)
        payload, _, _ = fx.open_dev(task="task-list")
        path = Path(payload["path"])
        lock_path = fx.home / "diy" / "worktrees.lock"
        if lock_path.exists():
            lock_path.unlink()
        ledger_bytes = fx.ledger_path.read_bytes()
        code, out, err = run_wt(fx.base_args("list") + ["--json"])
        self.assertEqual(code, 0, err)
        data = json.loads(out)
        self.assertEqual(len(data["leases"]), 1)
        item = data["leases"][0]
        for key in (
            "project",
            "bot",
            "task",
            "mode",
            "path",
            "branch",
            "status",
            "created_at",
            "age_hours",
            "exists",
            "dirty",
            "merged",
        ):
            self.assertIn(key, item)
        self.assertTrue(item["exists"])
        self.assertFalse(item["dirty"])
        self.assertFalse(item["merged"])
        self.assertEqual(item["merge_state"], "unmodified")
        self.assertEqual(item["status"], "open")
        self.assertFalse(lock_path.exists())
        self.assertEqual(fx.ledger_path.read_bytes(), ledger_bytes)

        (path / "dirty.txt").write_text("dirty\n", encoding="utf-8")
        code, out, err = run_wt(fx.base_args("list") + ["--json"])
        item = json.loads(out)["leases"][0]
        self.assertTrue(item["dirty"])
        (path / "dirty.txt").unlink()

        run_git(path, "config", "user.email", "test@example.invalid")
        run_git(path, "config", "user.name", "Test User")
        (path / "feature.txt").write_text("feature\n", encoding="utf-8")
        run_git(path, "add", "feature.txt")
        run_git(path, "commit", "-m", "feature")
        code, out, err = run_wt(fx.base_args("list") + ["--json"])
        item = json.loads(out)["leases"][0]
        self.assertFalse(item["merged"])
        self.assertEqual(item["merge_state"], "unmerged")

        run_git(fx.repo, "merge", "--ff-only", "wt/worker-one/task-list")
        code, out, err = run_wt(fx.base_args("list") + ["--json"])
        item = json.loads(out)["leases"][0]
        self.assertTrue(item["merged"])
        self.assertEqual(item["merge_state"], "merged")
        code, out, err = run_wt(fx.base_args("close") + ["--task", "task-list"])
        self.assertEqual(code, 0, err)
        code, out, err = run_wt(fx.base_args("list") + ["--json"])
        self.assertEqual(json.loads(out)["leases"], [])
        code, out, err = run_wt(fx.base_args("list") + ["--all", "--json"])
        self.assertEqual(len(json.loads(out)["leases"]), 1)
        self.assertEqual(json.loads(out)["leases"][0]["status"], "closed")

    def test_list_and_doctor_project_filter(self):
        fx = Fixture(self)
        payload, _, _ = fx.open_dev(task="task-demo")
        other_repo = fx.base / "other-repo"
        other_repo.mkdir()
        run_git(other_repo, "init")
        run_git(other_repo, "symbolic-ref", "HEAD", "refs/heads/main")
        run_git(other_repo, "config", "user.email", "test@example.invalid")
        run_git(other_repo, "config", "user.name", "Test User")
        (other_repo / "README.md").write_text("other\n", encoding="utf-8")
        run_git(other_repo, "add", "README.md")
        run_git(other_repo, "commit", "-m", "other initial")
        profile = json.loads(fx.profile_path.read_text(encoding="utf-8"))
        profile["projects"]["other"] = dict(profile["projects"]["demo"])
        profile["projects"]["other"]["repo"] = str(other_repo)
        fx.profile_path.write_text(json.dumps(profile, indent=2) + "\n", encoding="utf-8")

        code, out, err = run_wt(fx.base_args("list") + ["--project", "demo", "--json"])
        self.assertEqual(code, 0, err)
        self.assertEqual(len(json.loads(out)["leases"]), 1)
        code, out, err = run_wt(fx.base_args("list") + ["--project", "other", "--json"])
        self.assertEqual(code, 0, err)
        self.assertEqual(json.loads(out)["leases"], [])
        code, out, err = run_wt(fx.base_args("list") + ["--project", "missing", "--json"])
        self.assertEqual(code, 1)
        self.assertIn("unknown project", err)

        code, out, err = run_wt(fx.base_args("doctor") + ["--project", "demo", "--json"])
        self.assertEqual(code, 0, err)
        data = json.loads(out)
        self.assertEqual(data["projects"], 1)
        self.assertEqual(data["active_leases"], 1)
        code, out, err = run_wt(fx.base_args("doctor") + ["--project", "other", "--json"])
        self.assertEqual(code, 0, err)
        data = json.loads(out)
        self.assertEqual(data["projects"], 1)
        self.assertEqual(data["active_leases"], 0)
        code, out, err = run_wt(fx.base_args("doctor") + ["--project", "missing", "--json"])
        self.assertEqual(code, 2)
        self.assertIn("unknown project", json.loads(out)["errors"][0])

    def test_doctor_clean_and_wild_detection(self):
        fx = Fixture(self)
        code, out, err = run_wt(fx.base_args("doctor") + ["--json"])
        self.assertEqual(code, 0, err)
        data = json.loads(out)
        self.assertEqual(data["code"], 0)
        self.assertEqual(data["projects"], 1)
        self.assertEqual(data["active_leases"], 0)
        self.assertEqual(data["issues"], [])
        self.assertEqual(data["errors"], [])
        self.assertEqual(
            data["detail"], "projects=1 active_leases=0 issues=0 errors=0"
        )

        wild = fx.worktrees / "wild-worktree"
        wild.parent.mkdir(parents=True, exist_ok=True)
        run_git(fx.repo, "worktree", "add", "--detach", str(wild), "main")
        code, out, err = run_wt(fx.base_args("doctor") + ["--json"])
        self.assertEqual(code, 1)
        data = json.loads(out)
        self.assertTrue(any("wild_worktree" in item for item in data["issues"]))
        run_git(fx.repo, "worktree", "remove", "--force", str(wild))
        code, out, err = run_wt(fx.base_args("doctor") + ["--json"])
        self.assertEqual(code, 0, out)

    def test_doctor_zombie_dirty_closing_missing_and_invalid(self):
        fx = Fixture(self, project_overrides={"zombie_hours": 1})
        fx.open_dev(task="task-zombie")
        ledger = fx.read_ledger()
        ledger["leases"][0]["created_at"] = "2000-01-01T00:00:00Z"
        fx.write_ledger(ledger)
        code, out, err = run_wt(fx.base_args("doctor") + ["--json"])
        self.assertEqual(code, 1)
        data = json.loads(out)
        self.assertTrue(any("zombie_worktree" in item for item in data["issues"]))

        # Dirty main checkout.
        readme = fx.repo / "README.md"
        original = readme.read_text(encoding="utf-8")
        readme.write_text(original + "dirty\n", encoding="utf-8")
        code, out, err = run_wt(fx.base_args("doctor") + ["--json"])
        data = json.loads(out)
        self.assertTrue(any("main_dirty" in item for item in data["issues"]))
        readme.write_text(original, encoding="utf-8")

        # Closing lease left incomplete.
        ledger = fx.read_ledger()
        ledger["leases"][0]["status"] = "closing"
        ledger["leases"][0]["closing_at"] = "2026-01-01T00:00:00Z"
        fx.write_ledger(ledger)
        code, out, err = run_wt(fx.base_args("doctor") + ["--json"])
        data = json.loads(out)
        self.assertTrue(
            any("lease_closing_incomplete" in item for item in data["issues"])
        )

        # Missing worktree for an active lease.
        ledger = fx.read_ledger()
        ledger["leases"][0]["status"] = "open"
        ledger["leases"][0]["closing_at"] = None
        fx.write_ledger(ledger)
        path = Path(ledger["leases"][0]["path"])
        run_git(fx.repo, "worktree", "remove", "--force", str(path))
        code, out, err = run_wt(fx.base_args("doctor") + ["--json"])
        data = json.loads(out)
        self.assertTrue(
            any("lease_missing_worktree" in item for item in data["issues"])
        )

        # Branch mismatch in a registered worktree.
        fx2 = Fixture(self)
        payload = json.loads(
            run_wt(fx2.open_args(task="task-mismatch", mode="verify"))[1]
        )
        path2 = Path(payload["path"])
        run_git(path2, "config", "user.email", "test@example.invalid")
        run_git(path2, "config", "user.name", "Test User")
        run_git(path2, "checkout", "-b", "unexpected-branch")
        code, out, err = run_wt(fx2.base_args("doctor") + ["--json"])
        self.assertEqual(code, 1)
        data = json.loads(out)
        self.assertTrue(
            any("worktree_branch_mismatch" in item for item in data["issues"])
        )

        # Invalid lease path is an error (exit 2).
        ledger2 = fx2.read_ledger()
        ledger2["leases"][0]["path"] = str(fx2.worktrees / "elsewhere")
        fx2.write_ledger(ledger2)
        code, out, err = run_wt(fx2.base_args("doctor") + ["--json"])
        self.assertEqual(code, 2)
        data = json.loads(out)
        self.assertTrue(
            any("lease_path_invalid" in item for item in data["errors"])
        )

    def test_doctor_is_read_only(self):
        fx = Fixture(self)
        lock_path = fx.home / "diy" / "worktrees.lock"
        code, out, err = run_wt(fx.base_args("doctor") + ["--json"])
        self.assertEqual(code, 0, err)
        self.assertFalse(lock_path.exists())
        self.assertFalse(fx.ledger_path.exists())

    def test_gc_dry_run_apply_eligibility_and_failure(self):
        fx = Fixture(self, project_overrides={"retention_hours": 1})
        payload, _, _ = fx.open_dev(task="task-old")
        old_path = Path(payload["path"])
        dirty_payload, _, _ = fx.open_dev(task="task-dirty")
        dirty_path = Path(dirty_payload["path"])
        (dirty_path / "dirty.txt").write_text("dirty\n", encoding="utf-8")
        ledger = fx.read_ledger()
        for lease in ledger["leases"]:
            lease["created_at"] = "2000-01-01T00:00:00Z"
        fx.write_ledger(ledger)
        before = fx.ledger_path.read_bytes()

        code, out, err = run_wt(fx.base_args("gc") + ["--json"])
        self.assertEqual(code, 0, err)
        data = json.loads(out)
        self.assertTrue(data["dry_run"])
        self.assertEqual(
            [item["task"] for item in data["candidates"]], ["task-old"]
        )
        self.assertEqual(data["applied"], [])
        self.assertTrue(
            any(item["reason"] == "dirty" for item in data["skipped"])
        )
        self.assertTrue(old_path.is_dir())
        self.assertTrue(dirty_path.is_dir())
        self.assertEqual(fx.ledger_path.read_bytes(), before)

        code, out, err = run_wt(fx.base_args("gc") + ["--dry-run", "--json"])
        self.assertEqual(code, 0, err)
        self.assertTrue(json.loads(out)["dry_run"])

        code, out, err = run_wt(fx.base_args("gc") + ["--apply", "--json"])
        self.assertEqual(code, 0, err)
        data = json.loads(out)
        self.assertFalse(data["dry_run"])
        self.assertEqual(
            [item["task"] for item in data["applied"]], ["task-old"]
        )
        self.assertFalse(old_path.exists())
        self.assertTrue(dirty_path.is_dir())
        by_task = {lease["task"]: lease for lease in fx.read_ledger()["leases"]}
        self.assertEqual(by_task["task-old"]["status"], "closed")
        self.assertEqual(by_task["task-old"]["close_reason"], "gc")
        self.assertFalse(by_task["task-old"]["branch_deleted"])
        self.assertEqual(by_task["task-dirty"]["status"], "open")
        branch = run_git(
            fx.repo,
            "show-ref",
            "--verify",
            "--quiet",
            "refs/heads/wt/worker-one/task-old",
            check=False,
        )
        self.assertEqual(branch.returncode, 0)

        # Removal failure restores the lease to open and exits 1.
        fx2 = Fixture(self, project_overrides={"retention_hours": 1})
        payload2, _, _ = fx2.open_dev(task="task-fail")
        path2 = Path(payload2["path"])
        ledger2 = fx2.read_ledger()
        ledger2["leases"][0]["created_at"] = "2000-01-01T00:00:00Z"
        fx2.write_ledger(ledger2)
        real_git = wt_manage._git

        def failing_git(args, cwd=None, timeout=wt_manage.GIT_TIMEOUT):
            if args[:2] == ["worktree", "remove"]:
                return subprocess.CompletedProcess(
                    ["git"] + list(args), 1, "", "simulated remove failure"
                )
            return real_git(args, cwd=cwd, timeout=timeout)

        with mock.patch.object(wt_manage, "_git", side_effect=failing_git):
            code, out, err = run_wt(fx2.base_args("gc") + ["--apply", "--json"])
        self.assertEqual(code, 1)
        data = json.loads(out)
        self.assertEqual(len(data["failures"]), 1)
        self.assertIn("simulated remove failure", data["failures"][0]["error"])
        self.assertTrue(path2.is_dir())
        lease2 = fx2.read_ledger()["leases"][0]
        self.assertEqual(lease2["status"], "open")
        self.assertIsNone(lease2["closing_at"])


class WorktreeProfileTests(unittest.TestCase):
    def setUp(self):
        self.example = json.loads(
            (
                ROOT / "schemas" / "examples" / "team_profile.example.json"
            ).read_text(encoding="utf-8")
        )

    def validate(self, profile):
        return core_profile.validate_team_profile(
            profile, allow_runtime=False, require_blackboard=False
        )

    def test_worktree_profile_defaults_and_normalization(self):
        profile = copy.deepcopy(self.example)
        profile["worktree_root"] = "~/worktrees"
        profile["projects"] = {
            "demo": {
                "repo": "~/src/demo",
                "bootstrap_links": [
                    {"source": "README.md", "target": "ignored/readme.md"}
                ],
            }
        }
        runtime = self.validate(profile)
        self.assertEqual(runtime["worktree_root"], "~/worktrees")
        project = runtime["projects"]["demo"]
        self.assertEqual(project["repo"], "~/src/demo")
        self.assertEqual(project["default_branch"], "main")
        self.assertEqual(project["remote"], "origin")
        self.assertEqual(project["am"], "auto")
        self.assertEqual(project["am_bin"], "am")
        self.assertIs(project["fetch"], True)
        self.assertEqual(project["retention_hours"], 24)
        self.assertEqual(project["zombie_hours"], 24)
        self.assertEqual(
            project["bootstrap_links"],
            [
                {
                    "source": "README.md",
                    "target": "ignored/readme.md",
                    "mode": "symlink",
                    "optional": False,
                }
            ],
        )
        custom = copy.deepcopy(self.example)
        custom["projects"] = {
            "demo": {
                "repo": "/srv/repo",
                "default_branch": "release/v1",
                "remote": "upstream",
                "am": "required",
                "am_bin": "/opt/am/bin/am",
                "fetch": False,
                "retention_hours": 8760,
                "zombie_hours": 1,
                "bootstrap_links": [
                    {
                        "source": "config/local.json",
                        "target": "logs/local.json",
                        "mode": "copy",
                        "optional": True,
                    }
                ],
            }
        }
        normalized = self.validate(custom)["projects"]["demo"]
        self.assertEqual(normalized["default_branch"], "release/v1")
        self.assertEqual(normalized["am"], "required")
        self.assertIs(normalized["fetch"], False)
        self.assertEqual(normalized["bootstrap_links"][0]["mode"], "copy")
        self.assertIs(normalized["bootstrap_links"][0]["optional"], True)

    def test_worktree_profile_rejects_invalid_root(self):
        bad_roots = [
            "worktrees",
            "relative/path",
            "~user/worktrees",
            "/a/../b",
            "~/worktrees/../x",
            "/a/\x00b",
            "/a/\nb",
            "/" + "x" * 1000,
            "",
            "   ",
            123,
            None,
        ]
        for value in bad_roots:
            profile = copy.deepcopy(self.example)
            profile["worktree_root"] = value
            with self.assertRaises(core_profile.ProfileValidationError, msg=repr(value)):
                self.validate(profile)

    def test_worktree_profile_rejects_invalid_projects_and_links(self):
        def base_project():
            return {"repo": "/srv/repo"}

        bad_projects = [None, [], "x"]
        for value in bad_projects:
            profile = copy.deepcopy(self.example)
            profile["projects"] = value
            with self.assertRaises(core_profile.ProfileValidationError):
                self.validate(profile)

        invalid_keys = ["A", "x", "with_underscore", "bad key", ""]
        for key in invalid_keys:
            profile = copy.deepcopy(self.example)
            profile["projects"] = {key: base_project()}
            with self.assertRaises(core_profile.ProfileValidationError):
                self.validate(profile)

        bad_project_values = [
            {},
            {"repo": "relative/repo"},
            {"repo": "/srv/../repo"},
            {"repo": "/srv/\x00repo"},
            {"repo": "/srv/\trepo"},
            {"repo": 123},
            {"repo": "/srv/repo", "unknown": True},
            {"repo": "/srv/repo", "default_branch": "bad..name"},
            {"repo": "/srv/repo", "default_branch": "-bad"},
            {"repo": "/srv/repo", "default_branch": "bad name"},
            {"repo": "/srv/repo", "default_branch": "@"},
            {"repo": "/srv/repo", "default_branch": ""},
            {"repo": "/srv/repo", "remote": "bad name"},
            {"repo": "/srv/repo", "remote": ".."},
            {"repo": "/srv/repo", "remote": ""},
            {"repo": "/srv/repo", "am": "maybe"},
            {"repo": "/srv/repo", "am_bin": 5},
            {"repo": "/srv/repo", "am_bin": ""},
            {"repo": "/srv/repo", "fetch": "yes"},
            {"repo": "/srv/repo", "retention_hours": 0},
            {"repo": "/srv/repo", "retention_hours": 8761},
            {"repo": "/srv/repo", "retention_hours": True},
            {"repo": "/srv/repo", "zombie_hours": 0},
            {"repo": "/srv/repo", "zombie_hours": 8761},
            {"repo": "/srv/repo", "zombie_hours": "24"},
            {"repo": "/srv/repo", "bootstrap_links": "x"},
            {
                "repo": "/srv/repo",
                "bootstrap_links": [
                    {"source": "a", "target": "ignored/a"}
                ] * 65,
            },
        ]
        for value in bad_project_values:
            profile = copy.deepcopy(self.example)
            profile["projects"] = {"demo": value}
            with self.assertRaises(
                core_profile.ProfileValidationError, msg=repr(value)
            ):
                self.validate(profile)

        bad_links = [
            "x",
            {},
            {"source": "README.md"},
            {"target": "ignored/x"},
            {"source": "/abs", "target": "ignored/x"},
            {"source": "../escape", "target": "ignored/x"},
            {"source": ".", "target": "ignored/x"},
            {"source": ".git/config", "target": "ignored/x"},
            {"source": "a/.git/config", "target": "ignored/x"},
            {"source": "README.md", "target": "/abs"},
            {"source": "README.md", "target": "../escape"},
            {"source": "README.md", "target": ".git/config"},
            {"source": "README.md", "target": "a/.git/config"},
            {"source": "README.md", "target": "ignored/x", "mode": "hardlink"},
            {"source": "README.md", "target": "ignored/x", "optional": "yes"},
            {"source": "README.md", "target": "ignored/x", "extra": 1},
        ]
        for link in bad_links:
            profile = copy.deepcopy(self.example)
            profile["projects"] = {
                "demo": {"repo": "/srv/repo", "bootstrap_links": [link]}
            }
            with self.assertRaises(
                core_profile.ProfileValidationError, msg=repr(link)
            ):
                self.validate(profile)


@POSIX_ONLY
class WorktreeCliTests(unittest.TestCase):
    def test_direct_script_invocation_bootstraps_sys_path(self):
        fx = Fixture(self)
        proc = subprocess.run(
            [
                sys.executable,
                str(ROOT / "extensions" / "wt.manage" / "wt_manage.py"),
                "--help",
            ],
            cwd=str(fx.base),
            capture_output=True,
            text=True,
            encoding="utf-8",
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        for verb in ("open", "list", "close", "doctor", "gc"):
            self.assertIn(verb, proc.stdout)

    def test_cli_help_exits_and_malformed_ledger(self):
        fx = Fixture(self)
        code, out, err = run_wt(["--help"])
        self.assertEqual(code, 0)
        for verb in ("open", "list", "close", "doctor", "gc"):
            self.assertIn(verb, out)

        code, out, err = run_wt(fx.open_args(task="missing-arg")[:-1])
        # Removing the last value leaves --mode without a value -> argparse exit 2.
        self.assertEqual(code, 2)

        code, out, err = run_wt(
            fx.base_args("open")
            + ["--project", "unknown", "--bot", "worker-one", "--task", "t"]
        )
        self.assertEqual(code, 1)
        self.assertIn("unknown project", err)

        code, out, err = run_wt(
            fx.base_args("open")
            + ["--project", "demo", "--bot", "unknown-bot", "--task", "t"]
        )
        self.assertEqual(code, 1)
        self.assertIn("unknown bot", err)

        code, out, err = run_wt(
            fx.base_args("open")
            + ["--project", "demo", "--bot", "worker-one", "--task", "Bad Task"]
        )
        self.assertEqual(code, 1)
        self.assertIn("invalid task", err)

        # Missing git executable is a controlled exit 2 without traceback.
        code, out, err = run_wt(
            fx.open_args(task="no-git"), extra_env={"PATH": ""}
        )
        self.assertEqual(code, 2)
        self.assertIn("git executable not found", err)
        self.assertNotIn("Traceback", err)

        # Malformed ledger fails closed and is never overwritten.
        fx.ledger_path.parent.mkdir(parents=True, exist_ok=True)
        corrupt = b"{broken ledger"
        fx.ledger_path.write_bytes(corrupt)
        code, out, err = run_wt(fx.base_args("list") + ["--json"])
        self.assertEqual(code, 2)
        self.assertIn("not valid json", err.lower())
        self.assertEqual(fx.ledger_path.read_bytes(), corrupt)
        code, out, err = run_wt(fx.base_args("doctor") + ["--json"])
        self.assertEqual(code, 2)
        self.assertEqual(fx.ledger_path.read_bytes(), corrupt)
        code, detail = wt_manage.doctor_for_profile(fx.profile_path, fx.home)
        self.assertEqual(code, 2)
        self.assertIn("errors=1", detail)

    def test_root_cli_wt_help_and_exit_codes(self):
        fx = Fixture(self)
        root_cli = ROOT / "ops" / "codync-diy.py"
        env = os.environ.copy()
        env.pop("CODYNC_HOME", None)
        help_proc = subprocess.run(
            [sys.executable, str(root_cli), "wt", "--help"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            env=env,
        )
        self.assertEqual(help_proc.returncode, 0, help_proc.stderr)
        for verb in ("open", "list", "close", "doctor", "gc"):
            self.assertIn(verb, help_proc.stdout)
        list_proc = subprocess.run(
            [
                sys.executable,
                str(root_cli),
                "wt",
                "list",
                "--profile",
                str(fx.profile_path),
                "--codync-home",
                str(fx.home),
                "--json",
            ],
            capture_output=True,
            text=True,
            encoding="utf-8",
            env=env,
        )
        self.assertEqual(list_proc.returncode, 0, list_proc.stderr)
        self.assertEqual(json.loads(list_proc.stdout)["leases"], [])
        bad_proc = subprocess.run(
            [sys.executable, str(root_cli), "wt"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            env=env,
        )
        self.assertEqual(bad_proc.returncode, 2)

    def test_loader_failure_is_controlled_exit2(self):
        import contextlib
        from core import projection
        from tools import cli

        def check(root):
            err = io.StringIO()
            with mock.patch.object(
                projection,
                "package_root_path",
                return_value=contextlib.nullcontext(root),
            ), mock.patch.object(projection, "_WT_MANAGE_MODULE", None):
                with redirect_stdout(io.StringIO()), redirect_stderr(err):
                    code = cli.main(["--version"])
            return code, err.getvalue()

        with tempfile.TemporaryDirectory(prefix="wt-loader-") as td:
            root = Path(td)
            (root / "extensions" / "wt.manage").mkdir(parents=True)
            code, err = check(root)
            self.assertEqual(code, 2)
            self.assertIn("cannot load wt.manage module", err)
            self.assertNotIn("Traceback", err)

            (root / "extensions" / "wt.manage" / "wt_manage.py").write_text(
                "def broken(:\n", encoding="utf-8"
            )
            code2, err2 = check(root)
            self.assertEqual(code2, 2)
            self.assertIn("cannot load wt.manage module", err2)
            self.assertNotIn("Traceback", err2)

            (root / "extensions" / "wt.manage" / "wt_manage.py").write_text(
                "", encoding="utf-8"
            )
            code3, err3 = check(root)
            self.assertEqual(code3, 2)
            self.assertIn("cannot load wt.manage module", err3)
            self.assertNotIn("Traceback", err3)

            (root / "extensions" / "wt.manage" / "wt_manage.py").write_text(
                "VALUE = 1\n", encoding="utf-8"
            )
            code4, err4 = check(root)
            self.assertEqual(code4, 2)
            self.assertIn("cannot load wt.manage module", err4)
            self.assertNotIn("Traceback", err4)

    def test_core_doctor_integration(self):
        fx = Fixture(self)
        from core import projection

        code, detail = wt_manage.doctor_for_profile(fx.profile_path, fx.home)
        self.assertEqual(code, 0)
        self.assertEqual(detail, "projects=1 active_leases=0 issues=0 errors=0")

        args = SimpleNamespace(
            profile=str(fx.profile_path),
            codync_home=str(fx.home),
            manifests_dir=str(fx.base / "missing-manifests"),
            local_root=None,
            builtin_root=None,
            audit_io=False,
        )
        out = io.StringIO()
        with mock.patch.object(
            projection, "_host_connectivity_check", return_value=(0, "ok")
        ), mock.patch.object(
            projection, "_check_db_schema", return_value=(0, "ok")
        ), mock.patch.object(
            projection, "_retired_timer_check", return_value=(0, "retired")
        ), mock.patch.object(
            projection, "_timer_check", return_value=(0, "ok")
        ):
            with redirect_stdout(out):
                projection.command_doctor(args)
        self.assertIn(
            "[ok] wt.manage: projects=1 active_leases=0 issues=0 errors=0",
            out.getvalue(),
        )

        # Profile without projects emits the skipped line.
        no_projects = fx.base / "no-projects.json"
        data = json.loads(fx.profile_path.read_text(encoding="utf-8"))
        data.pop("projects", None)
        data.pop("worktree_root", None)
        no_projects.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
        args.profile = str(no_projects)
        out2 = io.StringIO()
        with mock.patch.object(
            projection, "_host_connectivity_check", return_value=(0, "ok")
        ), mock.patch.object(
            projection, "_check_db_schema", return_value=(0, "ok")
        ), mock.patch.object(
            projection, "_retired_timer_check", return_value=(0, "retired")
        ), mock.patch.object(
            projection, "_timer_check", return_value=(0, "ok")
        ):
            with redirect_stdout(out2):
                projection.command_doctor(args)
        self.assertIn(
            "[skipped] wt.manage (no projects configured)", out2.getvalue()
        )

    def test_core_doctor_wt_advisory_and_strict(self):
        import hashlib

        fx = Fixture(self)
        from core import projection

        state_path = fx.home / "diy" / "projections.json"
        state_path.parent.mkdir(parents=True, exist_ok=True)
        profile_sha = hashlib.sha256(fx.profile_path.read_bytes()).hexdigest()
        state_path.write_text(
            json.dumps(
                {
                    "schema": "codync-diy/projections/v1",
                    "profile_sha256": profile_sha,
                    "manifests": {},
                }
            ),
            encoding="utf-8",
        )

        def run_doctor(wt_result, *, strict=None, connectivity=(0, "ok")):
            args = SimpleNamespace(
                profile=str(fx.profile_path),
                codync_home=str(fx.home),
                manifests_dir=str(fx.base / "missing-manifests"),
                local_root=None,
                builtin_root=None,
                audit_io=False,
            )
            if strict is not None:
                args.strict_wt = strict
            fake_wt = SimpleNamespace(
                doctor_for_profile=lambda *_: wt_result,
            )
            out = io.StringIO()
            with mock.patch.object(
                projection, "load_wt_manage", return_value=fake_wt
            ), mock.patch.object(
                projection, "load_manifests", return_value=[]
            ), mock.patch.object(
                projection,
                "_host_connectivity_check",
                return_value=connectivity,
            ), mock.patch.object(
                projection, "_check_db_schema", return_value=(0, "ok")
            ), mock.patch.object(
                projection, "_retired_timer_check", return_value=(0, "retired")
            ), mock.patch.object(
                projection, "_timer_check", return_value=(0, "ok")
            ), mock.patch.object(
                projection, "_intake_latest_check", return_value=(0, "ok")
            ):
                with redirect_stdout(out):
                    code = projection.command_doctor(args)
            return code, out.getvalue()

        issue = (1, "projects=1 active_leases=0 issues=1 errors=0")
        error = (2, "projects=1 active_leases=0 issues=0 errors=1")
        code, text = run_doctor(issue)
        self.assertEqual(code, 0, text)
        self.assertIn("[WARN] wt.manage:", text)
        self.assertNotIn("[FAIL] wt.manage:", text)

        code, text = run_doctor(issue, strict=True)
        self.assertEqual(code, 1, text)
        self.assertIn("[FAIL] wt.manage:", text)

        code, text = run_doctor(error)
        self.assertEqual(code, 2, text)
        self.assertIn("[UNDECIDABLE] wt.manage:", text)

        code, text = run_doctor(error, strict=True)
        self.assertEqual(code, 2, text)
        self.assertIn("[UNDECIDABLE] wt.manage:", text)

        code, text = run_doctor(issue, connectivity=(1, "token unreadable"))
        self.assertEqual(code, 1, text)
        self.assertIn("[FAIL] host-connectivity:", text)
        self.assertIn("[WARN] wt.manage:", text)


@POSIX_ONLY
class WorktreeClaudeHookTests(unittest.TestCase):
    def _fixture_with_bot(self):
        fx = Fixture(self)
        db_path = fx.home / "codync.db"
        db_path.parent.mkdir(parents=True, exist_ok=True)
        con = sqlite3.connect(db_path)
        con.execute("create table bots (id text primary key, deleted integer, config text)")
        bot_id = "11111111-2222-3333-4444-555555555555"
        con.execute(
            "insert into bots values (?, 0, ?)",
            (bot_id, json.dumps({"name": "worker-one", "kind": "bot"})),
        )
        con.execute(
            "insert into bots values (?, 0, ?)",
            (
                "groupchat-99999999-0000-0000-0000-000000000000." + bot_id,
                json.dumps({"name": "worker-one", "kind": "bot"}),
            ),
        )
        con.commit()
        con.close()
        workspace = fx.home / "bots" / bot_id / "workspace"
        workspace.mkdir(parents=True)
        return fx, bot_id, workspace

    def _hook_args(self, fx, action, extra):
        return [
            "hook",
            action,
            "--profile",
            str(fx.profile_path),
            "--codync-home",
            str(fx.home),
            "--json",
        ] + extra

    def test_hook_install_status_preserves_settings_and_is_idempotent(self):
        fx, bot_id, workspace = self._fixture_with_bot()
        settings = workspace / ".claude" / "settings.local.json"
        settings.parent.mkdir(parents=True)
        settings.write_text(
            json.dumps(
                {
                    "env": {"KEEP": "1"},
                    "hooks": {
                        "PreToolUse": [
                            {
                                "matcher": "Bash",
                                "hooks": [{"type": "command", "command": "echo keep"}],
                            }
                        ]
                    },
                }
            ),
            encoding="utf-8",
        )
        code, out, err = run_wt(
            self._hook_args(fx, "install", ["--bot", "worker-one"])
        )
        self.assertEqual(code, 0, err)
        data = json.loads(out)
        bot = data["bots"][0]
        self.assertEqual(bot["bot_id"], bot_id)
        self.assertEqual(bot["status"], "updated")
        self.assertTrue(bot["installed"])
        saved = json.loads(settings.read_text(encoding="utf-8"))
        self.assertEqual(saved["env"], {"KEEP": "1"})
        self.assertEqual(
            saved["hooks"]["PreToolUse"][0]["hooks"][0]["command"], "echo keep"
        )
        for event in ("PreToolUse", "PostToolUse", "Stop"):
            commands = []
            for entry in saved["hooks"][event]:
                commands.extend(h["command"] for h in entry.get("hooks", []))
            self.assertIn(
                f"am hook-dispatch --host claude --event {event} --auto-resolve-repo",
                commands,
            )
        code, out, err = run_wt(self._hook_args(fx, "install", ["--bot", bot_id]))
        self.assertEqual(code, 0, err)
        self.assertEqual(json.loads(out)["bots"][0]["status"], "unchanged")
        code, out, err = run_wt(
            self._hook_args(fx, "status", ["--bot", "worker-one"])
        )
        self.assertEqual(code, 0, err)
        self.assertTrue(json.loads(out)["bots"][0]["installed"])

    def test_hook_status_missing_and_bad_settings(self):
        fx, bot_id, workspace = self._fixture_with_bot()
        code, out, err = run_wt(
            self._hook_args(fx, "status", ["--bot", "worker-one"])
        )
        self.assertEqual(code, 1)
        self.assertFalse(json.loads(out)["bots"][0]["installed"])
        settings = workspace / ".claude" / "settings.local.json"
        settings.parent.mkdir(parents=True)
        settings.write_text("{broken", encoding="utf-8")
        code, out, err = run_wt(
            self._hook_args(fx, "install", ["--bot", "worker-one"])
        )
        self.assertEqual(code, 1)
        self.assertIn("invalid JSON", json.loads(out)["bots"][0]["error"])
        code, out, err = run_wt(
            self._hook_args(fx, "status", ["--bot", "missing-bot"])
        )
        self.assertEqual(code, 2)
        self.assertIn("cannot resolve", json.loads(out)["bots"][0]["error"])

    def test_hook_install_all_uses_manifest_targets(self):
        fx, bot_id, workspace = self._fixture_with_bot()
        manifests = fx.profile_path.parent / "manifests"
        manifests.mkdir(parents=True)
        (manifests / "worker.json").write_text(
            json.dumps(
                {
                    "schema": "bpc.manage/v1",
                    "id": "worker-one",
                    "deploy": {"target": bot_id, "via": "updateBot"},
                }
            ),
            encoding="utf-8",
        )
        code, out, err = run_wt(self._hook_args(fx, "install", ["--all"]))
        self.assertEqual(code, 0, err)
        data = json.loads(out)
        self.assertEqual(len(data["bots"]), 1)
        self.assertTrue(data["bots"][0]["installed"])
        self.assertTrue((workspace / ".claude" / "settings.local.json").is_file())


if __name__ == "__main__":
    unittest.main()
