#!/usr/bin/env python3
"""Tests for the Codync DIY umbrella packaging and install layer.

Standard library only.  Run with:
    python3 -m unittest discover -s tests -v
"""

import json
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
HELPER = ROOT / "ops" / "register-claude-mcp.py"
INSTALLER = ROOT / "install-codync-diy.sh"
REGISTRY = ROOT / "registry.json"
COMPAT = ROOT / "compatibility.json"
OUTREACH_DIR = ROOT / "extensions" / "outreach"
BLACKBOARD_DIR = ROOT / "extensions" / "blackboard"
BPC_MANAGE_DIR = ROOT / "extensions" / "bpc.manage"
WT_MANAGE_DIR = ROOT / "extensions" / "wt.manage"
COMM_MANAGE_DIR = ROOT / "extensions" / "comm.manage"
BACKUP_RE = re.compile(r"\.bak\.\d{8}T\d{6}Z$")
BASH = shutil.which("bash") or "bash"


def run_helper(home, args, extra_env=None):
    env = os.environ.copy()
    env["HOME"] = str(home)
    env.pop("CODYNC_HOME", None)
    env.pop("CODYNC_PORT", None)
    if extra_env:
        env.update(extra_env)
    return subprocess.run(
        [sys.executable, str(HELPER)] + args,
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
    )


def run_installer(fake_home, cody_home, args, extra_env=None):
    env = os.environ.copy()
    env["HOME"] = str(fake_home)
    env["CODYNC_HOME"] = str(cody_home)
    env["CODYNC_PORT"] = "19222"
    env["PYTHON"] = sys.executable
    if extra_env:
        env.update(extra_env)
    return subprocess.run(
        [BASH, str(INSTALLER)] + args,
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
    )


class SchemaTests(unittest.TestCase):
    def test_registry_json_schema(self):
        data = json.loads(REGISTRY.read_text(encoding="utf-8"))
        self.assertEqual(data["schema_version"], 2)
        self.assertIsInstance(data["schema"], dict)
        self.assertTrue(data["schema"].get("description"))
        self.assertIsInstance(data["schema"].get("fields"), dict)
        self.assertIsInstance(data.get("future_modules", []), list)

        self.assertEqual(
            [item["id"] for item in data["modules"]],
            ["outreach", "blackboard", "bpc.manage", "wt.manage", "comm.manage"],
        )
        outreach = data["modules"][0]
        self.assertEqual(outreach["path"], "extensions/outreach")
        self.assertEqual(outreach["version"], "1.0.0")
        self.assertEqual(outreach["layer"], "L4/L5 transport")
        self.assertEqual(outreach["entry"], "extensions/outreach")
        self.assertIs(outreach["frozen"], True)
        self.assertEqual(outreach["status"], "retired")
        self.assertIs(outreach["retired"], True)
        self.assertEqual(outreach["retired_at"], "2026-12-30")
        self.assertIn("send_message", outreach["replacement"])
        self.assertEqual(outreach["tested_hosts"], ["codync-host 2.64.3"])
        self.assertIsInstance(outreach["verify"], list)
        self.assertTrue(outreach["verify"])

        blackboard = data["modules"][1]
        self.assertEqual(blackboard["path"], "extensions/blackboard")
        self.assertEqual(blackboard["version"], "0.5.0")
        self.assertEqual(blackboard["layer"], "L7 collaboration protocol")
        self.assertEqual(blackboard["entry"], "extensions/blackboard/core")
        self.assertIs(blackboard["frozen"], False)
        self.assertEqual(blackboard["tested_hosts"], ["codync-host 2.66.1"])
        self.assertIsInstance(blackboard["verify"], list)
        self.assertTrue(blackboard["verify"])

        bpc_manage = data["modules"][2]
        self.assertEqual(bpc_manage["path"], "extensions/bpc.manage")
        self.assertEqual(bpc_manage["version"], "0.6.1")
        self.assertEqual(bpc_manage["layer"], "L2 instruction compiler")
        self.assertEqual(bpc_manage["entry"], "extensions/bpc.manage/scripts")
        self.assertIs(bpc_manage["frozen"], False)
        self.assertEqual(bpc_manage["tested_hosts"], ["codync-host 2.66.1"])
        self.assertIsInstance(bpc_manage["verify"], list)
        self.assertTrue(bpc_manage["verify"])

        wt_manage = data["modules"][3]
        self.assertEqual(wt_manage["path"], "extensions/wt.manage")
        self.assertEqual(wt_manage["version"], "0.1.0")
        self.assertEqual(wt_manage["layer"], "L3 workspace lifecycle")
        self.assertEqual(wt_manage["entry"], "extensions/wt.manage")
        self.assertIs(wt_manage["frozen"], False)
        self.assertEqual(wt_manage["tested_hosts"], ["codync-host 2.66.1"])
        self.assertIsInstance(wt_manage["verify"], list)
        self.assertTrue(wt_manage["verify"])

        comm_manage = data["modules"][4]
        self.assertEqual(comm_manage["path"], "extensions/comm.manage")
        self.assertEqual(comm_manage["version"], "0.2.0")
        self.assertEqual(comm_manage["layer"], "L6 communication interceptor")
        self.assertEqual(comm_manage["entry"], "extensions/comm.manage")
        self.assertIs(comm_manage["frozen"], False)
        self.assertEqual(comm_manage["tested_hosts"], ["codync-host 2.66.1"])
        self.assertIsInstance(comm_manage["verify"], list)
        self.assertTrue(comm_manage["verify"])
        for module in data["modules"]:
            self.assertNotIn("repo", module)
            self.assertNotIn("submodule", module)
            self.assertNotIn("pinned_tag", module)
            self.assertNotIn("pinned_commit", module)
            self.assertTrue((ROOT / module["path"]).is_dir())
            self.assertTrue((ROOT / module["entry"]).is_dir())
            for command in module["verify"]:
                self.assertNotIn("modules/", command)
        root = data["root"]
        self.assertEqual(root["version"], "0.8.0")
        self.assertEqual(root["entry"], "codync-diy")
        self.assertEqual(root["module"], "ops/codync-diy.py")
        self.assertTrue((ROOT / root["entry"]).is_file())
        self.assertTrue((ROOT / root["module"]).is_file())
        self.assertIsInstance(root["verify"], list)
        self.assertTrue(root["verify"])

    def test_compatibility_json_schema(self):
        data = json.loads(COMPAT.read_text(encoding="utf-8"))
        self.assertEqual(data["schema_version"], 1)
        self.assertEqual(data["host"], "codync-host")
        self.assertIsInstance(data["tested"], list)
        self.assertTrue(data["tested"])
        entry = next(
            (item for item in data["tested"] if item.get("version") == "2.66.1"),
            None,
        )
        self.assertIsNotNone(entry)
        self.assertEqual(entry["status"], "tested")
        self.assertEqual(entry["verified_at"], "2026-12-30")
        self.assertIn("isolated-group", entry["notes"])
        self.assertIn("send_message", entry["notes"])
        historical = next(
            (item for item in data["tested"] if item.get("version") == "2.64.3"),
            None,
        )
        self.assertIsNotNone(historical)
        self.assertEqual(historical["status"], "historical")
        self.assertIn("Linux + systemd --user", data["supported_runtime"])
        self.assertIn("Python 3", data["supported_runtime"])
        self.assertIn("does not enforce", data["installer_behavior"])
        self.assertIn("skipped by default", data["installer_behavior"])
        self.assertIn("--enable-retired-outreach", data["installer_behavior"])
        self.assertIn("no submodules are required", data["installer_behavior"])
        self.assertIsInstance(data["modules"], dict)
        outreach = data["modules"]["outreach"]
        self.assertEqual(outreach["version"], "1.0.0")
        self.assertEqual(outreach["path"], "extensions/outreach")
        self.assertEqual(outreach["status"], "retired")
        self.assertIs(outreach["retired"], True)
        self.assertEqual(outreach["retired_at"], "2026-12-30")
        self.assertIn("send_message", outreach["replacement"])
        self.assertNotIn("pinned_tag", outreach)
        self.assertNotIn("pinned_commit", outreach)
        self.assertIsInstance(outreach["requirements"], list)
        self.assertTrue(outreach["requirements"])
        blackboard = data["modules"]["blackboard"]
        self.assertEqual(blackboard["version"], "0.5.0")
        self.assertEqual(blackboard["path"], "extensions/blackboard")
        self.assertNotIn("pinned_tag", blackboard)
        self.assertNotIn("pinned_commit", blackboard)
        self.assertIsInstance(blackboard["requirements"], list)
        self.assertTrue(blackboard["requirements"])
        bpc_manage = data["modules"]["bpc.manage"]
        self.assertEqual(bpc_manage["version"], "0.6.1")
        self.assertEqual(bpc_manage["path"], "extensions/bpc.manage")
        self.assertNotIn("pinned_tag", bpc_manage)
        self.assertNotIn("pinned_commit", bpc_manage)
        self.assertIsInstance(bpc_manage["requirements"], list)
        self.assertTrue(bpc_manage["requirements"])
        self.assertIn("rollback", " ".join(bpc_manage["requirements"]))
        self.assertIn("on_demand", " ".join(bpc_manage["requirements"]))
        wt_manage = data["modules"]["wt.manage"]
        self.assertEqual(wt_manage["version"], "0.1.0")
        self.assertEqual(wt_manage["path"], "extensions/wt.manage")
        self.assertNotIn("pinned_tag", wt_manage)
        self.assertNotIn("pinned_commit", wt_manage)
        self.assertIsInstance(wt_manage["requirements"], list)
        self.assertTrue(wt_manage["requirements"])
        self.assertIn("worktrees.json", " ".join(wt_manage["requirements"]))
        self.assertIn(".am/project.json", " ".join(wt_manage["requirements"]))
        comm_manage = data["modules"]["comm.manage"]
        self.assertEqual(comm_manage["version"], "0.2.0")
        self.assertEqual(comm_manage["path"], "extensions/comm.manage")
        self.assertNotIn("pinned_tag", comm_manage)
        self.assertNotIn("pinned_commit", comm_manage)
        self.assertIsInstance(comm_manage["requirements"], list)
        self.assertTrue(comm_manage["requirements"])
        self.assertIn("PreToolUse", " ".join(comm_manage["requirements"]))
        self.assertIn("guard-state.json", " ".join(comm_manage["requirements"]))
        root = data["root"]
        self.assertEqual(root["version"], "0.8.0")
        self.assertEqual(root["entry"], "codync-diy")
        self.assertEqual(root["module"], "ops/codync-diy.py")
        self.assertIsInstance(root["requirements"], list)
        self.assertTrue(root["requirements"])

    def test_registry_and_compatibility_agree(self):
        registry = json.loads(REGISTRY.read_text(encoding="utf-8"))
        compat = json.loads(COMPAT.read_text(encoding="utf-8"))
        tested_versions = [item["version"] for item in compat["tested"]]
        active_hosts = [
            "codync-host %s" % item["version"]
            for item in compat["tested"]
            if item.get("status") == "tested"
        ]
        self.assertTrue(active_hosts)
        self.assertEqual(
            set(compat["modules"]), {item["id"] for item in registry["modules"]}
        )
        for module in registry["modules"]:
            module_id = module["id"]
            self.assertEqual(
                compat["modules"][module_id]["version"], module["version"]
            )
            self.assertEqual(compat["modules"][module_id]["path"], module["path"])
            if module_id == "outreach":
                self.assertEqual(module["tested_hosts"], ["codync-host 2.64.3"])
                self.assertEqual(compat["modules"][module_id]["status"], "retired")
            else:
                self.assertEqual(module["tested_hosts"], active_hosts)
        self.assertEqual(compat["root"]["version"], registry["root"]["version"])
        self.assertEqual(compat["root"]["entry"], registry["root"]["entry"])
        self.assertEqual(compat["root"]["module"], registry["root"]["module"])

    def test_extension_paths_exist(self):
        self.assertTrue(OUTREACH_DIR.is_dir())
        self.assertTrue(BLACKBOARD_DIR.is_dir())
        self.assertTrue(BPC_MANAGE_DIR.is_dir())
        self.assertTrue(WT_MANAGE_DIR.is_dir())
        self.assertTrue((WT_MANAGE_DIR / "wt_manage.py").is_file())
        self.assertTrue((WT_MANAGE_DIR / "README.md").is_file())
        self.assertTrue((WT_MANAGE_DIR / "tests" / "test_wt_manage.py").is_file())
        self.assertTrue((WT_MANAGE_DIR / "tests" / "mutation-wt-manage.py").is_file())
        self.assertTrue(COMM_MANAGE_DIR.is_dir())
        self.assertTrue((COMM_MANAGE_DIR / "comm_manage.py").is_file())
        self.assertTrue((COMM_MANAGE_DIR / "README.md").is_file())
        self.assertTrue((COMM_MANAGE_DIR / "SPEC.md").is_file())
        self.assertTrue((COMM_MANAGE_DIR / "tests" / "test_comm_manage.py").is_file())
        self.assertTrue(
            (COMM_MANAGE_DIR / "tests" / "mutation-comm-manage.py").is_file()
        )
        self.assertTrue(
            (OUTREACH_DIR / "ops" / "install-codync-outreach-mcp.sh").is_file()
        )
        self.assertTrue((OUTREACH_DIR / "USAGE.md").is_file())
        self.assertTrue((BLACKBOARD_DIR / "core" / "board.py").is_file())
        self.assertTrue(
            (BPC_MANAGE_DIR / "scripts" / "bpc_manage.py").is_file()
        )
        self.assertTrue((BPC_MANAGE_DIR / "SPEC.md").is_file())
        self.assertTrue((BPC_MANAGE_DIR / "README.md").is_file())
        self.assertTrue((BLACKBOARD_DIR / "core" / "team_bindings.py").is_file())
        self.assertTrue(ROOT_CLI.is_file())
        self.assertTrue(os.access(ROOT_CLI, os.X_OK))
        self.assertTrue(ROOT_SCRIPT.is_file())
        for extension in (
            OUTREACH_DIR,
            BLACKBOARD_DIR,
            BPC_MANAGE_DIR,
            WT_MANAGE_DIR,
            COMM_MANAGE_DIR,
        ):
            self.assertEqual(list(extension.rglob(".git")), [])

    def test_no_gitmodules_or_gitlinks(self):
        self.assertFalse((ROOT / ".gitmodules").exists())
        if not (ROOT / ".git").exists():
            self.skipTest("not a git checkout")
        proc = subprocess.run(
            ["git", "-C", str(ROOT), "ls-files", "--stage"],
            capture_output=True,
            text=True,
            encoding="utf-8",
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        gitlinks = [
            line
            for line in proc.stdout.splitlines()
            if line.startswith("160000 ")
        ]
        self.assertEqual(gitlinks, [])


class HelperTests(unittest.TestCase):
    def setUp(self):
        td = tempfile.TemporaryDirectory()
        self.addCleanup(td.cleanup)
        self.home = Path(td.name) / "home"
        self.home.mkdir()
        self.claude_json = self.home / ".claude.json"
        self.server = "/home/test/.local/bin/codync-outreach-mcp.py"
        self.python = "/usr/bin/python3"

    def base_args(self):
        return [
            "--server",
            self.server,
            "--python",
            self.python,
        ]

    def backup_files(self):
        return [
            p
            for p in self.home.iterdir()
            if p.name.startswith(".claude.json.bak.")
        ]

    def test_register_preserves_unrelated_and_backs_up(self):
        project = self.home / "work" / "bot-space"
        project.mkdir(parents=True)
        other = self.home / "work" / "other-space"
        other.mkdir(parents=True)
        other_key = os.path.realpath(str(other))

        original = {
            "theme": "dark",
            "numStartups": 7,
            "projects": {
                other_key: {
                    "history": [{"message": "hi"}],
                    "mcpServers": {"other_server": {"command": "other"}},
                },
                "/unrelated/key": {"custom": True},
            },
        }
        original_bytes = (json.dumps(original, indent=2) + "\n").encode("utf-8")
        self.claude_json.write_bytes(original_bytes)
        os.chmod(self.claude_json, 0o644)

        result = run_helper(
            self.home,
            self.base_args()
            + [
                "--codync-home",
                str(self.home / ".codync"),
                "--port",
                "19222",
                "--project",
                str(project) + "/",
            ],
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(list(self.home.glob(".claude.json.bak.*")).__len__(), 1)

        backups = self.backup_files()
        self.assertEqual(len(backups), 1)
        self.assertRegex(backups[0].name, BACKUP_RE)
        self.assertEqual(backups[0].read_bytes(), original_bytes)

        data = json.loads(self.claude_json.read_text(encoding="utf-8"))
        self.assertEqual(data["theme"], "dark")
        self.assertEqual(data["numStartups"], 7)
        self.assertEqual(data["projects"][other_key], original["projects"][other_key])
        self.assertEqual(data["projects"]["/unrelated/key"], {"custom": True})

        key = os.path.realpath(str(project))
        self.assertIn(key, data["projects"])
        self.assertNotIn(str(project) + "/", data["projects"])
        entry = data["projects"][key]["mcpServers"]["codync_outreach"]
        self.assertEqual(
            entry,
            {
                "type": "stdio",
                "command": self.python,
                "args": [self.server],
                "env": {},
            },
        )
        raw = self.claude_json.read_bytes()
        self.assertFalse(raw.startswith(b"\xef\xbb\xbf"))
        self.assertTrue(raw.endswith(b"\n"))
        self.assertEqual(stat.S_IMODE(self.claude_json.stat().st_mode), 0o644)

    def test_rerun_is_idempotent(self):
        project = self.home / "work" / "bot-space"
        project.mkdir(parents=True)
        self.claude_json.write_text('{"projects": {}}\n', encoding="utf-8")
        args = self.base_args() + ["--project", str(project) + "/"]
        first = run_helper(self.home, args)
        self.assertEqual(first.returncode, 0, first.stderr)
        first_bytes = self.claude_json.read_bytes()
        backups_after_first = sorted(p.name for p in self.backup_files())
        self.assertEqual(len(backups_after_first), 1)

        second = run_helper(self.home, args)
        self.assertEqual(second.returncode, 0, second.stderr)
        self.assertIn("unchanged", second.stdout)
        self.assertEqual(self.claude_json.read_bytes(), first_bytes)
        self.assertEqual(
            sorted(p.name for p in self.backup_files()), backups_after_first
        )

    def test_nondefault_env_only_when_needed(self):
        project = self.home / "work" / "bot-space"
        project.mkdir(parents=True)

        custom_home = self.home / "srv" / "codync-home"
        result = run_helper(
            self.home,
            self.base_args()
            + [
                "--codync-home",
                str(custom_home),
                "--port",
                "19333",
                "--project",
                str(project),
            ],
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        data = json.loads(self.claude_json.read_text(encoding="utf-8"))
        key = os.path.realpath(str(project))
        env = data["projects"][key]["mcpServers"]["codync_outreach"]["env"]
        self.assertEqual(
            env, {"CODYNC_HOME": str(custom_home), "CODYNC_PORT": "19333"}
        )

        # Only port non-default.
        result = run_helper(
            self.home,
            self.base_args()
            + [
                "--codync-home",
                str(self.home / ".codync"),
                "--port",
                "19444",
                "--project",
                str(project),
            ],
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        data = json.loads(self.claude_json.read_text(encoding="utf-8"))
        env = data["projects"][key]["mcpServers"]["codync_outreach"]["env"]
        self.assertEqual(env, {"CODYNC_PORT": "19444"})

        # Only home non-default.
        result = run_helper(
            self.home,
            self.base_args()
            + [
                "--codync-home",
                str(custom_home),
                "--port",
                "19222",
                "--project",
                str(project),
            ],
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        data = json.loads(self.claude_json.read_text(encoding="utf-8"))
        env = data["projects"][key]["mcpServers"]["codync_outreach"]["env"]
        self.assertEqual(env, {"CODYNC_HOME": str(custom_home)})

    def test_corrupt_json_fails_and_preserves_file(self):
        corrupt = b'{"projects": {not valid json'
        self.claude_json.write_bytes(corrupt)
        project = self.home / "work" / "bot-space"
        project.mkdir(parents=True)
        result = run_helper(
            self.home, self.base_args() + ["--project", str(project)]
        )
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("invalid JSON", result.stderr)
        self.assertEqual(self.claude_json.read_bytes(), corrupt)
        self.assertEqual(self.backup_files(), [])

    def test_no_projects_succeeds_without_creating_config(self):
        result = run_helper(self.home, self.base_args())
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse(self.claude_json.exists())
        self.assertEqual(self.backup_files(), [])

        # An existing valid config is left untouched too.
        original = b'{"projects": {}, "theme": "light"}\n'
        self.claude_json.write_bytes(original)
        result = run_helper(self.home, self.base_args())
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.claude_json.read_bytes(), original)
        self.assertEqual(self.backup_files(), [])

    def test_canonical_keys_and_dedupe(self):
        target = self.home / "work" / "bot-space"
        target.mkdir(parents=True)
        link = self.home / "link-to-bot"
        try:
            os.symlink(target, link)
            symlink_supported = True
        except (OSError, NotImplementedError):
            symlink_supported = False

        project_arg = str(self.home / "work" / "x" / ".." / "bot-space") + "/"
        args = self.base_args() + ["--project", project_arg]
        if symlink_supported:
            args += ["--project", str(link) + "/"]
        args += ["--project", str(target)]
        result = run_helper(self.home, args)
        self.assertEqual(result.returncode, 0, result.stderr)
        data = json.loads(self.claude_json.read_text(encoding="utf-8"))
        self.assertEqual(list(data["projects"].keys()), [os.path.realpath(str(target))])

    def test_multiple_projects(self):
        one = self.home / "a"
        two = self.home / "b"
        one.mkdir()
        two.mkdir()
        result = run_helper(
            self.home,
            self.base_args()
            + ["--project", str(one), "--project", str(two) + "/"],
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        data = json.loads(self.claude_json.read_text(encoding="utf-8"))
        self.assertEqual(
            set(data["projects"].keys()),
            {os.path.realpath(str(one)), os.path.realpath(str(two))},
        )

    def test_backup_collision_does_not_overwrite_atomic(self):
        import importlib.util
        from datetime import datetime, timezone
        from unittest import mock

        spec = importlib.util.spec_from_file_location(
            "register_claude_mcp_helper", HELPER
        )
        helper = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(helper)

        class FixedDateTime:
            @classmethod
            def now(cls, tz=None):
                return datetime(2026, 1, 2, 3, 4, 5, tzinfo=timezone.utc)

        config = self.home / ".claude.json"
        original = ('{"projects": {}}' + chr(10)).encode("utf-8")
        config.write_bytes(original)
        os.chmod(config, 0o600)
        with mock.patch.object(helper, "datetime", FixedDateTime):
            first = helper._create_backup(str(config), b"first", 0o600)
            second = helper._create_backup(str(config), b"second", 0o600)
        self.assertTrue(first.endswith(".bak.20260102T030405Z"))
        self.assertTrue(second.endswith(".bak.20260102T030405Z-1"))
        self.assertEqual(Path(first).read_bytes(), b"first")
        self.assertEqual(Path(second).read_bytes(), b"second")
        if os.name == "posix":
            self.assertEqual(stat.S_IMODE(Path(first).stat().st_mode), 0o600)
            self.assertEqual(stat.S_IMODE(Path(second).stat().st_mode), 0o600)
        self.assertEqual(list(self.home.glob(".*.tmp")), [])


class InstallerTests(unittest.TestCase):
    def setUp(self):
        td = tempfile.TemporaryDirectory()
        self.addCleanup(td.cleanup)
        self.base = Path(td.name)
        self.fake_home = self.base / "home"
        self.fake_home.mkdir()
        self.cody_home = self.fake_home / ".codync"
        self.cody_home.mkdir()

    def make_repo_copy(self, name="repo-copy", with_installer=True):
        temp_root = self.base / name
        (temp_root / "ops").mkdir(parents=True)
        (temp_root / "core").mkdir(parents=True)
        for relative in (
            "install-codync-diy.sh",
            "compatibility.json",
            "registry.json",
            "ops/register-claude-mcp.py",
            "core/__init__.py",
            "core/storage.py",
        ):
            shutil.copy2(ROOT / relative, temp_root / relative)
        if with_installer:
            fake_install = (
                temp_root
                / "extensions"
                / "outreach"
                / "ops"
                / "install-codync-outreach-mcp.sh"
            )
            fake_install.parent.mkdir(parents=True)
            fake_install.write_text("#!/usr/bin/env bash\nexit 0\n", encoding="utf-8")
        return temp_root

    def run_repo_installer(self, root, args, extra_env=None):
        env = os.environ.copy()
        env["HOME"] = str(self.fake_home)
        env["USERPROFILE"] = str(self.fake_home)
        env["CODYNC_HOME"] = str(self.cody_home)
        env["CODYNC_PORT"] = "19222"
        env["PYTHON"] = sys.executable
        if extra_env:
            env.update(extra_env)
        return subprocess.run(
            [BASH, "install-codync-diy.sh"] + args,
            cwd=str(root),
            env=env,
            capture_output=True,
            text=True,
            encoding="utf-8",
        )

    def test_bash_syntax_and_help(self):
        syntax = subprocess.run(
            [BASH, "-n", "install-codync-diy.sh"],
            cwd=str(ROOT),
            capture_output=True,
            text=True,
            encoding="utf-8",
        )
        self.assertEqual(syntax.returncode, 0, syntax.stderr)
        help_result = subprocess.run(
            [BASH, "install-codync-diy.sh", "--help"],
            cwd=str(ROOT),
            capture_output=True,
            text=True,
            encoding="utf-8",
        )
        self.assertEqual(help_result.returncode, 0, help_result.stderr)
        for token in (
            "--enable-retired-outreach",
            "--allow-downgrade",
            "--claude-project",
            "--skip-outreach",
            "Deprecated",
            "Requires --enable-retired-outreach",
            "--help",
        ):
            self.assertIn(token, help_result.stdout)

    def test_default_skips_outreach_and_never_touches_claude_json(self):
        explicit = self.base / "explicit" / "project"
        workspace = self.cody_home / "bots" / "a" / "workspace"
        explicit.mkdir(parents=True)
        workspace.mkdir(parents=True)
        temp_root = self.make_repo_copy(with_installer=False)
        result = self.run_repo_installer(
            temp_root,
            ["--claude-project", str(explicit) + "/"],
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("compatibility matrix", result.stdout)
        self.assertIn("codync-host 2.66.1", result.stdout)
        self.assertIn("Skipping retired outreach extension installer", result.stdout)
        self.assertIn("outreach: retired/archived 2026-12-30", result.stdout)
        self.assertIn("send_message + rounds + publish_artifact", result.stdout)
        self.assertIn("Done.", result.stdout)
        self.assertFalse((self.fake_home / ".claude.json").exists())
        self.assertNotIn("Registering codync_outreach", result.stdout)

    def test_skip_outreach_deprecated_noop(self):
        result = self.run_repo_installer(ROOT, ["--skip-outreach"])
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("--skip-outreach is deprecated and now a no-op", result.stderr)
        self.assertIn("Skipping retired outreach extension installer", result.stdout)
        self.assertFalse((self.fake_home / ".claude.json").exists())

    def test_allow_downgrade_without_enable_rejected(self):
        result = self.run_repo_installer(ROOT, ["--allow-downgrade"])
        self.assertEqual(result.returncode, 2)
        self.assertIn("--allow-downgrade requires --enable-retired-outreach", result.stderr)
        self.assertFalse((self.fake_home / ".claude.json").exists())

    def test_skip_and_enable_conflict(self):
        result = self.run_repo_installer(
            ROOT, ["--skip-outreach", "--enable-retired-outreach"]
        )
        self.assertEqual(result.returncode, 2)
        self.assertIn("--skip-outreach conflicts with --enable-retired-outreach", result.stderr)
        self.assertFalse((self.fake_home / ".claude.json").exists())

    def test_retired_outreach_installer_direct_call_requires_env(self):
        installer = (
            OUTREACH_DIR / "ops" / "install-codync-outreach-mcp.sh"
        )
        fake_home = self.base / "refused-home"
        fake_home.mkdir()
        env = os.environ.copy()
        env["HOME"] = str(fake_home)
        env["CODYNC_HOME"] = str(self.cody_home)
        env.pop("CODYNC_ENABLE_RETIRED_OUTREACH", None)
        refused = subprocess.run(
            [BASH, str(installer)],
            env=env,
            capture_output=True,
            text=True,
            encoding="utf-8",
        )
        self.assertEqual(refused.returncode, 2, refused.stderr)
        self.assertIn("CODYNC_ENABLE_RETIRED_OUTREACH=1", refused.stderr)
        self.assertEqual(sorted(p.name for p in fake_home.iterdir()), [])
        env["CODYNC_ENABLE_RETIRED_OUTREACH"] = "1"
        allowed = subprocess.run(
            [BASH, str(installer), "--help"],
            env=env,
            capture_output=True,
            text=True,
            encoding="utf-8",
        )
        self.assertEqual(allowed.returncode, 0, allowed.stderr)
        self.assertIn("Usage: install-codync-outreach-mcp.sh", allowed.stdout)

    def test_enable_restores_legacy_install_and_registration(self):
        temp_root = self.make_repo_copy(name="repo-legacy")
        fake_install = (
            temp_root
            / "extensions"
            / "outreach"
            / "ops"
            / "install-codync-outreach-mcp.sh"
        )
        fake_install.write_text(
            "#!/usr/bin/env bash\n"
            'printf "INSTALLER_ARGS:%s\\n" "$*"\n'
            'printf "INSTALLER_ENV:%s\\n" "${CODYNC_ENABLE_RETIRED_OUTREACH:-}"\n',
            encoding="utf-8",
        )
        bot_a = self.cody_home / "bots" / "a" / "workspace"
        bot_b = self.cody_home / "bots" / "b" / "workspace"
        not_workspace = self.cody_home / "bots" / "c" / "workspace"
        explicit = self.base / "explicit" / "project"
        for path in (bot_a, bot_b, explicit):
            path.mkdir(parents=True)
        not_workspace.parent.mkdir(parents=True)
        not_workspace.write_text("not a directory", encoding="utf-8")

        result = self.run_repo_installer(
            temp_root,
            [
                "--enable-retired-outreach",
                "--allow-downgrade",
                "--claude-project",
                str(explicit) + "/",
            ],
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("Installing retired outreach extension", result.stdout)
        self.assertIn("Registering codync_outreach in Claude Code", result.stdout)
        self.assertIn("Summary", result.stdout)
        self.assertIn("INSTALLER_ARGS:--allow-downgrade", result.stdout)
        self.assertIn("INSTALLER_ENV:1", result.stdout)

        config_path = self.fake_home / ".claude.json"
        data = json.loads(config_path.read_text(encoding="utf-8"))
        keys = set(data["projects"].keys())
        expected = {
            os.path.realpath(str(bot_a)),
            os.path.realpath(str(bot_b)),
            os.path.realpath(str(explicit)),
        }
        self.assertEqual(keys, expected)
        self.assertNotIn(os.path.realpath(str(self.fake_home)), keys)
        self.assertNotIn(os.path.realpath(str(not_workspace)), keys)

        server = str(self.fake_home / ".local" / "bin" / "codync-outreach-mcp.py")
        for key in expected:
            entry = data["projects"][key]["mcpServers"]["codync_outreach"]
            self.assertEqual(entry["type"], "stdio")
            self.assertEqual(entry["command"], sys.executable)
            self.assertEqual(len(entry["args"]), 1)
            self.assertEqual(os.path.normpath(entry["args"][0]), os.path.normpath(server))
            self.assertEqual(entry["env"], {})

    def test_enable_no_projects_warns_and_succeeds(self):
        temp_root = self.make_repo_copy(name="repo-noproj")
        result = self.run_repo_installer(
            temp_root, ["--enable-retired-outreach"]
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("warning: no Claude Code project directories", result.stderr)
        self.assertIn("hint: pass --claude-project DIR", result.stderr)
        self.assertFalse((self.fake_home / ".claude.json").exists())

    def test_enable_missing_outreach_installer_fails(self):
        temp_root = self.make_repo_copy(name="repo-missing", with_installer=False)
        missing = self.run_repo_installer(
            temp_root, ["--enable-retired-outreach"]
        )
        self.assertNotEqual(missing.returncode, 0)
        self.assertIn("missing outreach extension installer", missing.stderr)
        self.assertIn("git checkout -- extensions/outreach", missing.stderr)
        self.assertNotIn("git submodule", missing.stderr)

    def test_enable_installer_failure_propagates(self):
        temp_root = self.make_repo_copy(name="repo-fail")
        fake_install = (
            temp_root
            / "extensions"
            / "outreach"
            / "ops"
            / "install-codync-outreach-mcp.sh"
        )
        fake_install.write_text("#!/usr/bin/env bash\nexit 7\n", encoding="utf-8")
        failed = self.run_repo_installer(
            temp_root, ["--enable-retired-outreach"]
        )
        self.assertNotEqual(failed.returncode, 0)
        self.assertIn("outreach extension installer failed", failed.stderr)


class RepositoryHygieneTests(unittest.TestCase):
    def test_text_files_are_utf8_no_bom_lf(self):
        skip_dirs = {".git", "__pycache__", ".pytest_cache", ".venv"}
        bad = []
        for path in ROOT.rglob("*"):
            if not path.is_file():
                continue
            if any(part in skip_dirs for part in path.relative_to(ROOT).parts):
                continue
            if path.suffix in {".pyc", ".pyo"}:
                continue
            data = path.read_bytes()
            rel = path.relative_to(ROOT).as_posix()
            if data.startswith(b"\xef\xbb\xbf"):
                bad.append("%s: BOM" % rel)
            if b"\r" in data:
                bad.append("%s: CRLF/CR" % rel)
        self.assertEqual(bad, [])

    def test_install_script_is_executable(self):
        # On Windows filesystems the executable bit is not meaningful, so only
        # enforce it on POSIX hosts.
        if os.name == "posix":
            self.assertTrue(os.access(INSTALLER, os.X_OK))


if __name__ == "__main__":
    unittest.main()


# --- root codync-diy sync/check integration -------------------------------

import hashlib
import sqlite3
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

ROOT_CLI = ROOT / "codync-diy"
ROOT_SCRIPT = ROOT / "ops" / "codync-diy.py"


def sha256_file(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def create_host_db(db_path, cwd=None):
    db_path.parent.mkdir(parents=True, exist_ok=True)
    config = {
        "name": "Example Worker",
        "description": "previous compiled instructions",
        "cwd": str(cwd) if cwd else "",
    }
    connection = sqlite3.connect(str(db_path))
    try:
        connection.execute(
            "create table bots (id text primary key, deleted integer default 0, config text)"
        )
        connection.execute(
            "create table entries (seq integer primary key, bot_id text, kind text, "
            "turn integer, created_at text, data text)"
        )
        connection.execute("create table kv (k text primary key, v text)")
        connection.execute(
            "insert into bots (id, deleted, config) values (?, 0, ?)",
            ("example-worker-code", json.dumps(config)),
        )
        connection.commit()
    finally:
        connection.close()


class MockHostServer:
    """Offline mock of the Codync local API used by outreach/bpc.manage."""

    def __init__(self, db_path, fail_update=False, fail_preflight=False):
        self.db_path = Path(db_path)
        self.fail_update = fail_update
        self.fail_preflight = fail_preflight
        self.calls = []
        self.auth_headers = []
        owner = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, format, *args):
                return

            def _send(self, status, payload):
                raw = json.dumps(payload).encode("utf-8")
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def do_POST(self):
                length = int(self.headers.get("Content-Length", "0"))
                body_raw = self.rfile.read(length).decode("utf-8")
                try:
                    body = json.loads(body_raw) if body_raw else {}
                except ValueError:
                    body = {}
                owner.calls.append((self.path, body))
                owner.auth_headers.append(self.headers.get("Authorization", ""))
                if self.path == "/api/history":
                    if owner.fail_preflight:
                        self._send(500, {"error": "simulated failure"})
                        return
                    self._send(200, {"messages": []})
                    return
                if self.path == "/api/chatCall":
                    if owner.fail_preflight:
                        self._send(500, {"error": "simulated failure"})
                        return
                    self._send(200, {"tasks": []})
                    return
                if self.path == "/api/updateBot":
                    if owner.fail_update:
                        self._send(500, {"error": "simulated failure"})
                        return
                    bot_id = body.get("id")
                    description = body.get("description", "")
                    connection = sqlite3.connect(str(owner.db_path))
                    try:
                        row = connection.execute(
                            "select config from bots where id = ?", (bot_id,)
                        ).fetchone()
                        if row is None:
                            self._send(404, {"error": "unknown bot"})
                            return
                        config = json.loads(row[0]) if row[0] else {}
                        config["description"] = description
                        connection.execute(
                            "update bots set config = ? where id = ?",
                            (json.dumps(config), bot_id),
                        )
                        connection.commit()
                    finally:
                        connection.close()
                    self._send(200, {"ok": True})
                    return
                self._send(404, {"error": "unknown method"})

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.port = self.server.server_address[1]
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def close(self):
        self.server.shutdown()
        self.server.server_close()


class RootCliTests(unittest.TestCase):
    def setUp(self):
        td = tempfile.TemporaryDirectory(prefix="codync-diy-root-")
        self.addCleanup(td.cleanup)
        self.base = Path(td.name)
        self.home = self.base / "home"
        self.home.mkdir()
        self.diy = self.home / "diy"
        self.manifests = self.diy / "manifests"
        self.manifests.mkdir(parents=True)
        examples = BPC_MANAGE_DIR / "examples"
        shutil.copytree(examples / "on_demand", self.diy / "on_demand")
        shutil.copytree(examples / "shared", self.diy / "shared")
        profile = json.loads((ROOT / "schemas" / "examples" / "team_profile.example.json").read_text(encoding="utf-8"))
        profile["outreach"] = {
            "briefing_mode": "cooldown",
            "allow_cross_group_reach": True,
            "brief_quota_without_boss": 5,
            "strict_workorder": True,
        }
        self.profile_path = self.diy / "team_profile.json"
        self.profile_path.write_text(
            json.dumps(profile, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
        )
        manifest = json.loads((examples / "manifest.example.json").read_text(encoding="utf-8"))
        self.manifest_path = self.manifests / "example-worker.json"
        self.manifest_path.write_text(
            json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
        )
        self.cwd = self.home / "bots" / "example-worker-code" / "workspace"
        self.token = "test-token-9f3a8c1b7d6e5f4a"
        (self.home / "token").write_text(self.token + "\n", encoding="utf-8")
        self.db_path = self.home / "codync.db"
        create_host_db(self.db_path, cwd=self.cwd)
        self.env = os.environ.copy()
        self.env["CODYNC_HOME"] = str(self.home)
        self.env.pop("CODYNC_PORT", None)

    def run_cli(self, args, extra_env=None, direct=False):
        env = dict(self.env)
        if extra_env:
            env.update(extra_env)
        if direct:
            if os.name == "nt":
                cmd = [sys.executable, str(ROOT_CLI)] + args
            else:
                cmd = [str(ROOT_CLI)] + args
        else:
            cmd = [sys.executable, str(ROOT_SCRIPT)] + args
        return subprocess.run(
            cmd,
            env=env,
            capture_output=True,
            text=True,
            encoding="utf-8",
        )

    def sync_args(self, *extra):
        return [
            "sync",
            "--codync-home",
            str(self.home),
            "--profile",
            str(self.profile_path),
            "--manifests-dir",
            str(self.manifests),
            "--local-root",
            str(self.diy),
        ] + list(extra)

    def check_args(self):
        return [
            "check",
            "--codync-home",
            str(self.home),
            "--profile",
            str(self.profile_path),
            "--manifests-dir",
            str(self.manifests),
            "--local-root",
            str(self.diy),
        ]

    def assert_no_leak(self, text):
        self.assertNotIn(self.token, text)
        self.assertNotIn(str(self.home), text)
        self.assertNotIn(str(self.base), text)

    def test_cli_help_version_and_usage_exit_code(self):
        version = self.run_cli(["--version"], direct=True)
        self.assertEqual(version.returncode, 0, version.stderr)
        self.assertEqual(version.stdout.strip(), "codync-diy 0.8.0")

        help_proc = self.run_cli(["--help"])
        self.assertEqual(help_proc.returncode, 0)
        for verb in ("init", "doctor", "sync", "check", "status", "run", "rollback", "gc", "collab", "intake", "wt"):
            self.assertIn(verb, help_proc.stdout)
        doctor_help = self.run_cli(["doctor", "--help"])
        self.assertEqual(doctor_help.returncode, 0, doctor_help.stderr)
        self.assertIn("--strict-wt", doctor_help.stdout)
        bad = self.run_cli(["unknown-command"])
        self.assertEqual(bad.returncode, 2)
        no_cmd = self.run_cli([])
        self.assertEqual(no_cmd.returncode, 2)

    def test_sync_projects_three_surfaces_without_touching_outreach_and_installs_on_demand(self):
        policy_path = self.home / "outreach" / "group_policy.json"
        policy_path.parent.mkdir(parents=True)
        old_policy = {
            "version": 1,
            "defaults": {
                "strict_workorder": False,
                "custom_default": "keep-me",
                "briefing_mode": "dri",
            },
            "groups": {"example-group": {"briefing_mode": "cooldown", "chief": "example-chief"}},
            "custom_top": {"unchanged": True},
        }
        old_bytes = (json.dumps(old_policy, indent=2) + "\n").encode("utf-8")
        policy_path.write_bytes(old_bytes)
        old_mtime_ns = policy_path.stat().st_mtime_ns

        proc = self.run_cli(self.sync_args())
        self.assertEqual(proc.returncode, 0, proc.stderr)

        self.assertIn("[skipped] outreach (retired)", proc.stdout)
        self.assertEqual(policy_path.read_bytes(), old_bytes)
        self.assertEqual(policy_path.stat().st_mtime_ns, old_mtime_ns)
        self.assertEqual(sorted(p.name for p in policy_path.parent.iterdir()), ["group_policy.json"])
        self.assertEqual(list(policy_path.parent.glob("group_policy.json.bak.*")), [])

        bindings = json.loads(
            (self.home / "blackboard" / "team_bindings.json").read_text(encoding="utf-8")
        )
        self.assertEqual(bindings["schema"], "codync-diy/blackboard-bindings/v1")
        self.assertEqual(
            bindings["members"]["example-admin"]["blackboard_roles"], ["coordinator"]
        )
        self.assertEqual(
            bindings["members"]["example-worker-code"]["blackboard_roles"], ["developer"]
        )
        self.assertEqual(
            bindings["members"]["example-lens-verdict"]["blackboard_roles"], ["verifier"]
        )
        self.assertEqual(
            bindings["members"]["example-worker-design"]["capabilities"],
            ["worker:design", "lens:direct_patch"],
        )
        self.assertEqual(
            bindings["organization"], {"id": "example-org", "name": "Example Organization"}
        )

        installed = self.cwd / "bpc.manage" / "on_demand" / "deep-review.md"
        self.assertTrue(installed.is_file())
        source = self.diy / "on_demand" / "deep-review.md"
        self.assertEqual(installed.read_bytes(), source.read_bytes())
        if os.name == "posix":
            self.assertEqual(stat.S_IMODE(installed.stat().st_mode), 0o444)

        state_path = self.home / "diy" / "projections.json"
        state = json.loads(state_path.read_text(encoding="utf-8"))
        self.assertEqual(state["schema"], "codync-diy/projections/v1")
        self.assertEqual(state["profile_sha256"], sha256_file(self.profile_path))
        self.assertEqual(state["outreach"], {"retired": True})
        self.assertEqual(policy_path.read_bytes(), old_bytes)
        self.assertEqual(
            state["blackboard"]["file_sha256"],
            sha256_file(self.home / "blackboard" / "team_bindings.json"),
        )
        manifest_key = "example-worker.json"
        self.assertEqual(
            state["manifests"][manifest_key]["manifest_sha256"],
            sha256_file(self.manifest_path),
        )
        self.assertRegex(state["manifests"][manifest_key]["compiled_sha256"], r"^[0-9a-f]{64}$")
        if os.name == "posix":
            self.assertEqual(stat.S_IMODE(state_path.stat().st_mode), 0o600)
        self.assert_no_leak(proc.stdout + proc.stderr)

        rerun = self.run_cli(self.sync_args())
        self.assertEqual(rerun.returncode, 0, rerun.stderr)
        self.assertIn("changed=no", rerun.stdout)
        self.assertIn("[skipped] outreach (retired)", rerun.stdout)
        self.assertEqual(policy_path.read_bytes(), old_bytes)
        self.assertEqual(policy_path.stat().st_mtime_ns, old_mtime_ns)
        self.assertEqual(sorted(p.name for p in policy_path.parent.iterdir()), ["group_policy.json"])
        self.assertEqual(list(policy_path.parent.glob("group_policy.json.bak.*")), [])

    def test_sync_fresh_home_creates_no_outreach_state(self):
        proc = self.run_cli(self.sync_args())
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("[skipped] outreach (retired)", proc.stdout)
        self.assertFalse((self.home / "outreach").exists())
        self.assert_no_leak(proc.stdout + proc.stderr)

    def test_command_is_write_op_calibration_table(self):
        from core import projection

        false_cases = [
            "git tag -l",
            "git tag --list",
            "git tag",
            "git tag -n",
            "git tag -n5",
            "git tag -l 'v*'",
            "git -C repo tag -l",
            "git tag --contains abc",
            "git tag --points-at HEAD",
            "git tag --sort=refname",
            "git tag --verify v1",
            "git tag -v v1",
            "git tag --format='%(refname)'",
            "ls -la 2>/dev/null",
            "ls -la 2> /dev/null",
            "cmd >/dev/null",
            "cmd &>/dev/null",
            "cmd 2>&1",
            "git status --porcelain 2>/dev/null",
        ]
        true_cases = [
            "git tag v0.7.1",
            "git tag -a v1 -m x",
            "git tag -d v1",
            "git tag -f v1",
            "git tag -ld v1",
            "git tag -la v1",
            "git tag -- -l",
            "git tag -l && git tag v1",
            "cat > /tmp/x <<'EOF'",
            "echo x >/tmp/y",
            "echo hi > file",
            "echo hi > /dev/null2",
            "rm x 2>/dev/null",
            "sed -i 's/a/b/' x",
            "perl -i -pe 's/a/b/' x",
        ]
        for command in false_cases:
            with self.subTest(command=command):
                self.assertFalse(projection._command_is_write_op(command))
        for command in true_cases:
            with self.subTest(command=command):
                self.assertTrue(projection._command_is_write_op(command))

    def test_sync_dry_run_writes_nothing_and_apply_uses_public_update_bot(self):
        proc = self.run_cli(self.sync_args("--dry-run"))
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("dry-run", proc.stdout)
        self.assertFalse((self.home / "outreach" / "group_policy.json").exists())
        self.assertFalse((self.home / "blackboard" / "team_bindings.json").exists())
        self.assertFalse((self.home / "diy" / "projections.json").exists())
        self.assertFalse((self.home / ".sync.lock").exists())
        self.assertFalse(self.cwd.exists())

        mock = MockHostServer(self.db_path)
        self.addCleanup(mock.close)
        applied = self.run_cli(
            self.sync_args("--apply"), extra_env={"CODYNC_PORT": str(mock.port)}
        )
        self.assertEqual(applied.returncode, 0, applied.stderr)
        self.assert_no_leak(applied.stdout + applied.stderr)
        update_calls = [call for call in mock.calls if call[0] == "/api/updateBot"]
        self.assertEqual(len(update_calls), 1)
        self.assertEqual(update_calls[0][1]["id"], "example-worker-code")
        self.assertTrue(all(header.startswith("Bearer ") for header in mock.auth_headers))
        connection = sqlite3.connect(str(self.db_path))
        try:
            config = json.loads(
                connection.execute(
                    "select config from bots where id = 'example-worker-code'"
                ).fetchone()[0]
            )
        finally:
            connection.close()
        self.assertIn("Example Organization", config["description"])
        snapshots = list((self.home / "bpc.manage" / "state").rglob("*.json"))
        self.assertTrue(snapshots)

    def test_check_ok_and_detects_projection_and_install_drift(self):
        mock = MockHostServer(self.db_path)
        self.addCleanup(mock.close)
        sync = self.run_cli(
            self.sync_args("--apply"), extra_env={"CODYNC_PORT": str(mock.port)}
        )
        self.assertEqual(sync.returncode, 0, sync.stderr)

        ok = self.run_cli(self.check_args(), extra_env={"CODYNC_PORT": str(mock.port)})
        self.assertEqual(ok.returncode, 0, ok.stdout + ok.stderr)
        self.assertIn("codync-diy check: ok", ok.stdout)
        self.assertIn("[skipped] outreach (retired)", ok.stdout)
        self.assertNotIn("outreach-hash", ok.stdout)
        self.assertNotIn("outreach-preflight", ok.stdout)
        self.assertIn("[ok] blackboard-hash:", ok.stdout)
        self.assertIn("[ok] bpc.manage:example-worker.json:", ok.stdout)
        self.assertIn("[ok] check-live:example-worker.json:", ok.stdout)
        self.assert_no_leak(ok.stdout + ok.stderr)

        policy_path = self.home / "outreach" / "group_policy.json"
        policy_path.parent.mkdir(parents=True, exist_ok=True)
        policy_path.write_text('{"version": 1}\n', encoding="utf-8")
        ignored = self.run_cli(
            self.check_args(), extra_env={"CODYNC_PORT": str(mock.port)}
        )
        self.assertEqual(ignored.returncode, 0, ignored.stdout + ignored.stderr)
        self.assertIn("[skipped] outreach (retired)", ignored.stdout)

        installed = self.cwd / "bpc.manage" / "on_demand" / "deep-review.md"
        os.chmod(installed, 0o644)
        installed.write_text("tampered\n", encoding="utf-8")
        install_drift = self.run_cli(
            self.check_args(), extra_env={"CODYNC_PORT": str(mock.port)}
        )
        self.assertEqual(install_drift.returncode, 1, install_drift.stdout)
        self.assertIn("[FAIL] bpc.manage:example-worker.json:", install_drift.stdout)
        os.chmod(installed, 0o644)
        installed.write_bytes((self.diy / 'on_demand' / 'deep-review.md').read_bytes())
        os.chmod(installed, 0o444)


    def test_sync_supports_declared_non_active_company_under_organization(self):
        manifest = json.loads(self.manifest_path.read_text(encoding="utf-8"))
        manifest["company"] = "example-org-labs"
        self.manifest_path.write_text(
            json.dumps(manifest, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
        mock = MockHostServer(self.db_path)
        self.addCleanup(mock.close)
        proc = self.run_cli(
            self.sync_args("--apply"), extra_env={"CODYNC_PORT": str(mock.port)}
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        connection = sqlite3.connect(str(self.db_path))
        try:
            config = json.loads(
                connection.execute(
                    "select config from bots where id = 'example-worker-code'"
                ).fetchone()[0]
            )
        finally:
            connection.close()
        self.assertIn("You are Example Worker Code", config["description"])
        self.assertIn("in Example Organization Labs.", config["description"])
        bindings = json.loads(
            (self.home / "blackboard" / "team_bindings.json").read_text(
                encoding="utf-8"
            )
        )
        self.assertEqual(
            bindings["organization"],
            {"id": "example-org", "name": "Example Organization"},
        )

    def test_check_undecidable_without_projection_state(self):
        mock = MockHostServer(self.db_path)
        self.addCleanup(mock.close)
        proc = self.run_cli(self.check_args(), extra_env={"CODYNC_PORT": str(mock.port)})
        self.assertEqual(proc.returncode, 2, proc.stdout + proc.stderr)
        self.assertIn("[UNDECIDABLE] state:", proc.stdout)
        self.assertIn("codync-diy check: undecidable", proc.stdout)
        self.assert_no_leak(proc.stdout + proc.stderr)

    def _fake_systemctl_env(self):
        extra = {}
        if os.name == "posix":
            bin_dir = self.base / "fakebin"
            bin_dir.mkdir(exist_ok=True)
            script = bin_dir / "systemctl"
            script.write_text(
                "#!/bin/sh" + chr(10)
                + 'if [ "$3" = "codync-outreach-deliver.timer" ]; then echo inactive; exit 3; fi' + chr(10)
                + 'if [ "$2" = "is-active" ]; then echo active; exit 0; fi' + chr(10)
                + "exit 1" + chr(10),
                encoding="utf-8",
            )
            os.chmod(script, 0o755)
            extra["PATH"] = str(bin_dir) + os.pathsep + self.env.get("PATH", "")
        return extra

    def _write_intake_latest(self, payload=None):
        inbox = self.home / "shared" / "inbox"
        inbox.mkdir(parents=True, exist_ok=True)
        doc = (
            payload
            if payload is not None
            else {
                "version": 1,
                "updated_at": "2026-12-24T00:00:00Z",
                "archives": [],
            }
        )
        path = inbox / "LATEST.json"
        path.write_text(json.dumps(doc, indent=2) + chr(10), encoding="utf-8")
        return path

    def test_doctor_ok_and_untracked_vs_drift(self):
        mock = MockHostServer(self.db_path)
        self.addCleanup(mock.close)
        extra = {"CODYNC_PORT": str(mock.port)}
        extra.update(self._fake_systemctl_env())
        self._write_intake_latest()
        sync = self.run_cli(self.sync_args(), extra_env=extra)
        self.assertEqual(sync.returncode, 0, sync.stderr)

        ok = self.run_cli(
            [
                "doctor",
                "--codync-home",
                str(self.home),
                "--profile",
                str(self.profile_path),
                "--manifests-dir",
                str(self.manifests),
                "--local-root",
                str(self.diy),
            ],
            extra_env=extra,
        )
        self.assertEqual(ok.returncode, 0, ok.stdout + ok.stderr)
        self.assertIn("codync-diy doctor: ok", ok.stdout)
        for name in (
            "host-connectivity",
            "db-schema",
            "profile",
            "profile-hash",
            "blackboard-hash",
            "manifest-hash:example-worker.json",
            "bpc.manage:example-worker.json",
            "on_demand:example-worker.json",
            "compiled-hash:example-worker.json",
            "intake-timer",
            "intake-latest",
        ):
            self.assertIn(f"[ok] {name}:", ok.stdout)
        self.assertIn("[retired/skipped] timer: codync-outreach-deliver.timer retired", ok.stdout)
        if os.name == "posix":
            self.assertIn(
                "[retired/skipped] timer: codync-outreach-deliver.timer retired (state=inactive)",
                ok.stdout,
            )
        self.assertNotIn("outreach-hash", ok.stdout)
        self.assert_no_leak(ok.stdout + ok.stderr)

        # A new manifest that has never been synced is untracked, not drift.
        copy_path = self.manifests / "example-copy.json"
        copy_path.write_bytes(self.manifest_path.read_bytes())
        untracked = self.run_cli(
            [
                "doctor",
                "--codync-home",
                str(self.home),
                "--profile",
                str(self.profile_path),
                "--manifests-dir",
                str(self.manifests),
                "--local-root",
                str(self.diy),
            ],
            extra_env=extra,
        )
        self.assertEqual(untracked.returncode, 0, untracked.stdout + untracked.stderr)
        self.assertIn(
            "[untracked] manifest-hash:example-copy.json:", untracked.stdout
        )
        self.assertIn(
            "untracked manifests (run sync): example-copy.json",
            untracked.stdout,
        )
        self.assertNotIn("codync-diy doctor: failed", untracked.stdout)
        copy_path.unlink()

        # A recorded manifest whose bytes changed is real drift.
        original = self.manifest_path.read_bytes()
        self.manifest_path.write_bytes(original + chr(10).encode("utf-8"))
        drift = self.run_cli(
            [
                "doctor",
                "--codync-home",
                str(self.home),
                "--profile",
                str(self.profile_path),
                "--manifests-dir",
                str(self.manifests),
                "--local-root",
                str(self.diy),
            ],
            extra_env=extra,
        )
        self.assertEqual(drift.returncode, 1, drift.stdout + drift.stderr)
        self.assertIn(
            "[FAIL] manifest-hash:example-worker.json: drift", drift.stdout
        )
        self.assertIn("codync-diy doctor: failed", drift.stdout)
        self.manifest_path.write_bytes(original)

    def test_doctor_checks_intake_timer_and_latest(self):
        mock = MockHostServer(self.db_path)
        self.addCleanup(mock.close)
        extra = {"CODYNC_PORT": str(mock.port)}
        extra.update(self._fake_systemctl_env())
        sync = self.run_cli(self.sync_args(), extra_env=extra)
        self.assertEqual(sync.returncode, 0, sync.stderr)
        doctor_args = [
            "doctor",
            "--codync-home",
            str(self.home),
            "--profile",
            str(self.profile_path),
            "--manifests-dir",
            str(self.manifests),
            "--local-root",
            str(self.diy),
        ]
        missing = self.run_cli(doctor_args, extra_env=extra)
        self.assertEqual(missing.returncode, 1, missing.stdout + missing.stderr)
        self.assertIn("[FAIL] intake-latest:", missing.stdout)
        self.assertIn("shared/inbox/LATEST.json not found", missing.stdout)

        latest_path = self._write_intake_latest()
        ok = self.run_cli(doctor_args, extra_env=extra)
        self.assertEqual(ok.returncode, 0, ok.stdout + ok.stderr)
        self.assertIn("[ok] intake-timer:", ok.stdout)
        if os.name == "posix":
            self.assertIn("[ok] intake-timer: codync-diy-intake.timer is active", ok.stdout)
        self.assertIn("[ok] intake-latest: shared/inbox/LATEST.json readable archives=0", ok.stdout)

        latest_path.write_text('{"version": 999}' + chr(10), encoding="utf-8")
        bad_schema = self.run_cli(doctor_args, extra_env=extra)
        self.assertEqual(bad_schema.returncode, 1, bad_schema.stdout + bad_schema.stderr)
        self.assertIn("[FAIL] intake-latest:", bad_schema.stdout)

        if os.name != "posix":
            return
        self._write_intake_latest()
        bin_dir = self.base / "fakebin-inactive-intake"
        bin_dir.mkdir(exist_ok=True)
        script = bin_dir / "systemctl"
        script.write_text(
            "#!/bin/sh" + chr(10)
            + 'if [ "$3" = "codync-diy-intake.timer" ]; then echo inactive; exit 3; fi' + chr(10)
            + 'if [ "$3" = "codync-outreach-deliver.timer" ]; then echo inactive; exit 3; fi' + chr(10)
            + 'if [ "$2" = "is-active" ]; then echo active; exit 0; fi' + chr(10)
            + "exit 1" + chr(10),
            encoding="utf-8",
        )
        os.chmod(script, 0o755)
        inactive_env = dict(extra)
        inactive_env["PATH"] = str(bin_dir) + os.pathsep + os.environ.get("PATH", "")
        inactive = self.run_cli(doctor_args, extra_env=inactive_env)
        self.assertEqual(inactive.returncode, 1, inactive.stdout + inactive.stderr)
        self.assertIn("[FAIL] intake-timer:", inactive.stdout)
        self.assertIn("codync-diy-intake.timer state=inactive", inactive.stdout)

    def test_retired_timer_and_host_connectivity_checks_unit(self):
        from unittest import mock
        from core import projection
        from core import host as core_host

        class FakeProc:
            def __init__(self, rc, out):
                self.returncode = rc
                self.stdout = out
                self.stderr = ""

        with mock.patch.object(
            projection.shutil, "which", return_value="/bin/systemctl"
        ), mock.patch.object(
            projection.subprocess, "run", return_value=FakeProc(3, "inactive")
        ):
            code, detail = projection._retired_timer_check()
            self.assertEqual(code, 0)
            self.assertIn("retired (state=inactive)", detail)
        with mock.patch.object(
            projection.shutil, "which", return_value="/bin/systemctl"
        ), mock.patch.object(
            projection.subprocess, "run", return_value=FakeProc(0, "active")
        ):
            code, detail = projection._retired_timer_check()
            self.assertEqual(code, 1)
            self.assertIn("unexpectedly active", detail)
        with mock.patch.object(
            projection.shutil, "which", return_value="/bin/systemctl"
        ), mock.patch.object(
            projection.subprocess,
            "run",
            side_effect=subprocess.TimeoutExpired("systemctl", 1),
        ):
            code, detail = projection._retired_timer_check()
            self.assertEqual(code, 2)
            self.assertIn("cannot query retired timer", detail)

        with mock.patch.object(
            projection._host, "load_token", return_value="token"
        ), mock.patch.object(
            projection._host, "get_port", return_value=19222
        ), mock.patch.object(
            projection.socket, "create_connection", side_effect=OSError("refused")
        ) as connect:
            code, detail = projection._host_connectivity_check(self.home)
            self.assertEqual(code, 1)
            self.assertIn("unreachable", detail)
            connect.assert_called_once_with(("127.0.0.1", 19222), timeout=projection.HOST_CONNECTIVITY_TIMEOUT)
        with mock.patch.object(
            projection._host, "load_token", side_effect=core_host.HostError("bad token")
        ):
            code, detail = projection._host_connectivity_check(self.home)
            self.assertEqual(code, 1)
            self.assertIn("host token unreadable", detail)

    def test_lifecycle_init_status_run_gc_and_rollback(self):
        new_home = self.base / "init-home"
        init = self.run_cli(["init", "--codync-home", str(new_home)])
        self.assertEqual(init.returncode, 0, init.stderr)
        self.assertIn("created_profile=yes", init.stdout)
        profile = new_home / "diy" / "team_profile.json"
        self.assertTrue(profile.is_file())
        self.assertTrue((new_home / "diy" / "manifests").is_dir())
        self.assertFalse((new_home / "outreach").exists())
        self.assertEqual(
            profile.read_bytes(),
            (ROOT / "schemas" / "examples" / "team_profile.example.json").read_bytes(),
        )
        if os.name == "posix":
            self.assertEqual(stat.S_IMODE(profile.stat().st_mode), 0o600)
        again = self.run_cli(["init", "--codync-home", str(new_home)])
        self.assertEqual(again.returncode, 0, again.stderr)
        self.assertIn("created_profile=no", again.stdout)

        missing_status = self.run_cli(
            ["status", "--codync-home", str(self.home)]
        )
        self.assertEqual(missing_status.returncode, 2)

        mock = MockHostServer(self.db_path)
        self.addCleanup(mock.close)
        extra = {"CODYNC_PORT": str(mock.port)}
        sync = self.run_cli(self.sync_args("--apply"), extra_env=extra)
        self.assertEqual(sync.returncode, 0, sync.stderr)

        status = self.run_cli(["status", "--codync-home", str(self.home)])
        self.assertEqual(status.returncode, 0, status.stderr)
        self.assertIn("profile_sha256=", status.stdout)
        self.assertIn("outreach=retired", status.stdout)
        self.assertIn("blackboard=", status.stdout)
        self.assertIn("manifests=1", status.stdout)

        run_ok = self.run_cli(
            ["run", "validate-profile", "--profile", str(self.profile_path)]
        )
        self.assertEqual(run_ok.returncode, 0, run_ok.stderr)
        self.assertIn("validate-profile: ok", run_ok.stdout)
        run_missing = self.run_cli(["run"])
        self.assertEqual(run_missing.returncode, 2)

        gc_dir = self.base / "gc-state"
        gc_dir.mkdir()
        names = [
            "snapshot-20260101T000001Z-aaaa.json",
            "snapshot-20260101T000002Z-bbbb.json",
            "snapshot-20260101T000003Z-cccc.json",
        ]
        for name in names:
            (gc_dir / name).write_text("{}", encoding="utf-8")
        gc_dry = self.run_cli(
            ["gc", "--state-dir", str(gc_dir), "--keep", "2", "--dry-run"]
        )
        self.assertEqual(gc_dry.returncode, 0, gc_dry.stderr)
        self.assertIn("[dry-run] gc remove " + names[0], gc_dry.stdout)
        self.assertEqual(len(list(gc_dir.glob("snapshot-*.json"))), 3)
        gc_real = self.run_cli(["gc", "--state-dir", str(gc_dir), "--keep", "2"])
        self.assertEqual(gc_real.returncode, 0, gc_real.stderr)
        self.assertEqual(
            sorted(path.name for path in gc_dir.glob("snapshot-*.json")),
            names[1:],
        )
        gc_repo = self.run_cli(["gc", "--state-dir", str(ROOT), "--dry-run"])
        self.assertEqual(gc_repo.returncode, 2)
        self.assertIn("public repository", gc_repo.stderr)

        snapshots = sorted(
            (self.home / "bpc.manage" / "state").glob("snapshot-*.json")
        )
        self.assertTrue(snapshots)
        rollback = self.run_cli(
            [
                "rollback",
                "--snapshot",
                str(snapshots[0]),
                "--dry-run",
                "--codync-home",
                str(self.home),
            ],
            extra_env=extra,
        )
        self.assertEqual(rollback.returncode, 0, rollback.stderr)
        self.assertIn("rollback: dry-run", rollback.stdout)
        self.assert_no_leak(rollback.stdout + rollback.stderr)

    def test_sync_lock_timeout_controlled_exit2_and_dry_run_no_lock(self):
        import io
        from contextlib import redirect_stderr, redirect_stdout
        from unittest import mock
        from core import projection, storage
        from tools import cli

        fresh_home = self.base / "dry-lock-home"
        dry = self.run_cli(
            [
                "sync",
                "--dry-run",
                "--codync-home",
                str(fresh_home),
                "--profile",
                str(self.profile_path),
                "--manifests-dir",
                str(self.manifests),
                "--local-root",
                str(self.diy),
            ]
        )
        self.assertEqual(dry.returncode, 0, dry.stderr)
        self.assertFalse((fresh_home / ".sync.lock").exists())

        alias = self.base / "home-alias"
        try:
            os.symlink(self.home, alias)
        except (OSError, NotImplementedError):
            alias = self.home
        lock_path = self.home / ".sync.lock"
        with storage.file_lock(lock_path, timeout=1):
            self.assertTrue(lock_path.exists())
            with mock.patch.object(projection, "SYNC_LOCK_TIMEOUT", 0.1):
                args = self.sync_args()
                args[args.index("--codync-home") + 1] = str(alias)
                out = io.StringIO()
                err = io.StringIO()
                with redirect_stdout(out), redirect_stderr(err):
                    code = cli.main(args)
            self.assertEqual(code, 2, out.getvalue() + err.getvalue())
            text = out.getvalue() + err.getvalue()
            self.assertIn("lock", err.getvalue().lower())
            self.assertNotIn("Traceback", text)
            self.assertNotIn(str(self.home), text)
            # Dry-run skips the lock and still works while sync holds it.
            with mock.patch.object(projection, "SYNC_LOCK_TIMEOUT", 0.1):
                out = io.StringIO()
                err = io.StringIO()
                with redirect_stdout(out), redirect_stderr(err):
                    dry_code = cli.main(self.sync_args("--dry-run"))
            self.assertEqual(dry_code, 0, out.getvalue() + err.getvalue())

    def test_sync_commit_order_state_last(self):
        import io
        from contextlib import redirect_stderr, redirect_stdout
        from unittest import mock
        from core import projection
        from tools import cli

        policy_path = self.home / "outreach" / "group_policy.json"
        policy_path.parent.mkdir(parents=True)
        old_policy = b'{"version": 1, "defaults": {"strict_workorder": false}}\n'
        policy_path.write_bytes(old_policy)
        blackboard_path = self.home / "blackboard" / "team_bindings.json"
        state_path = self.home / "diy" / "projections.json"
        writes = []
        real_write = projection.atomic_write_bytes

        def recording_write(path, data, mode):
            writes.append(Path(path))
            return real_write(path, data, mode)

        out = io.StringIO()
        err = io.StringIO()
        with mock.patch.object(
            projection, "atomic_write_bytes", side_effect=recording_write
        ):
            with redirect_stdout(out), redirect_stderr(err):
                rc = cli.main(self.sync_args())
        self.assertEqual(rc, 0, out.getvalue() + err.getvalue())
        self.assertEqual(writes, [blackboard_path, state_path])
        self.assertEqual(policy_path.read_bytes(), old_policy)
        state = json.loads(state_path.read_text(encoding="utf-8"))
        self.assertEqual(state["outreach"], {"retired": True})

    def test_sync_failure_after_blackboard_write_then_rerun_recovers(self):
        import io
        from contextlib import redirect_stderr, redirect_stdout
        from unittest import mock
        from core import projection
        from tools import cli

        policy_path = self.home / "outreach" / "group_policy.json"
        policy_path.parent.mkdir(parents=True)
        old_policy = b'{"version": 1, "defaults": {"strict_workorder": false}}\n'
        policy_path.write_bytes(old_policy)
        first = self.run_cli(self.sync_args())
        self.assertEqual(first.returncode, 0, first.stderr)
        self.assertIn("[skipped] outreach (retired)", first.stdout)
        state_path = self.home / "diy" / "projections.json"
        blackboard_path = self.home / "blackboard" / "team_bindings.json"
        state_path.unlink()
        blackboard_path.unlink()

        real_write = projection.atomic_write_bytes
        written = []

        def failing_write(path, data, mode):
            if Path(path) == state_path:
                raise OSError("simulated crash before state commit")
            written.append(Path(path))
            return real_write(path, data, mode)

        with mock.patch.object(
            projection, "atomic_write_bytes", side_effect=failing_write
        ):
            with self.assertRaises(OSError):
                with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
                    cli.main(self.sync_args())
        self.assertEqual(written, [blackboard_path])
        self.assertFalse(state_path.exists())
        self.assertEqual(policy_path.read_bytes(), old_policy)
        self.assertEqual(list(policy_path.parent.glob("group_policy.json.bak.*")), [])

        rerun = self.run_cli(self.sync_args())
        self.assertEqual(rerun.returncode, 0, rerun.stderr)
        self.assertIn("changed=no", rerun.stdout)
        self.assertIn("[skipped] outreach (retired)", rerun.stdout)
        state = json.loads(state_path.read_text(encoding="utf-8"))
        self.assertEqual(state["outreach"], {"retired": True})
        self.assertEqual(
            state["blackboard"]["file_sha256"], sha256_file(blackboard_path)
        )
        self.assertEqual(policy_path.read_bytes(), old_policy)
        self.assertEqual(list(policy_path.parent.glob("group_policy.json.bak.*")), [])
        self.assertEqual(list(policy_path.parent.glob("group_policy.json.bak.*")), [])

    def test_blackboard_require_skip_and_v050_state_compatibility(self):
        mock = MockHostServer(self.db_path)
        self.addCleanup(mock.close)
        extra = {"CODYNC_PORT": str(mock.port)}
        extra.update(self._fake_systemctl_env())
        self._write_intake_latest()
        doctor_args = [
            "doctor",
            "--codync-home",
            str(self.home),
            "--profile",
            str(self.profile_path),
            "--manifests-dir",
            str(self.manifests),
            "--local-root",
            str(self.diy),
        ]
        skipped_literal = "[skipped] blackboard (not configured)"
        profile_data = json.loads(self.profile_path.read_text(encoding="utf-8"))
        no_bb = json.loads(json.dumps(profile_data))
        del no_bb["blackboard"]
        self.profile_path.write_text(
            json.dumps(no_bb, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
        )

        sync = self.run_cli(self.sync_args("--apply"), extra_env=extra)
        self.assertEqual(sync.returncode, 0, sync.stderr)
        self.assertIn(skipped_literal, sync.stdout)
        blackboard_path = self.home / "blackboard" / "team_bindings.json"
        self.assertFalse(blackboard_path.exists())
        state_path = self.home / "diy" / "projections.json"
        state = json.loads(state_path.read_text(encoding="utf-8"))
        self.assertEqual(state["blackboard"], {"skipped": True})
        status = self.run_cli(["status", "--codync-home", str(self.home)])
        self.assertEqual(status.returncode, 0, status.stderr)
        self.assertIn("blackboard=skipped", status.stdout)
        check = self.run_cli(self.check_args(), extra_env=extra)
        self.assertEqual(check.returncode, 0, check.stdout + check.stderr)
        self.assertIn(skipped_literal, check.stdout)
        self.assertNotIn("blackboard-hash", check.stdout)
        doctor = self.run_cli(doctor_args, extra_env=extra)
        self.assertEqual(doctor.returncode, 0, doctor.stdout + doctor.stderr)
        self.assertIn(skipped_literal, doctor.stdout)
        self.assertNotIn("blackboard-hash", doctor.stdout)

        # Existing v0.5.0 configured blackboard state shape is still handled.
        state["blackboard"] = {
            "path": "blackboard/team_bindings.json",
            "file_sha256": "0" * 64,
            "previous_file_sha256": None,
            "backup": None,
        }
        state_path.write_text(
            json.dumps(state, indent=2, sort_keys=True) + "\n", encoding="utf-8"
        )
        check_old = self.run_cli(self.check_args(), extra_env=extra)
        self.assertEqual(check_old.returncode, 0, check_old.stdout + check_old.stderr)
        self.assertIn(skipped_literal, check_old.stdout)
        doctor_old = self.run_cli(doctor_args, extra_env=extra)
        self.assertEqual(
            doctor_old.returncode, 0, doctor_old.stdout + doctor_old.stderr
        )
        self.assertIn(skipped_literal, doctor_old.stdout)
        status_old = self.run_cli(["status", "--codync-home", str(self.home)])
        self.assertEqual(status_old.returncode, 0, status_old.stderr)
        self.assertIn("blackboard=" + "0" * 64, status_old.stdout)

        req_sync = self.run_cli(self.sync_args("--require-blackboard"))
        self.assertEqual(req_sync.returncode, 1, req_sync.stdout + req_sync.stderr)
        self.assertIn("blackboard", req_sync.stderr)
        self.assertNotIn("Traceback", req_sync.stderr)
        req_check = self.run_cli(
            self.check_args() + ["--require-blackboard"], extra_env=extra
        )
        self.assertEqual(req_check.returncode, 1, req_check.stdout + req_check.stderr)
        self.assertIn("[FAIL] profile:", req_check.stdout)

        broken = json.loads(json.dumps(profile_data))
        broken["blackboard"]["transport"]["allow_brief_in_pair_groups"] = True
        self.profile_path.write_text(
            json.dumps(broken, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
        )
        bad_sync = self.run_cli(self.sync_args())
        self.assertEqual(bad_sync.returncode, 1, bad_sync.stdout + bad_sync.stderr)
        self.assertIn("blackboard", bad_sync.stderr)
        bad_check = self.run_cli(self.check_args(), extra_env=extra)
        self.assertEqual(bad_check.returncode, 1, bad_check.stdout + bad_check.stderr)
        self.assertIn("[FAIL] profile:", bad_check.stdout)
        bad_doctor = self.run_cli(doctor_args, extra_env=extra)
        self.assertEqual(
            bad_doctor.returncode, 1, bad_doctor.stdout + bad_doctor.stderr
        )
        self.assertIn("[FAIL] profile:", bad_doctor.stdout)

        self.profile_path.write_text(
            json.dumps(profile_data, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
        resync = self.run_cli(self.sync_args("--apply"), extra_env=extra)
        self.assertEqual(resync.returncode, 0, resync.stderr)
        self.assertNotIn(skipped_literal, resync.stdout)
        ok_check = self.run_cli(self.check_args(), extra_env=extra)
        self.assertEqual(ok_check.returncode, 0, ok_check.stdout + ok_check.stderr)
        self.assertIn("[ok] blackboard-hash:", ok_check.stdout)
        ok_doctor = self.run_cli(doctor_args, extra_env=extra)
        self.assertEqual(ok_doctor.returncode, 0, ok_doctor.stdout + ok_doctor.stderr)
        self.assertIn("[ok] blackboard-hash:", ok_doctor.stdout)


# --- shared core modules (v0.6.1) ------------------------------------------

if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))


class SharedCoreTests(unittest.TestCase):
    def test_protocol_brief_backwards_compatible_and_rich_title_sha(self):
        from core import protocol

        long_brief = protocol.format_brief(
            "BLOCKED_FOR_HUMAN", "task-abc", "reason " * 50
        )
        self.assertEqual(len(long_brief), 148)
        self.assertTrue(long_brief.endswith("…"))
        self.assertEqual(
            protocol.format_brief(
                "DONE", "task-1", title="Fix bug", commit_sha="ABCDEF123456"
            ),
            "Task task-1 DONE [Fix bug] sha=abcdef12",
        )
        self.assertEqual(
            protocol.format_brief(
                "DONE",
                "task-1",
                "all checks passed",
                title="Fix bug",
                commit_sha="abcdef123456",
            ),
            "Task task-1 DONE [Fix bug] sha=abcdef12: all checks passed",
        )
        self.assertEqual(
            protocol.format_done_frame(
                "task-1", title="Fix bug", commit_sha="abcdef123456"
            ),
            "Task task-1 DONE [Fix bug] sha=abcdef12",
        )
        truncated = protocol.format_brief(
            "DONE", "task-1", "x" * 200, title="Fix bug", max_chars=40
        )
        self.assertLessEqual(len(truncated), 40)
        self.assertIn("[Fix bug]", truncated)
        with self.assertRaises(protocol.ProtocolError):
            protocol.format_brief("DONE", "task-1", max_chars=151)

    def test_protocol_exit_codes_and_self_review_marker(self):
        from core import protocol
        import hashlib

        self.assertEqual(
            protocol.EXIT_RESULT_MAP, {0: "PASS", 1: "BLOCK", 2: "UNDECIDABLE"}
        )
        self.assertEqual(protocol.exit_code_for_status("UNDECIDABLE"), 2)
        self.assertEqual(
            protocol.envelope("BLOCK", [{"id": "gate"}])["status"], "BLOCK"
        )
        with self.assertRaises(protocol.ProtocolError):
            protocol.exit_code_for_status("NOPE")

        with tempfile.TemporaryDirectory() as td:
            task_dir = Path(td) / "task"
            out_path = task_dir / "reviews" / "lens-1.json"
            out_path.parent.mkdir(parents=True)
            marker = {
                "role_id": "lens-1",
                "exit_code": 2,
                "defects": [
                    {
                        "file": "spec.json",
                        "line": 1,
                        "rule_id": "lens-self-review",
                        "summary": "self-review forbidden",
                        "repro_cmd": "",
                    }
                ],
                "patch_diff": "",
                "session_id": "lens-1-synthetic",
            }
            raw = json.dumps(marker).encode("utf-8")
            out_path.write_bytes(raw)
            entry = {
                "exit_code": 2,
                "output": {
                    "path": "reviews/lens-1.json",
                    "sha256": hashlib.sha256(raw).hexdigest(),
                },
            }
            self.assertTrue(protocol.verify_lens_self_review_exit2(entry, task_dir))
            marker["defects"][0]["rule_id"] = "lens-verdict"
            forged = json.dumps(marker).encode("utf-8")
            out_path.write_bytes(forged)
            self.assertFalse(
                protocol.verify_lens_self_review_exit2(
                    {
                        "exit_code": 2,
                        "output": {
                            "path": "reviews/lens-1.json",
                            "sha256": hashlib.sha256(forged).hexdigest(),
                        },
                    },
                    task_dir,
                )
            )
            # A valid marker outside the task directory must still be rejected.
            out_path.write_bytes(raw)
            outside = task_dir.parent / "outside.json"
            outside.write_bytes(raw)
            self.assertFalse(
                protocol.verify_lens_self_review_exit2(
                    {
                        "exit_code": 2,
                        "output": {
                            "path": "../outside.json",
                            "sha256": hashlib.sha256(raw).hexdigest(),
                        },
                    },
                    task_dir,
                )
            )
            # Persisted-output SHA mismatch is rejected.
            self.assertFalse(
                protocol.verify_lens_self_review_exit2(
                    {
                        "exit_code": 2,
                        "output": {
                            "path": "reviews/lens-1.json",
                            "sha256": "0" * 64,
                        },
                    },
                    task_dir,
                )
            )
            # Partial marker JSON missing full lens-output schema fields is rejected.
            partial = {
                "role_id": "lens-1",
                "exit_code": 2,
                "defects": [{"rule_id": "lens-self-review"}],
            }
            partial_raw = json.dumps(partial).encode("utf-8")
            out_path.write_bytes(partial_raw)
            self.assertFalse(
                protocol.verify_lens_self_review_exit2(
                    {
                        "exit_code": 2,
                        "output": {
                            "path": "reviews/lens-1.json",
                            "sha256": hashlib.sha256(partial_raw).hexdigest(),
                        },
                    },
                    task_dir,
                )
            )
            out_path.write_bytes(raw)
            self.assertFalse(
                protocol.verify_lens_self_review_exit2(
                    {**entry, "exit_code": 1}, task_dir
                )
            )

    def test_shared_lens_output_validation_schema(self):
        from core import protocol

        defect = {
            "file": "app.txt",
            "line": 1,
            "rule_id": "lint",
            "summary": "problem",
            "repro_cmd": "",
        }
        output = {
            "role_id": "lens-1",
            "exit_code": 2,
            "defects": [defect],
            "patch_diff": "",
            "session_id": "sess-lens-1",
        }
        self.assertIs(protocol.validate_lens_output(output), output)
        self.assertIs(protocol.validate_defect(defect), defect)
        bad_defects = (
            {**defect, "file": "../x"},
            {**defect, "line": 0},
            {**defect, "line": True},
            {**defect, "rule_id": ""},
            {**defect, "summary": ""},
            {**defect, "repro_cmd": 1},
            {**defect, "extra": 1},
            {"file": "app.txt"},
        )
        for bad in bad_defects:
            with self.assertRaises(protocol.ProtocolError):
                protocol.validate_defect(bad)
        bad_outputs = (
            {**output, "role_id": "../evil"},
            {**output, "role_id": "lens 1"},
            {**output, "exit_code": True},
            {**output, "exit_code": 3},
            {**output, "patch_diff": 1},
            {**output, "session_id": ""},
            {**output, "defects": [bad_defects[0]]},
            {k: v for k, v in output.items() if k != "session_id"},
            {**output, "extra": 1},
            "not-an-object",
        )
        for bad in bad_outputs:
            with self.assertRaises(protocol.ProtocolError):
                protocol.validate_lens_output(bad)

    def test_packaged_resources_resolve_from_zip_without_checkout(self):
        import zipfile

        with tempfile.TemporaryDirectory(prefix="codync-diy-zip-") as td:
            base = Path(td)
            archive = base / "codync_diy.zip"
            with zipfile.ZipFile(archive, "w") as zf:
                for top in ("core", "tools", "extensions", "schemas"):
                    for path in sorted((ROOT / top).rglob("*")):
                        if not path.is_file():
                            continue
                        rel = path.relative_to(ROOT)
                        if "__pycache__" in rel.parts:
                            continue
                        if path.suffix in (".pyc", ".pyo"):
                            continue
                        zf.write(path, rel.as_posix())
            work = base / "work"
            work.mkdir()
            home = base / "codync-home"
            profile = home / "diy" / "team_profile.json"
            script = (
                "import sys\n"
                f"sys.path.insert(0, {str(archive)!r})\n"
                "from tools.cli import main\n"
                f"assert main(['init', '--codync-home', {str(home)!r}]) == 0\n"
                f"assert main(['run', 'validate-profile', '--profile', {str(profile)!r}]) == 0\n"
            )
            env = os.environ.copy()
            env["HOME"] = str(work)
            env.pop("CODYNC_HOME", None)
            proc = subprocess.run(
                [sys.executable, "-c", script],
                cwd=str(work),
                env=env,
                capture_output=True,
                text=True,
                encoding="utf-8",
            )
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
            self.assertEqual(
                profile.read_bytes(),
                (ROOT / "schemas" / "examples" / "team_profile.example.json").read_bytes(),
            )

    def test_storage_resolves_missing_and_rejects_symlink_loop(self):
        from core import storage

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            missing = root / "missing" / "leaf.json"
            self.assertEqual(
                storage.resolve_path_checked(missing, "output"),
                Path(os.path.realpath(str(missing), strict=False)),
            )
            child = root / "child"
            child.mkdir()
            self.assertTrue(storage.path_is_within(child, root))
            self.assertFalse(storage.path_is_within(root.parent, root))
            loop = root / "loop"
            try:
                os.symlink("loop", loop)
            except (OSError, NotImplementedError):
                self.skipTest("symlinks unavailable on this platform")
            with self.assertRaises(storage.StoragePathError) as cm:
                storage.resolve_path_checked(loop, "loop-root")
            self.assertIn("loop-root", str(cm.exception))
            self.assertFalse(storage.path_is_within(loop / "x", root))


    def test_atomic_exclusive_backup_collision_mode_and_projection_wrapper(self):
        from core import projection, storage

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            target = root / "group_policy.json"
            target.write_bytes(b"old")
            if os.name == "posix":
                os.chmod(target, 0o640)
            first = storage.atomic_exclusive_backup(
                target, b"first", stamp="20260101T000000Z"
            )
            second = storage.atomic_exclusive_backup(
                target, b"second", stamp="20260101T000000Z"
            )
            self.assertEqual(first.name, "group_policy.json.bak.20260101T000000Z")
            self.assertEqual(second.name, "group_policy.json.bak.20260101T000000Z-1")
            self.assertEqual(first.read_bytes(), b"first")
            self.assertEqual(second.read_bytes(), b"second")
            if os.name == "posix":
                self.assertEqual(stat.S_IMODE(first.stat().st_mode), 0o640)
                self.assertEqual(stat.S_IMODE(second.stat().st_mode), 0o640)
            wrapped = projection.backup_existing(
                target, stamp="20260101T000000Z"
            )
            self.assertEqual(wrapped.name, "group_policy.json.bak.20260101T000000Z-2")
            self.assertEqual(wrapped.read_bytes(), b"old")
            if os.name == "posix":
                self.assertEqual(stat.S_IMODE(wrapped.stat().st_mode), 0o640)
            self.assertEqual(list(root.glob(".*.tmp")), [])

    def test_host_lookup_bot_cwd_and_check_db_schema(self):
        from core import host, projection

        with tempfile.TemporaryDirectory() as td:
            home = Path(td)
            self.assertEqual(projection.lookup_bot_cwd(home, "target"), (None, None))
            code, detail = host.check_db_schema(home / "codync.db")
            self.assertEqual(code, 2)
            self.assertIn("host database not found", detail)

            db_path = home / "codync.db"
            id_cwd = home / "id-cwd"
            name_cwd = home / "name-cwd"
            token_cwd = home / "token-cwd"
            connection = sqlite3.connect(str(db_path))
            try:
                connection.execute(
                    "create table bots (id text primary key, deleted integer default 0, config text)"
                )
                connection.execute(
                    "create table entries (seq integer primary key, bot_id text, kind text, "
                    "turn integer, created_at text, data text)"
                )
                connection.execute("create table kv (k text primary key, v text)")
                rows = [
                    ("target-deleted", 1, json.dumps({"name": "Target", "cwd": str(home / "deleted")})),
                    ("bad-row", 0, "{not json"),
                    ("group-row", 0, json.dumps({"name": "Target", "kind": "group", "cwd": str(home / "group")})),
                    ("hidden-row", 0, json.dumps({"name": "Target", "hidden": True, "cwd": str(home / "hidden")})),
                    ("thread-1", 0, json.dumps({"name": "Target", "cwd": str(home / "thread")})),
                    ("target-id", 0, json.dumps({"name": "Worker Alpha", "cwd": str(id_cwd)})),
                    ("name-bot", 0, json.dumps({"name": "Target", "cwd": str(name_cwd)})),
                    ("token-bot", 0, json.dumps({"name": "Big Target Bot", "cwd": str(token_cwd)})),
                    ("second-token", 0, json.dumps({"name": "Other Bot", "cwd": str(home / "other")})),
                ]
                connection.executemany(
                    "insert into bots (id, deleted, config) values (?, ?, ?)", rows
                )
                connection.commit()
            finally:
                connection.close()

            self.assertEqual(projection.lookup_bot_cwd(home, "target-id"), ("target-id", id_cwd))
            self.assertEqual(projection.lookup_bot_cwd(home, "Target"), ("name-bot", name_cwd))
            self.assertEqual(projection.lookup_bot_cwd(home, "big"), ("token-bot", token_cwd))
            self.assertEqual(projection.lookup_bot_cwd(home, "bot"), (None, None))
            self.assertEqual(projection.lookup_bot_cwd(home, "bad-row"), (None, None))
            code, detail = host.check_db_schema(db_path)
            self.assertEqual(code, 0)
            self.assertIn("required tables and columns present", detail)

            other_db = home / "other.db"
            connection = sqlite3.connect(str(other_db))
            try:
                connection.execute("create table bots (id text primary key, deleted integer)")
                connection.commit()
            finally:
                connection.close()
            code, detail = host.check_db_schema(other_db)
            self.assertEqual(code, 1)
            self.assertIn("table bots is missing columns: config", detail)
            empty_db = home / "empty.db"
            sqlite3.connect(str(empty_db)).close()
            code, detail = host.check_db_schema(empty_db)
            self.assertEqual(code, 1)
            self.assertIn("table bots is missing", detail)

    def test_connect_ro_query_only_and_resolve_thread_owner(self) -> None:
        from core import host

        with tempfile.TemporaryDirectory() as td:
            home = Path(td)
            db_path = home / "codync.db"
            self.assertIsNone(host.resolve_thread_owner(db_path, "task-group"))
            self.assertIsNone(host.resolve_thread_owner(db_path, " "))
            self.assertIsNone(host.resolve_thread_owner(db_path, 123))

            connection = sqlite3.connect(str(db_path))
            try:
                connection.execute(
                    "create table thread_archive "
                    "(task text, thread text, bot text, data text)"
                )
                connection.execute(
                    "create table parked_threads (id text, bot text, config text)"
                )
                connection.execute(
                    "create table bots "
                    "(id text primary key, deleted integer default 0, config text)"
                )
                connection.executemany(
                    "insert into thread_archive (task, thread, bot, data) "
                    "values (?, ?, ?, ?)",
                    [
                        (
                            "task-group",
                            "thread-group",
                            "bot-exec",
                            json.dumps({"chat": {"group": {"id": "group-main"}}}),
                        ),
                        ("task-bot", None, "bot-a", "{}"),
                        ("task-bad", None, "bot-a", "{bad json"),
                        ("task-amb", None, "bot-a", "{}"),
                        (
                            "task-multig",
                            None,
                            "bot-a",
                            json.dumps({"chat": {"group": {"id": "group-main"}}}),
                        ),
                    ],
                )
                connection.executemany(
                    "insert into parked_threads (id, bot, config) values (?, ?, ?)",
                    [
                        (
                            "task-park",
                            "bot-fallback",
                            json.dumps({"threadOf": "bot-b"}),
                        ),
                        ("task-park-fallback", "bot-c", "{}"),
                        (
                            "task-park-group",
                            None,
                            json.dumps({"chat": {"group": {"id": "group-main"}}}),
                        ),
                        (
                            "task-amb",
                            "bot-fallback",
                            json.dumps({"threadOf": "bot-b"}),
                        ),
                        ("task-park-bad", None, "{bad config"),
                        (
                            "task-multig",
                            None,
                            json.dumps({"chat": {"group": {"id": "group-other"}}}),
                        ),
                    ],
                )
                connection.executemany(
                    "insert into bots (id, deleted, config) values (?, ?, ?)",
                    [
                        (
                            "thread-lane",
                            0,
                            json.dumps({"threadOf": "bot-d"}),
                        ),
                        ("group-main", 0, json.dumps({"kind": "group"})),
                        (
                            "thread-in-group",
                            0,
                            json.dumps({"threadOf": "group-main"}),
                        ),
                        ("thread-bad", 0, "{bad config"),
                    ],
                )
                connection.commit()
            finally:
                connection.close()

            before_bytes = db_path.read_bytes()
            connection = host.connect_ro(db_path)
            try:
                self.assertEqual(
                    connection.execute("PRAGMA query_only").fetchone()[0], 1
                )
                with self.assertRaises(sqlite3.OperationalError):
                    connection.execute("create table forbidden (x)")
            finally:
                connection.close()

            self.assertEqual(
                host.resolve_thread_owner(db_path, "task-group"),
                {"kind": "group", "id": "group-main"},
            )
            self.assertEqual(
                host.resolve_thread_owner(db_path, "thread-group"),
                {"kind": "group", "id": "group-main"},
            )
            self.assertEqual(
                host.resolve_thread_owner(db_path, "task-bot"),
                {"kind": "bot", "id": "bot-a"},
            )
            self.assertEqual(
                host.resolve_thread_owner(db_path, "task-park"),
                {"kind": "bot", "id": "bot-b"},
            )
            self.assertEqual(
                host.resolve_thread_owner(db_path, "task-park-fallback"),
                {"kind": "bot", "id": "bot-c"},
            )
            self.assertEqual(
                host.resolve_thread_owner(db_path, "task-park-group"),
                {"kind": "group", "id": "group-main"},
            )
            self.assertEqual(
                host.resolve_thread_owner(db_path, "lane"),
                {"kind": "bot", "id": "bot-d"},
            )
            self.assertEqual(
                host.resolve_thread_owner(db_path, "thread-lane"),
                {"kind": "bot", "id": "bot-d"},
            )
            self.assertEqual(
                host.resolve_thread_owner(db_path, "thread-in-group"),
                {"kind": "group", "id": "group-main"},
            )
            self.assertIsNone(host.resolve_thread_owner(db_path, "task-bad"))
            self.assertIsNone(host.resolve_thread_owner(db_path, "task-park-bad"))
            self.assertIsNone(host.resolve_thread_owner(db_path, "task-amb"))
            self.assertIsNone(host.resolve_thread_owner(db_path, "task-multig"))
            self.assertIsNone(host.resolve_thread_owner(db_path, "thread-bad"))
            self.assertIsNone(host.resolve_thread_owner(db_path, "missing"))
            self.assertEqual(db_path.read_bytes(), before_bytes)

            partial_db = home / "partial.db"
            connection = sqlite3.connect(str(partial_db))
            try:
                connection.execute(
                    "create table bots "
                    "(id text primary key, deleted integer default 0, config text)"
                )
                connection.execute(
                    "insert into bots (id, deleted, config) values (?, ?, ?)",
                    ("thread-only", 0, json.dumps({"threadOf": "bot-z"})),
                )
                connection.commit()
            finally:
                connection.close()
            self.assertEqual(
                host.resolve_thread_owner(partial_db, "only"),
                {"kind": "bot", "id": "bot-z"},
            )
            self.assertIn("resolve_thread_owner", host.__all__)

    def test_profile_comm_block_validation_and_runtime_paths(self) -> None:
        from core import profile as shared

        schema = json.loads(
            (ROOT / "schemas" / "team-profile.schema.json").read_text(
                encoding="utf-8"
            )
        )
        comm_schema = schema["properties"]["comm"]
        self.assertIs(comm_schema["additionalProperties"], False)
        self.assertEqual(
            set(comm_schema["properties"]),
            {
                "cooldown_seconds",
                "dedupe_window_seconds",
                "rate_window_seconds",
                "max_calls_per_window",
            },
        )
        self.assertEqual(comm_schema["properties"]["cooldown_seconds"]["minimum"], 0)
        self.assertEqual(
            comm_schema["properties"]["cooldown_seconds"]["maximum"], 86400
        )
        self.assertEqual(
            comm_schema["properties"]["max_calls_per_window"]["minimum"], 1
        )
        self.assertEqual(
            comm_schema["properties"]["max_calls_per_window"]["maximum"], 10000
        )

        example = json.loads(
            (ROOT / "schemas" / "examples" / "team_profile.example.json").read_text(
                encoding="utf-8"
            )
        )
        with_comm = json.loads(json.dumps(example))
        with_comm["comm"] = {
            "cooldown_seconds": 30,
            "dedupe_window_seconds": 0,
            "rate_window_seconds": 60.5,
            "max_calls_per_window": 12,
        }
        runtime = shared.validate_team_profile(
            with_comm, allow_runtime=False, require_blackboard=True
        )
        self.assertEqual(
            runtime["comm"],
            {
                "cooldown_seconds": 30.0,
                "dedupe_window_seconds": 0.0,
                "rate_window_seconds": 60.5,
                "max_calls_per_window": 12,
            },
        )
        with_comm_partial = json.loads(json.dumps(with_comm))
        del with_comm_partial["blackboard"]
        partial = shared.validate_team_profile(
            with_comm_partial, allow_runtime=False, require_blackboard=False
        )
        self.assertEqual(partial["comm"], runtime["comm"])
        without_comm = json.loads(json.dumps(example))
        full_no_comm = shared.validate_team_profile(
            without_comm, allow_runtime=False, require_blackboard=True
        )
        self.assertNotIn("comm", full_no_comm)
        partial_no_comm = json.loads(json.dumps(example))
        del partial_no_comm["blackboard"]
        partial_runtime = shared.validate_team_profile(
            partial_no_comm, allow_runtime=False, require_blackboard=False
        )
        self.assertNotIn("comm", partial_runtime)

        invalid_blocks = [
            [],
            "bad",
            {"unknown": 1},
            {"cooldown_seconds": -1},
            {"cooldown_seconds": True},
            {"cooldown_seconds": "5"},
            {"cooldown_seconds": float("nan")},
            {"cooldown_seconds": float("inf")},
            {"cooldown_seconds": 10 ** 400},
            {"cooldown_seconds": 86401},
            {"dedupe_window_seconds": -0.1},
            {"rate_window_seconds": 86401},
            {"max_calls_per_window": 0},
            {"max_calls_per_window": 10001},
            {"max_calls_per_window": 2.0},
            {"max_calls_per_window": True},
        ]
        for block in invalid_blocks:
            bad = json.loads(json.dumps(example))
            bad["comm"] = block
            with self.assertRaises(shared.ProfileValidationError) as cm:
                shared.validate_team_profile(
                    bad, allow_runtime=False, require_blackboard=False
                )
            self.assertIn("team_profile.comm", str(cm.exception))

    def test_profile_validator_shared_semantics(self):
        from core import profile as shared

        example_path = ROOT / "schemas" / "examples" / "team_profile.example.json"
        example = json.loads(example_path.read_text(encoding="utf-8"))
        self.assertEqual(
            shared.validate_team_profile(
                example, allow_runtime=False, require_blackboard=False
            )["schema"],
            "bpc.manage/v1",
        )
        without_bb = json.loads(json.dumps(example))
        del without_bb["blackboard"]
        partial = shared.validate_team_profile(
            without_bb, allow_runtime=False, require_blackboard=False
        )
        self.assertNotIn("blackboard", partial)
        self.assertEqual(partial["governance"], {"mode": "mbe_with_lead"})
        with self.assertRaises(shared.ProfileValidationError):
            shared.validate_team_profile(
                without_bb, allow_runtime=False, require_blackboard=True
            )
        bad_bb = json.loads(json.dumps(example))
        bad_bb["blackboard"]["transport"]["allow_brief_in_pair_groups"] = True
        with self.assertRaises(shared.ProfileValidationError):
            shared.validate_team_profile(
                bad_bb, allow_runtime=False, require_blackboard=False
            )
        bad_direct = json.loads(json.dumps(example))
        bad_direct["blackboard"]["lenses"]["example-lens-direct-patch"][
            "allowed_patch_globs"
        ] = ["src/**"]
        with self.assertRaises(shared.ProfileValidationError) as cm:
            shared.validate_team_profile(
                bad_direct, allow_runtime=False, require_blackboard=False
            )
        self.assertIn("allowed_patch_globs", str(cm.exception))
        surrogate = json.loads(json.dumps(example))
        surrogate["company"]["name"] = "Bad " + chr(0xD800)
        with self.assertRaises(shared.ProfileValidationError) as cm:
            shared.validate_team_profile(
                surrogate, allow_runtime=False, require_blackboard=False
            )
        self.assertIn("team_profile.company.name", str(cm.exception))
        self.assertIn("unpaired surrogate", str(cm.exception))
        bad_outreach = json.loads(json.dumps(example))
        bad_outreach["outreach"] = {"brief_quota_without_boss": 1001}
        with self.assertRaises(shared.ProfileValidationError) as cm:
            shared.validate_team_profile(
                bad_outreach, allow_runtime=False, require_blackboard=False
            )
        self.assertIn("outreach", str(cm.exception))

    def test_pyproject_and_version_metadata(self):
        import tomllib

        data = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
        self.assertEqual(data["project"]["name"], "codync-diy")
        self.assertEqual(data["project"]["version"], "0.8.0")
        self.assertEqual(data["project"]["requires-python"], ">=3.12")
        self.assertEqual(data["project"]["dependencies"], [])
        self.assertEqual(
            data["project"]["scripts"]["codync-diy"], "tools.cli:main"
        )
        self.assertIn("core", data["tool"]["setuptools"]["packages"])
        self.assertIn("tools", data["tool"]["setuptools"]["packages"])
        self.assertIn("extensions", data["tool"]["setuptools"]["packages"])
        self.assertIn("schemas", data["tool"]["setuptools"]["packages"])
        self.assertIn("**/*", data["tool"]["setuptools"]["package-data"]["extensions"])
        self.assertIn("**/*", data["tool"]["setuptools"]["package-data"]["schemas"])
        from core import projection
        from tools import cli

        self.assertEqual(projection.VERSION, "0.8.0")
        self.assertEqual(cli.VERSION, "0.8.0")


class GovernanceModeTests(unittest.TestCase):
    def test_governance_mode_derivation(self):
        from core import profile as shared

        legacy = json.loads(
            (ROOT / "schemas" / "examples" / "team_profile.legacy.example.json").read_text(
                encoding="utf-8"
            )
        )
        self.assertEqual(shared.governance_mode(legacy), "mbe_with_lead")
        self.assertEqual(shared.GOVERNANCE_MODES, ("mbe_with_lead", "single_admin"))
        no_lead_legacy = json.loads(json.dumps(legacy))
        del no_lead_legacy["lead"]
        self.assertEqual(shared.governance_mode(no_lead_legacy), "single_admin")

        members = json.loads(
            (ROOT / "schemas" / "examples" / "team_profile.example.json").read_text(
                encoding="utf-8"
            )
        )
        self.assertEqual(shared.governance_mode(members), "mbe_with_lead")
        no_lead_members = json.loads(json.dumps(members))
        del no_lead_members["members"]["example-lead"]
        self.assertEqual(shared.governance_mode(no_lead_members), "single_admin")

        runtime = shared.validate_team_profile(members, allow_runtime=False)
        self.assertEqual(runtime["governance"]["mode"], "mbe_with_lead")
        self.assertEqual(shared.governance_mode(runtime), "mbe_with_lead")
        runtime_no_lead = shared.validate_team_profile(
            no_lead_members, allow_runtime=False
        )
        self.assertEqual(runtime_no_lead["governance"]["mode"], "single_admin")
        self.assertEqual(shared.governance_mode(runtime_no_lead), "single_admin")

        # Runtime governance mode is derived from lead presence, not trusted.
        forged = json.loads(json.dumps(runtime_no_lead))
        forged["governance"]["mode"] = "mbe_with_lead"
        self.assertEqual(shared.governance_mode(forged), "single_admin")
        forged_lead = json.loads(json.dumps(runtime))
        forged_lead["governance"].pop("lead", None)
        self.assertEqual(shared.governance_mode(forged_lead), "single_admin")

        partial_src = json.loads(json.dumps(members))
        del partial_src["blackboard"]
        partial = shared.validate_team_profile(
            partial_src, allow_runtime=False, require_blackboard=False
        )
        self.assertEqual(partial["governance"], {"mode": "mbe_with_lead"})

        conflict = json.loads(json.dumps(members))
        conflict["members"]["other-lead"] = json.loads(
            json.dumps(conflict["members"]["example-lead"])
        )
        with self.assertRaises(shared.ProfileValidationError):
            shared.governance_mode(conflict)
        with self.assertRaises(shared.ProfileValidationError):
            shared.validate_team_profile(conflict, allow_runtime=False)

        legacy_conflict = json.loads(json.dumps(legacy))
        legacy_conflict["members"] = {
            "other-lead": {
                "name": "Example Lead Two",
                "title": "Team Lead",
                "identity_anchor": "Coordinate.",
                "governance_role": "lead",
            }
        }
        with self.assertRaises(shared.ProfileValidationError):
            shared.governance_mode(legacy_conflict)

        dedupe = json.loads(json.dumps(legacy))
        dedupe["members"] = {
            "lead": {
                "name": "Example Lead",
                "title": "Team Lead",
                "identity_anchor": "Coordinate.",
                "governance_role": "lead",
            }
        }
        self.assertEqual(shared.governance_mode(dedupe), "mbe_with_lead")


class WorktreeProfileTests(unittest.TestCase):
    def setUp(self):
        self.example = json.loads(
            (ROOT / "schemas" / "examples" / "team_profile.example.json").read_text(
                encoding="utf-8"
            )
        )
        self.schema = json.loads(
            (ROOT / "schemas" / "team-profile.schema.json").read_text(encoding="utf-8")
        )

    def test_schema_declares_optional_worktree_fields(self):
        props = self.schema["properties"]
        self.assertIn("worktree_root", props)
        self.assertIn("projects", props)
        self.assertNotIn("worktree_root", self.schema["required"])
        self.assertNotIn("projects", self.schema["required"])
        project = self.schema["$defs"]["worktreeProject"]
        self.assertEqual(project["required"], ["repo"])
        self.assertEqual(project["properties"]["default_branch"]["default"], "main")
        self.assertEqual(project["properties"]["remote"]["default"], "origin")
        self.assertEqual(project["properties"]["am"]["enum"], ["auto", "required", "off"])
        self.assertEqual(project["properties"]["retention_hours"]["minimum"], 1)
        self.assertEqual(project["properties"]["retention_hours"]["maximum"], 8760)
        self.assertEqual(project["properties"]["zombie_hours"]["minimum"], 1)
        self.assertEqual(project["properties"]["bootstrap_links"]["maxItems"], 64)
        link = self.schema["$defs"]["worktreeLink"]
        self.assertEqual(sorted(link["required"]), ["source", "target"])
        self.assertEqual(link["properties"]["mode"]["enum"], ["symlink", "copy"])

    def test_validator_accepts_and_normalizes_worktree_registry(self):
        from core import profile as shared

        profile = json.loads(json.dumps(self.example))
        profile["worktree_root"] = "~/worktrees"
        profile["projects"] = {
            "demo": {
                "repo": "~/src/demo",
                "bootstrap_links": [
                    {"source": "README.md", "target": "ignored/readme.md"}
                ],
            }
        }
        runtime = shared.validate_team_profile(
            profile, allow_runtime=False, require_blackboard=False
        )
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
        # Backward compatibility: no worktree fields still validates unchanged.
        legacy = json.loads(json.dumps(self.example))
        legacy.pop("worktree_root", None)
        legacy.pop("projects", None)
        unchanged = shared.validate_team_profile(
            legacy, allow_runtime=False, require_blackboard=False
        )
        self.assertNotIn("projects", unchanged)
        self.assertNotIn("worktree_root", unchanged)

    def test_validator_rejects_invalid_worktree_fields(self):
        from core import profile as shared

        bad_roots = ["relative", "~/../x", "/a/\x00b", "/a/\nb", 123]
        for value in bad_roots:
            profile = json.loads(json.dumps(self.example))
            profile["worktree_root"] = value
            with self.assertRaises(shared.ProfileValidationError, msg=repr(value)):
                shared.validate_team_profile(
                    profile, allow_runtime=False, require_blackboard=False
                )
        bad_projects = [
            {"demo": {"repo": "relative/repo"}},
            {"demo": {"repo": "/srv/repo", "default_branch": "bad..name"}},
            {"demo": {"repo": "/srv/repo", "am": "maybe"}},
            {"demo": {"repo": "/srv/repo", "fetch": "yes"}},
            {"demo": {"repo": "/srv/repo", "retention_hours": 0}},
            {"demo": {"repo": "/srv/repo", "zombie_hours": 8761}},
            {"demo": {"repo": "/srv/repo", "unknown": True}},
            {
                "demo": {
                    "repo": "/srv/repo",
                    "bootstrap_links": [
                        {"source": "../escape", "target": "ignored/x"}
                    ],
                }
            },
            {
                "demo": {
                    "repo": "/srv/repo",
                    "bootstrap_links": [
                        {"source": "README.md", "target": ".git/config"}
                    ],
                }
            },
            {
                "demo": {
                    "repo": "/srv/repo",
                    "bootstrap_links": [
                        {"source": "README.md", "target": "ignored/x", "mode": "hardlink"}
                    ],
                }
            },
            {"Bad Key": {"repo": "/srv/repo"}},
        ]
        for value in bad_projects:
            profile = json.loads(json.dumps(self.example))
            profile["projects"] = value
            with self.assertRaises(shared.ProfileValidationError, msg=repr(value)):
                shared.validate_team_profile(
                    profile, allow_runtime=False, require_blackboard=False
                )


class SanitizationTests(unittest.TestCase):
    def test_public_repo_clean_and_decoy_detected(self):
        from tools import sanitization

        self.assertEqual(sanitization.scan_root(ROOT), [])
        regex = sanitization.forbidden_regex()
        new_tokens = [
            "".join(map(chr, [88, 97, 115, 105])),
            "".join(map(chr, [88, 105, 32, 72, 97, 110])),
        ]
        for token in new_tokens:
            self.assertTrue(regex.search(token))
        self.assertIsNone(regex.search("x1han"))
        with tempfile.TemporaryDirectory(prefix="codync-sanitization-") as td:
            decoy = Path(td) / "decoy.txt"
            decoy.write_text(
                "contact @user and " + new_tokens[0] + "\n", encoding="utf-8"
            )
            findings = sanitization.scan_root(td)
            self.assertTrue(findings)
            self.assertIn("decoy.txt", findings[0])


class AuditIoTests(unittest.TestCase):
    def setUp(self):
        td = tempfile.TemporaryDirectory(prefix="codync-audit-")
        self.addCleanup(td.cleanup)
        self.base = Path(td.name)
        self.home = self.base / "home"
        self.diy = self.home / "diy"
        self.manifests = self.diy / "manifests"
        self.manifests.mkdir(parents=True)
        self.profile_path = self.diy / "team_profile.json"
        self.db_path = self.home / "codync.db"
        self.admin_id = "bot-admin-0001"
        self.lead_id = "bot-lead-0001"
        self.worker_id = "bot-worker-0001"
        self.lens_id = "bot-lens-0001"
        self.group_id = "group-example-0001"
        self.env = os.environ.copy()
        self.env["CODYNC_HOME"] = str(self.home)
        self.env["CODYNC_PORT"] = "1"
        for key in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY"):
            self.env.pop(key, None)

    def reset(self):
        if self.home.exists():
            shutil.rmtree(self.home)
        self.manifests.mkdir(parents=True)

    def write_profile(
        self, *, lead=True, blackboard=True, primary_group="group-example-0001"
    ):
        members = {
            "example-admin": {
                "name": "Example Admin",
                "title": "Team Administrator",
                "governance_role": "admin",
                "capabilities": [],
                "identity_anchor": "Maintain configuration.",
            },
            "example-worker-code": {
                "name": "Example Worker",
                "title": "Implementation Worker",
                "governance_role": "member",
                "capabilities": ["worker:code"],
                "identity_anchor": "Execute assigned work.",
            },
            "example-lens-verdict": {
                "name": "Example Lens",
                "title": "Independent Reviewer",
                "governance_role": "member",
                "capabilities": ["lens:verdict_only"],
                "identity_anchor": "Review claims independently.",
            },
        }
        if lead:
            members["example-lead"] = {
                "name": "Example Lead",
                "title": "Team Lead",
                "governance_role": "lead",
                "capabilities": [],
                "identity_anchor": "Coordinate bounded work.",
            }
        data = {
            "schema": "bpc.manage/v1",
            "organization": {"id": "example-org", "name": "Example Organization"},
            "company": {"id": "example-org", "name": "Example Organization"},
            "members": members,
        }
        if blackboard:
            data["blackboard"] = {
                "primary_group": primary_group,
                "quiet_when_human_away": True,
                "terminal_brief_max_chars": 150,
                "lenses": {
                    "example-lens-verdict": {
                        "bot": "example-lens-verdict",
                        "scope_globs": ["**"],
                        "allowed_patch_globs": [],
                        "mode": "VERDICT_ONLY",
                    }
                },
                "transport": {
                    "allow_message_bot_for_formal_deliverables": False,
                    "allow_brief_in_pair_groups": False,
                },
            }
        self.profile_path.write_text(
            json.dumps(data, indent=2) + "\n", encoding="utf-8"
        )

    def write_manifests(self, specs=None):
        if specs is None:
            specs = [
                ("admin", self.admin_id),
                ("lead", self.lead_id),
                ("worker", self.worker_id),
                ("lens", self.lens_id),
            ]
        for path in self.manifests.glob("*.json"):
            path.unlink()
        for role, target in specs:
            manifest = {
                "schema": "bpc.manage/v1",
                "id": f"example-{role}",
                "company": "example-org",
                "role": role,
                "includes": [f"builtin:templates/roles/{role}.md"],
                "deploy": {"target": target, "via": "updateBot"},
            }
            (self.manifests / f"{role}-{target}.json").write_text(
                json.dumps(manifest, indent=2) + "\n", encoding="utf-8"
            )

    def write_db(
        self,
        entries=(),
        *,
        extra_bots=(),
        schema_mode="full",
    ):
        import time

        if self.db_path.exists():
            self.db_path.unlink()
        connection = sqlite3.connect(str(self.db_path))
        try:
            connection.execute(
                "create table bots (id text primary key, deleted integer default 0, config text)"
            )
            connection.execute("create table kv (k text primary key, v text)")
            if schema_mode != "missing_entries":
                connection.execute(
                    "create table entries (seq integer primary key, bot_id text, kind text, "
                    "turn integer, created_at text, data text)"
                )
            bots = [
                (self.admin_id, 0, {"name": "Example Admin - Ops", "kind": "agent"}),
                (self.lead_id, 0, {"name": "Example Lead", "kind": "agent"}),
                (self.worker_id, 0, {"name": "Example Worker", "kind": "agent"}),
                (self.lens_id, 0, {"name": "Example Lens", "kind": "agent"}),
                (
                    self.group_id,
                    0,
                    {
                        "name": "Example Team",
                        "kind": "group",
                        "members": [
                            self.admin_id,
                            self.lead_id,
                            self.worker_id,
                            self.lens_id,
                        ],
                    },
                ),
            ]
            bots.extend(extra_bots)
            for bot_id, deleted, config in bots:
                raw_config = config if isinstance(config, str) else json.dumps(config)
                connection.execute(
                    "insert into bots (id, deleted, config) values (?, ?, ?)",
                    (bot_id, deleted, raw_config),
                )
            now = int(time.time() * 1000)
            if schema_mode != "missing_entries":
                for index, spec in enumerate(entries, 1):
                    turn = None
                    if len(spec) == 4:
                        seq, bot_id, kind, data = spec
                        created_at = now - 60_000 - index
                    elif len(spec) == 6:
                        seq, bot_id, kind, data, created_at, turn = spec
                    else:
                        seq, bot_id, kind, data, created_at = spec
                    if isinstance(created_at, int) and created_at < 10**12:
                        created_at = now - 60_000 - index
                    if turn is None:
                        turn = seq
                    if data is None:
                        raw_data = None
                    elif isinstance(data, str):
                        raw_data = data
                    else:
                        raw_data = json.dumps(data)
                    connection.execute(
                        "insert into entries (seq, bot_id, kind, turn, created_at, data) "
                        "values (?, ?, ?, ?, ?, ?)",
                        (seq, bot_id, kind, turn, str(created_at), raw_data),
                    )
            connection.commit()
        finally:
            connection.close()

    def run_audit(self, extra=None, profile_path=None, manifests_dir=None):
        env = dict(self.env)
        command = [
            sys.executable,
            str(ROOT_SCRIPT),
            "doctor",
            "--audit-io",
            "--codync-home",
            str(self.home),
            "--profile",
            str(profile_path or self.profile_path),
            "--manifests-dir",
            str(manifests_dir or self.manifests),
        ]
        if extra:
            command.extend(extra)
        return subprocess.run(
            command,
            env=env,
            capture_output=True,
            text=True,
            encoding="utf-8",
        )

    def setup_clean(self, entries=(), *, lead=True, extra_bots=()):
        self.reset()
        self.write_profile(lead=lead)
        specs = [
            ("admin", self.admin_id),
            ("worker", self.worker_id),
            ("lens", self.lens_id),
        ]
        if lead:
            specs.insert(1, ("lead", self.lead_id))
        self.write_manifests(specs)
        self.write_db(entries, extra_bots=extra_bots)

    def test_audit_io_clean_run_all_metrics_read_only(self):
        self.setup_clean(
            [
                (1, self.group_id, "agent", {"author": self.lead_id, "text": "working"}),
                (2, self.group_id, "agent", {"author": self.admin_id, "text": "(pass)"}),
                (3, self.group_id, "agent", {"author": self.lead_id, "text": "(pass)"}),
                (4, self.group_id, "agent", {"author": self.lead_id, "text": "done"}),
                (5, self.group_id, "tool", "{not json"),
            ]
        )
        before_files = sorted(
            path.relative_to(self.home).as_posix()
            for path in self.home.rglob("*")
            if path.is_file()
        )
        before_bytes = self.db_path.read_bytes()
        proc = self.run_audit()
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertIn("codync-diy doctor --audit-io (window=24h):", proc.stdout)
        for name in (
            "admin_hot_path_ratio",
            "private_admin_receipts",
            "main_chat_heavy_exec",
            "group_task_truncated_without_artifact",
            "group_bot_msg_over_byte_limit",
            "stray_bot_mentions",
        ):
            self.assertIn(f"[ok] {name}:", proc.stdout)
        self.assertIn("admin_messages=0/2 (0.0%)", proc.stdout)
        self.assertIn("codync-diy doctor --audit-io: ok (warnings=0)", proc.stdout)
        after_files = sorted(
            path.relative_to(self.home).as_posix()
            for path in self.home.rglob("*")
            if path.is_file()
        )
        self.assertEqual(before_files, after_files)
        self.assertEqual(before_bytes, self.db_path.read_bytes())

        # Spy on the single window load and metric call (no 25h lookback
        # remains after the unanswered-mention metric was replaced).
        import contextlib
        import io
        import time
        import types
        from unittest import mock

        from core import projection

        self.write_db(
            [
                (
                    1,
                    self.group_id,
                    "agent",
                    {"author": self.lead_id, "text": "x" * 2000},
                    int(time.time() * 1000) - 30 * 60 * 1000,
                ),
            ]
        )
        loaded = []
        captured = {}
        real_load = projection._host.load_window_entries
        real_metric = projection._audit_metric_stray_bot_mentions

        def spy_load(db_path, since_ms, until_ms):
            loaded.append((since_ms, until_ms))
            return real_load(db_path, since_ms, until_ms)

        def capture_metric(groups, entries, bot_rows):
            captured["entries"] = entries
            return real_metric(groups, entries, bot_rows)

        buffer = io.StringIO()
        with (
            mock.patch.object(
                projection._host, "load_window_entries", side_effect=spy_load
            ),
            mock.patch.object(
                projection,
                "_audit_metric_stray_bot_mentions",
                side_effect=capture_metric,
            ),
            contextlib.redirect_stdout(buffer),
        ):
            code = projection.command_doctor_audit_io(
                types.SimpleNamespace(hours=1),
                self.home,
                self.profile_path,
                self.manifests,
            )
        self.assertEqual(code, 0)
        self.assertEqual(len(loaded), 1)
        self.assertEqual(loaded[0][1] - loaded[0][0], 1 * 3600 * 1000)
        self.assertIn("[ok] stray_bot_mentions:", buffer.getvalue())
        self.assertEqual([entry["seq"] for entry in captured["entries"]], [1])

    def test_audit_io_admin_hot_path_warns_each_signal(self):
        cases = [
            (
                "admin_share",
                [
                    (seq, self.group_id, "agent", {"author": self.admin_id, "text": "admin"})
                    for seq in range(1, 5)
                ]
                + [
                    (seq, self.group_id, "agent", {"author": self.lead_id, "text": "lead"})
                    for seq in range(5, 12)
                ],
                "admin_messages=4/11 (36.4%)",
            ),
            (
                "mentions",
                [
                    (
                        1,
                        self.group_id,
                        "agent",
                        {"author": self.lead_id, "text": "ping @Example Admin now"},
                    ),
                    (
                        2,
                        self.group_id,
                        "agent",
                        {"author": self.lead_id, "text": "plain"},
                    ),
                    (
                        3,
                        self.group_id,
                        "agent",
                        {"author": self.worker_id, "text": "@example admin check"},
                    ),
                ],
                "admin_mentions=2/3 (66.7%)",
            ),
            (
                "admin_gt_lead",
                [
                    (seq, self.group_id, "agent", {"author": self.admin_id, "text": "a"})
                    for seq in range(1, 3)
                ]
                + [(3, self.group_id, "agent", {"author": self.lead_id, "text": "l"})]
                + [
                    (seq, self.group_id, "agent", {"author": self.worker_id, "text": "w"})
                    for seq in range(4, 14)
                ],
                "lead_messages=1",
            ),
        ]
        for label, entries, needle in cases:
            with self.subTest(signal=label):
                self.setup_clean(entries)
                proc = self.run_audit()
                self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
                self.assertIn("[WARN] admin_hot_path_ratio:", proc.stdout)
                self.assertIn(needle, proc.stdout)
                self.assertIn("warnings=1", proc.stdout)

    def test_audit_io_private_receipt_warns_with_seq(self):
        self.setup_clean(
            [
                (
                    7,
                    "thread-lane-1",
                    "tool",
                    {
                        "author": self.lead_id,
                        "title": "mcp__team__message_bot",
                        "tool": {"name": "message_bot"},
                        "input": {
                            "botId": self.admin_id,
                            "message": "secret-ledger-message",
                        },
                    },
                ),
                (
                    8,
                    "thread-lane-1",
                    "tool",
                    {
                        "author": self.lead_id,
                        "title": "mcp__team__message_bot",
                        "tool": {"name": "message_bot"},
                        "input": {"botId": self.worker_id, "message": "not admin"},
                    },
                ),
                (
                    9,
                    "thread-lane-2",
                    "tool",
                    {
                        "author": self.lead_id,
                        "title": "mcp__team__message_bot",
                        "arguments": json.dumps({"bot_id": self.admin_id}),
                    },
                ),
            ]
        )
        proc = self.run_audit()
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertIn(
            "[WARN] private_admin_receipts: count=2 seqs=7,9", proc.stdout
        )
        self.assertNotIn("secret-ledger-message", proc.stdout)

    def test_audit_io_main_chat_heavy_exec_and_write_ops(self):
        exec_entries = [
            (
                seq,
                self.group_id,
                "tool",
                {
                    "author": self.admin_id,
                    "toolKind": "execute",
                    "title": "Bash",
                    "tool": {"name": "Bash"},
                    "input": {"command": "ls -la"},
                },
            )
            for seq in range(1, 7)
        ]
        self.setup_clean(exec_entries)
        freq = self.run_audit()
        self.assertEqual(freq.returncode, 0, freq.stdout + freq.stderr)
        self.assertIn("[WARN] main_chat_heavy_exec:", freq.stdout)
        self.assertIn("exec_admin=6", freq.stdout)
        self.assertIn("write_ops=0", freq.stdout)

        write_entries = [
            (
                10,
                self.group_id,
                "tool",
                {
                    "author": self.lead_id,
                    "toolKind": "execute",
                    "title": "Bash",
                    "tool": {"name": "Bash"},
                    "input": {"command": "rm -rf build"},
                },
            ),
            (
                11,
                self.group_id,
                "tool",
                {
                    "author": self.lens_id,
                    "title": "Bash",
                    "tool": {"name": "Bash"},
                    "input": {"cmd": "echo ok 2>&1"},
                },
            ),
            (
                12,
                self.group_id,
                "tool",
                {
                    "author": self.admin_id,
                    "toolKind": "execute",
                    "title": "Bash",
                    "tool": {"name": "Bash"},
                    "input": {"command": "echo hi > secret-file.txt"},
                },
            ),
            (
                13,
                self.group_id,
                "tool",
                {
                    "author": self.worker_id,
                    "toolKind": "execute",
                    "input": {"command": "rm -rf ignored"},
                },
            ),
        ]
        self.reset()
        self.write_profile()
        self.write_manifests()
        self.write_db(write_entries)
        writes = self.run_audit()
        self.assertEqual(writes.returncode, 0, writes.stdout + writes.stderr)
        self.assertIn("[WARN] main_chat_heavy_exec:", writes.stdout)
        self.assertIn("exec_admin=1", writes.stdout)
        self.assertIn("exec_lead=1", writes.stdout)
        self.assertIn("exec_lens=1", writes.stdout)
        self.assertIn("write_ops=2", writes.stdout)
        self.assertIn("write_op_seqs=10,12", writes.stdout)
        self.assertNotIn("secret-file.txt", writes.stdout)
        self.assertNotIn("rm -rf", writes.stdout)

    def test_audit_io_group_task_truncated_artifact(self):
        entries = [
            (
                21,
                self.group_id,
                "agent",
                {
                    "author": self.worker_id,
                    "text": "Finished: task summary",
                    "groupTask": {"summary": "x" * 200 + "…"},
                },
            ),
            (
                22,
                self.group_id,
                "agent",
                {
                    "author": self.worker_id,
                    "text": "Finished: task summary",
                    "groupTask": {"summary": "y" * 201},
                },
            ),
            (
                23,
                self.group_id,
                "agent",
                {
                    "author": self.worker_id,
                    "text": "Finished: see artifacts/report.md",
                    "groupTask": {"summary": "z" * 200 + "..."},
                },
            ),
            (
                24,
                self.group_id,
                "agent",
                {
                    "author": self.worker_id,
                    "text": "Finished: all clear",
                    "groupTask": {"summary": "short summary"},
                },
            ),
        ]
        self.setup_clean(entries)
        proc = self.run_audit()
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertIn("[WARN] group_task_truncated_without_artifact:", proc.stdout)
        self.assertIn("truncated=3", proc.stdout)
        self.assertIn("truncated_without_artifact=2 seqs=21,22", proc.stdout)

        self.reset()
        self.write_profile()
        self.write_manifests()
        self.write_db([entries[2]])
        with_artifact = self.run_audit()
        self.assertEqual(with_artifact.returncode, 0, with_artifact.stdout)
        self.assertIn("[ok] group_task_truncated_without_artifact:", with_artifact.stdout)
        self.assertIn("truncated=1", with_artifact.stdout)
        self.assertIn("truncated_without_artifact=0", with_artifact.stdout)

    def test_audit_io_group_bot_msg_over_byte_limit(self):
        self.setup_clean(
            [
                (
                    31,
                    self.group_id,
                    "agent",
                    {"author": self.worker_id, "text": "a" * 1800},
                ),
                (
                    32,
                    self.group_id,
                    "agent",
                    {
                        "author": self.worker_id,
                        "text": " " * 1900 + "(pass)",
                    },
                ),
            ]
        )
        clean = self.run_audit()
        self.assertEqual(clean.returncode, 0, clean.stdout + clean.stderr)
        self.assertIn("[ok] group_bot_msg_over_byte_limit:", clean.stdout)
        self.assertIn(
            "[ok] group_bot_msg_over_byte_limit: count=0 roles=none "
            "max_bytes=1800 seqs=none",
            clean.stdout,
        )
        self.assertIn("warnings=0", clean.stdout)

        self.setup_clean(
            [
                (
                    33,
                    self.group_id,
                    "agent",
                    {"author": "bot-unmapped-0001", "text": "a" * 1801},
                ),
                (
                    34,
                    self.group_id,
                    "agent",
                    {"text": "b" * 1900},
                ),
            ]
        )
        warn = self.run_audit()
        self.assertEqual(warn.returncode, 0, warn.stdout + warn.stderr)
        self.assertIn("[WARN] group_bot_msg_over_byte_limit:", warn.stdout)
        self.assertIn(
            "[WARN] group_bot_msg_over_byte_limit: count=2 roles=other:2 "
            "max_bytes=1900 seqs=33,34",
            warn.stdout,
        )
        self.assertIn("warnings=1", warn.stdout)

    def test_audit_io_group_bot_msg_covers_all_active_groups(self):
        secret_text = "secret-second-group-text-" + "z" * 1900
        expected_max = len(secret_text.encode("utf-8"))
        self.setup_clean(
            [
                (
                    31,
                    self.group_id,
                    "agent",
                    {"author": self.worker_id, "text": "a" * 1801},
                ),
                (
                    40,
                    "group-secret-second-0001",
                    "agent",
                    {"author": "bot-secret-author-9f3a", "text": secret_text},
                ),
                (
                    41,
                    "thread-room-lane-0001",
                    "agent",
                    {"author": self.worker_id, "text": "t" * 2000},
                ),
                (
                    42,
                    "groupchat-lane-0001",
                    "agent",
                    {"author": self.worker_id, "text": "g" * 2000},
                ),
                (
                    43,
                    "thread-prefix-lane-0001",
                    "agent",
                    {"author": self.worker_id, "text": "p" * 2000},
                ),
                (
                    44,
                    "threadof-lane-0001",
                    "agent",
                    {"author": self.worker_id, "text": "o" * 2000},
                ),
                (
                    45,
                    "group-two-members-0001",
                    "agent",
                    {"author": self.worker_id, "text": "m" * 2200},
                ),
            ],
            extra_bots=[
                (
                    "group-secret-second-0001",
                    0,
                    {
                        "name": "Secret Second Team",
                        "kind": "group",
                        "members": [self.admin_id, self.lead_id, self.worker_id],
                    },
                ),
                (
                    "thread-room-lane-0001",
                    0,
                    {
                        "name": "Thread Room",
                        "kind": "group",
                        "members": [self.admin_id, self.lead_id, self.worker_id],
                    },
                ),
                (
                    "groupchat-lane-0001",
                    0,
                    {
                        "name": "Groupchat Lane",
                        "kind": "group",
                        "members": [self.admin_id, self.lead_id, self.worker_id],
                    },
                ),
                (
                    "thread-prefix-lane-0001",
                    0,
                    {
                        "name": "Thread Prefix",
                        "kind": "group",
                        "members": [self.admin_id, self.lead_id, self.worker_id],
                    },
                ),
                (
                    "threadof-lane-0001",
                    0,
                    {
                        "name": "ThreadOf Lane",
                        "kind": "group",
                        "threadOf": "bot-parent-0001",
                        "members": [self.admin_id, self.lead_id, self.worker_id],
                    },
                ),
                (
                    "group-two-members-0001",
                    0,
                    {
                        "name": "Two Member Team",
                        "kind": "group",
                        "members": [self.admin_id, self.lead_id],
                    },
                ),
            ],
        )
        proc = self.run_audit()
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertIn(
            "[WARN] group_bot_msg_over_byte_limit: count=2 "
            f"roles=other:1,worker:1 max_bytes={expected_max} seqs=31,40",
            proc.stdout,
        )
        self.assertIn("warnings=1", proc.stdout)
        output = proc.stdout + proc.stderr
        for forbidden in (
            "Secret Second Team",
            "group-secret-second-0001",
            "bot-secret-author-9f3a",
            "secret-second-group-text",
            "Thread Room",
            "Groupchat Lane",
            "Thread Prefix",
            "ThreadOf Lane",
            "Two Member Team",
            "thread-room-lane-0001",
            "groupchat-lane-0001",
            "thread-prefix-lane-0001",
            "threadof-lane-0001",
            "group-two-members-0001",
            str(self.home),
        ):
            self.assertNotIn(forbidden, output)

    def _stray_extra_bots(self):
        members = ["bot-ada", "bot-ben", "bot-third"]
        return [
            ("bot-ada", 0, {"name": "Ada", "kind": "agent"}),
            ("bot-ben", 0, {"name": "Ben", "kind": "agent"}),
            ("bot-third", 0, {"name": "Third", "kind": "agent"}),
            (
                "group-stray-0002",
                0,
                {"name": "Stray Team", "kind": "group", "members": members},
            ),
            (
                "group-stray-0004",
                0,
                {"name": "Other Team", "kind": "group", "members": members},
            ),
            (
                "thread-stray-0003",
                0,
                {
                    "name": "Stray Thread",
                    "kind": "group",
                    "members": members,
                    "threadOf": "group-stray-0002",
                },
            ),
            (
                "group-pair-0005",
                0,
                {
                    "name": "Pair",
                    "kind": "group",
                    "members": ["bot-ada", "bot-ben"],
                },
            ),
        ]

    def test_audit_io_stray_bot_mentions_detected_and_exempted(self):
        extra = self._stray_extra_bots()
        entries = [
            # Normal agent text without any group-member @ mention is ignored.
            (9, "group-stray-0002", "agent", {"author": "bot-ada", "text": "nomention here"}, 39, 4),
            # Normal final with an @ mention: stray.
            (10, "group-stray-0002", "agent", {"author": "bot-ada", "text": "ask @Ben please"}, 40, 5),
            # Same group/author/turn has a native send_message tool entry.
            (11, "group-stray-0002", "tool", {
                "author": "bot-ada",
                "title": "mcp__chat__send_message",
                "tool": {"server": "chat", "name": "send_message"},
                "input": {"to": "bot:bot-ben", "text": "hi"},
            }, 41, 6),
            (12, "group-stray-0002", "agent", {"author": "bot-ada", "text": "sent @Ben"}, 42, 6),
            # Measured 2.66.1 request relay row (separate turn) carries a valid envelope.
            (13, "group-stray-0002", "tool", {
                "author": "bot-ada",
                "title": "mcp__chat__send_message",
                "tool": {"name": "send_message"},
                "input": json.dumps({"to": "bot:bot-ben", "text": "req"}),
            }, 43, 7),
            (14, "group-stray-0002", "agent", {
                "author": "bot-ada",
                "text": "request @Ben",
                "request": {
                    "id": "req-1",
                    "from": "bot-ada",
                    "to": [{"id": "bot-ben", "state": "answered"}],
                    "state": "answered",
                },
            }, 44, 8),
            # Tool on a different turn does not exempt.
            (15, "group-stray-0002", "tool", {
                "author": "bot-ada",
                "tool": {"name": "send_message"},
            }, 45, 9),
            (16, "group-stray-0002", "agent", {"author": "bot-ada", "text": "@Ben other turn"}, 46, 10),
            # Tool from a different author does not exempt.
            (17, "group-stray-0002", "tool", {
                "author": "bot-ben",
                "tool": {"name": "send_message"},
            }, 47, 11),
            (18, "group-stray-0002", "agent", {"author": "bot-ada", "text": "@Ben author"}, 48, 11),
            # Tool in another group does not exempt.
            (19, "group-stray-0004", "tool", {
                "author": "bot-ada",
                "tool": {"name": "send_message"},
            }, 49, 12),
            (20, "group-stray-0002", "agent", {"author": "bot-ada", "text": "@Ben other group"}, 50, 12),
            # (pass) and malformed/arbitrary request envelopes do not escape detection.
            (21, "group-stray-0002", "agent", {"author": "bot-ada", "text": "(pass)"}, 51, 13),
            (22, "group-stray-0002", "agent", {"author": "bot-ada", "text": "@Ben arbitrary", "request": {"foo": 1}}, 52, 14),
            (23, "group-stray-0002", "agent", {"author": "bot-ada", "text": "@Ben bad request", "request": {"id": "", "from": 123, "to": "x"}}, 53, 15),
            # Thread lane and non-group/too-small lanes are ignored.
            (24, "thread-stray-0003", "agent", {"author": "bot-ada", "text": "@Ben thread"}, 54, 16),
            (25, "group-pair-0005", "agent", {"author": "bot-ada", "text": "@Ben pair"}, 55, 17),
        ]
        self.setup_clean(entries, extra_bots=extra)
        proc = self.run_audit()
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertIn(
            "[WARN] stray_bot_mentions: count=6 seqs=10,16,18,20,22,23",
            proc.stdout,
        )
        self.assertIn("codync-diy doctor --audit-io: ok (warnings=1)", proc.stdout)
        self.assertNotIn("bot-ada", proc.stdout)
        self.assertNotIn("Ada", proc.stdout)

    def test_audit_io_stray_bot_mentions_tool_title_name_variants(self):
        cases = [
            ("name_only", {"title": "", "tool": {"name": "send_message"}}),
            ("mcp_title", {"title": "mcp__chat__send_message", "tool": {}}),
            ("double_underscore", {"title": "chat__send_message"}),
            ("plain_title", {"title": "send_message"}),
            ("string_input", {"title": "mcp__chat__send_message", "tool": {"name": "send_message"}, "input": "{not json"}),
            ("json_input", {"title": "chat_send_message", "input": json.dumps({"to": "bot:bot-ben", "text": "x"})}),
        ]
        entries = []
        seq = 100
        for index, (_label, payload) in enumerate(cases):
            turn = 200 + index
            entries.append((seq, "group-stray-0002", "tool", {"author": "bot-ada", **payload}, 10 + seq, turn))
            seq += 1
            entries.append((seq, "group-stray-0002", "agent", {"author": "bot-ada", "text": f"@Ben variant {index}"}, 10 + seq, turn))
            seq += 1
        # A tool with an unrelated title/name must not exempt.
        entries.append((seq, "group-stray-0002", "tool", {"author": "bot-ada", "title": "mcp__chat__other", "tool": {"name": "other"}}, 999, 300))
        seq += 1
        entries.append((seq, "group-stray-0002", "agent", {"author": "bot-ada", "text": "@Ben unrelated tool"}, 1000, 300))
        self.setup_clean(entries, extra_bots=self._stray_extra_bots())
        proc = self.run_audit()
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertIn(f"[WARN] stray_bot_mentions: count=1 seqs={seq}", proc.stdout)

    def test_audit_io_stray_bot_mentions_request_envelope_and_multiple_mentions(self):
        extra = self._stray_extra_bots()
        entries = [
            # Request envelope with @ text is exempt even without a tool row.
            (30, "group-stray-0002", "agent", {
                "author": "bot-ada",
                "text": "@Ben @Ada request relay",
                "request": {
                    "id": "req-2",
                    "from": "bot-ada",
                    "to": "answered",
                    "state": "answered",
                },
            }, 60, 30),
            # Multiple mentions in one normal agent message still count one entry.
            (31, "group-stray-0002", "agent", {"author": "bot-ada", "text": "@Ben @Ada ping"}, 61, 31),
        ]
        self.setup_clean(entries, extra_bots=extra)
        proc = self.run_audit()
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertIn("[WARN] stray_bot_mentions: count=1 seqs=31", proc.stdout)

    def test_audit_io_stray_bot_mentions_seq_cap(self):
        entries = [
            (
                100 + index,
                "group-stray-0002",
                "agent",
                {"author": "bot-ada", "text": f"@Ben ping {index}"},
                1000 + index,
                index,
            )
            for index in range(25)
        ]
        self.setup_clean(entries, extra_bots=self._stray_extra_bots())
        proc = self.run_audit()
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        expected_seqs = ",".join(str(100 + index) for index in range(20))
        self.assertIn(
            f"[WARN] stray_bot_mentions: count=25 seqs={expected_seqs} +5 more",
            proc.stdout,
        )

    def test_audit_io_single_admin_skips_admin_hot_path(self):
        self.setup_clean(
            [
                (1, self.group_id, "agent", {"author": self.admin_id, "text": "hi"}),
            ],
            lead=False,
        )
        proc = self.run_audit()
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertIn(
            "[skipped] admin_hot_path_ratio: governance.mode=single_admin",
            proc.stdout,
        )
        self.assertIn("codync-diy doctor --audit-io: ok (warnings=0)", proc.stdout)

    def test_audit_io_invalid_hours(self):
        self.setup_clean()
        for hours in ("0", "721", "-1"):
            with self.subTest(hours=hours):
                proc = self.run_audit(["--hours", hours])
                self.assertEqual(proc.returncode, 2, proc.stdout + proc.stderr)
                self.assertIn("invalid --hours", proc.stderr)
                self.assertNotIn(str(self.home), proc.stdout + proc.stderr)

    def test_audit_io_prerequisite_failures_and_ambiguity(self):
        # Missing profile.
        self.reset()
        self.write_manifests()
        self.write_db()
        missing_profile = self.run_audit()
        self.assertEqual(missing_profile.returncode, 2)
        self.assertIn("[UNDECIDABLE] profile:", missing_profile.stdout)
        self.assertNotIn(str(self.home), missing_profile.stdout + missing_profile.stderr)

        # Missing manifests directory.
        self.reset()
        self.write_profile()
        self.write_db()
        self.manifests.rmdir()
        missing_manifests = self.run_audit()
        self.assertEqual(missing_manifests.returncode, 2)
        self.assertIn("[UNDECIDABLE] manifests:", missing_manifests.stdout)

        # Missing host database.
        self.reset()
        self.write_profile()
        self.write_manifests()
        missing_db = self.run_audit()
        self.assertEqual(missing_db.returncode, 2)
        self.assertIn("[UNDECIDABLE] db-schema:", missing_db.stdout)

        # Malformed schema/table is a FAIL (exit 1).
        self.reset()
        self.write_profile()
        self.write_manifests()
        self.write_db(schema_mode="missing_entries")
        bad_schema = self.run_audit()
        self.assertEqual(bad_schema.returncode, 1)
        self.assertIn("[FAIL] db-schema:", bad_schema.stdout)

        # Duplicate target with conflicting roles -> UNDECIDABLE role map.
        self.reset()
        self.write_profile()
        self.write_manifests(
            [("admin", self.admin_id), ("lead", self.lead_id), ("worker", self.admin_id)]
        )
        self.write_db()
        conflict = self.run_audit()
        self.assertEqual(conflict.returncode, 2)
        self.assertIn("[UNDECIDABLE] role-map:", conflict.stdout)

        # Multiple admin targets -> UNDECIDABLE.
        self.reset()
        self.write_profile()
        self.write_manifests(
            [
                ("admin", self.admin_id),
                ("admin", "bot-admin-0002"),
                ("lead", self.lead_id),
                ("worker", self.worker_id),
            ]
        )
        self.write_db(
            extra_bots=[
                (
                    "bot-admin-0002",
                    0,
                    {"name": "Example Admin Two", "kind": "agent"},
                )
            ]
        )
        multi_admin = self.run_audit()
        self.assertEqual(multi_admin.returncode, 2)
        self.assertIn("[UNDECIDABLE] role-map:", multi_admin.stdout)

        # mbe_with_lead missing lead manifest -> UNDECIDABLE.
        self.reset()
        self.write_profile()
        self.write_manifests([("admin", self.admin_id), ("worker", self.worker_id)])
        self.write_db()
        missing_lead = self.run_audit()
        self.assertEqual(missing_lead.returncode, 2)
        self.assertIn("[UNDECIDABLE] role-map:", missing_lead.stdout)

        # Multiple lead-containing main groups without blackboard -> UNDECIDABLE.
        self.reset()
        self.write_profile(blackboard=False)
        self.write_manifests(
            [
                ("admin", self.admin_id),
                ("lead", self.lead_id),
                ("worker", self.worker_id),
            ]
        )
        self.write_db(
            extra_bots=[
                (
                    "group-example-0002",
                    0,
                    {
                        "name": "Example Team Two",
                        "kind": "group",
                        "members": [self.admin_id, self.lead_id, self.worker_id],
                    },
                )
            ]
        )
        ambiguous = self.run_audit()
        self.assertEqual(ambiguous.returncode, 2)
        self.assertIn("[UNDECIDABLE] main-group:", ambiguous.stdout)

        # primary_group matching nothing -> UNDECIDABLE.
        self.reset()
        self.write_profile(primary_group="missing-group")
        self.write_manifests()
        self.write_db()
        missing_group = self.run_audit()
        self.assertEqual(missing_group.returncode, 2)
        self.assertIn("[UNDECIDABLE] main-group:", missing_group.stdout)

    def test_audit_io_output_has_no_private_names_or_paths(self):
        self.setup_clean(
            [
                (
                    1,
                    self.group_id,
                    "agent",
                    {
                        "author": self.admin_id,
                        "text": "secret-message-text @Example Admin",
                    },
                ),
                (
                    2,
                    self.group_id,
                    "tool",
                    {
                        "author": self.lead_id,
                        "toolKind": "execute",
                        "title": "Bash",
                        "tool": {"name": "Bash"},
                        "input": {"command": "secret-command-token > secret-file.txt"},
                    },
                ),
                (
                    3,
                    "thread-lane-1",
                    "tool",
                    {
                        "author": self.lead_id,
                        "title": "mcp__team__message_bot",
                        "tool": {"name": "message_bot"},
                        "input": {"botId": self.admin_id, "message": "secret-ledger"},
                    },
                ),
                (
                    4,
                    self.group_id,
                    "agent",
                    {
                        "author": self.worker_id,
                        "text": "Finished: secret-finished-text",
                        "groupTask": {"summary": "short"},
                    },
                ),
                (
                    5,
                    self.group_id,
                    "agent",
                    {
                        "author": "bot-unmapped-privacy-0001",
                        "text": "secret-overlong-text-" + "z" * 1900,
                    },
                ),
                (
                    6,
                    self.group_id,
                    "agent",
                    {
                        "text": "secret-unknown-author-" + "q" * 1900,
                    },
                ),
            ]
        )
        proc = self.run_audit()
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        output = proc.stdout + proc.stderr
        for forbidden in (
            "Example Admin",
            "Example Lead",
            "Example Worker",
            "Example Lens",
            "Example Team",
            self.admin_id,
            self.lead_id,
            self.worker_id,
            self.lens_id,
            self.group_id,
            "thread-lane-1",
            "secret-message-text",
            "secret-command-token",
            "secret-file.txt",
            "secret-ledger",
            "secret-finished-text",
            "secret-overlong-text",
            "secret-unknown-author",
            "bot-unmapped-privacy-0001",
            str(self.home),
            str(self.db_path),
        ):
            self.assertNotIn(forbidden, output)

    def test_audit_host_read_only_uri_and_window_helpers(self):
        from unittest import mock

        from core import host

        self.reset()
        now = 1_700_000_000_000
        self.write_db(
            [
                (1, self.group_id, "agent", {"author": self.admin_id, "text": "hi"}, now),
                (2, self.group_id, "agent", {"author": self.admin_id, "text": "hi"}, str(now)),
                (3, self.group_id, "agent", {"author": self.admin_id, "text": "hi"}, float(now)),
                (4, self.group_id, "agent", {"author": self.admin_id, "text": "hi"}, "bad-time"),
                (5, self.group_id, "tool", "{not json", now),
                (6, self.group_id, "agent", {"author": self.admin_id, "text": "old"}, now - 2000),
                (7, self.group_id, "agent", {"author": self.admin_id, "text": "new"}, now + 2000),
            ],
            extra_bots=[("thread-lane-1", 0, {"name": "Thread Lane"})],
        )
        uris = []
        statements = []
        real_connect = host.sqlite3.connect
        real_connect_ro = host.connect_ro

        def spy(database, *args, **kwargs):
            uris.append((database, kwargs.get("uri")))
            return real_connect(database, *args, **kwargs)

        class SpyConnection:
            def __init__(self, inner):
                self.inner = inner

            def execute(self, sql, params=()):
                statements.append((sql, params))
                return self.inner.execute(sql, params)

            def close(self):
                self.inner.close()

        def spy_connect_ro(db_path):
            return SpyConnection(real_connect_ro(db_path))

        with (
            mock.patch.object(host.sqlite3, "connect", side_effect=spy),
            mock.patch.object(host, "connect_ro", side_effect=spy_connect_ro),
        ):
            default_rows = {row["id"] for row in host.load_bot_rows(self.db_path)}
            all_rows = {row["id"] for row in host.load_all_bot_rows(self.db_path)}
            entries = host.load_window_entries(self.db_path, now - 1000, now + 1000)
        self.assertNotIn("thread-lane-1", default_rows)
        self.assertIn("thread-lane-1", all_rows)
        self.assertEqual(len(entries), 4)
        malformed = [entry for entry in entries if entry["seq"] == 5][0]
        self.assertTrue(malformed["malformed"])
        self.assertIsNone(malformed["data"])
        self.assertEqual(len(uris), 3)
        for database, uri in uris:
            self.assertTrue(uri)
            self.assertTrue(str(database).startswith("file:"))
            self.assertIn("mode=ro", str(database))
        entry_queries = [
            (sql, params)
            for sql, params in statements
            if "from entries" in sql.lower()
        ]
        self.assertEqual(len(entry_queries), 1)
        sql, params = entry_queries[0]
        self.assertIn(
            "where created_at >= ? and created_at <= ?", sql.lower()
        )
        self.assertEqual(params, (now - 1000, now + 1000))


class IntakeSaveTests(unittest.TestCase):
    def setUp(self):
        from datetime import datetime, timezone

        self._td = tempfile.TemporaryDirectory(prefix="codync-intake-")
        self.base = Path(self._td.name)
        self.addCleanup(self._cleanup)
        self.home = self.base / "home"
        self.home.mkdir()
        self.db_path = self.home / "codync.db"
        self.profile_path = self.home / "diy" / "team_profile.json"
        self.profile_path.parent.mkdir(parents=True)
        self.admin_id = "bot-admin-0001"
        self.lead_id = "bot-lead-0001"
        self.worker_id = "bot-worker-0001"
        self.lens_id = "bot-lens-0001"
        self.group_id = "group-example-0001"
        self.other_group_id = "group-other-0001"
        self.small_group_id = "group-small-0001"
        self.uuid_nonce = "123e4567-e89b-12d3-a456-426614174000"
        self.created_ms = int(
            datetime(2026, 1, 2, 0, 30, tzinfo=timezone.utc).timestamp() * 1000
        )
        self.write_profile()
        self.write_db()

    def _cleanup(self):
        if self.base.exists():
            for current, dirs, files in os.walk(self.base, topdown=False):
                for name in files:
                    try:
                        os.chmod(Path(current) / name, 0o666)
                    except OSError:
                        pass
                for name in dirs:
                    try:
                        os.chmod(Path(current) / name, 0o700)
                    except OSError:
                        pass
        self._td.cleanup()

    def write_profile(self, *, blackboard=True, primary_group=None):
        data = json.loads(
            (ROOT / "schemas" / "examples" / "team_profile.example.json").read_text(
                encoding="utf-8"
            )
        )
        if blackboard:
            data["blackboard"]["primary_group"] = (
                self.group_id if primary_group is None else primary_group
            )
        else:
            data.pop("blackboard", None)
        self.profile_path.write_text(
            json.dumps(data, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )

    def write_db(self, entries=(), *, extra_bots=(), deleted=()):
        if self.db_path.exists():
            self.db_path.unlink()
        connection = sqlite3.connect(str(self.db_path))
        try:
            connection.execute(
                "create table bots (id text primary key, deleted integer default 0, config text)"
            )
            connection.execute(
                "create table entries (seq integer primary key, bot_id text, kind text, "
                "turn integer, created_at text, data text)"
            )
            connection.execute("create table kv (k text primary key, v text)")
            bots = [
                (self.admin_id, 0, {"name": "Example Admin", "kind": "agent"}),
                (self.lead_id, 0, {"name": "Example Lead", "kind": "agent"}),
                (self.worker_id, 0, {"name": "Example Worker", "kind": "agent"}),
                (self.lens_id, 0, {"name": "Example Lens", "kind": "agent"}),
                (
                    self.group_id,
                    0,
                    {
                        "name": "Example Team",
                        "kind": "group",
                        "members": [
                            self.admin_id,
                            self.lead_id,
                            self.worker_id,
                            self.lens_id,
                        ],
                    },
                ),
            ]
            bots.extend(extra_bots)
            for bot_id, bot_deleted, config in bots:
                if bot_id in deleted:
                    bot_deleted = 1
                raw_config = config if isinstance(config, str) else json.dumps(config)
                connection.execute(
                    "insert into bots (id, deleted, config) values (?, ?, ?)",
                    (bot_id, bot_deleted, raw_config),
                )
            for spec in entries:
                if len(spec) == 4:
                    seq, bot_id, kind, data = spec
                    created_at = self.created_ms
                else:
                    seq, bot_id, kind, data, created_at = spec
                if data is None:
                    raw_data = None
                elif isinstance(data, str):
                    raw_data = data
                else:
                    raw_data = json.dumps(data)
                connection.execute(
                    "insert into entries (seq, bot_id, kind, turn, created_at, data) "
                    "values (?, ?, ?, ?, ?, ?)",
                    (seq, bot_id, kind, seq, created_at, raw_data),
                )
            connection.commit()
        finally:
            connection.close()

    def run_intake(self, extra, *, cwd=None, home=None):
        active_home = self.home if home is None else home
        env = os.environ.copy()
        env["CODYNC_HOME"] = str(active_home)
        env["CODYNC_PORT"] = "1"
        for key in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY"):
            env.pop(key, None)
        command = [
            sys.executable,
            str(ROOT_SCRIPT),
            "intake",
            "save",
            "--codync-home",
            str(active_home),
        ] + list(extra)
        return subprocess.run(
            command,
            env=env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            cwd=str(cwd) if cwd else None,
        )

    def expected_line(self, status, path, text, seq):
        raw = text.encode("utf-8")
        return (
            f"codync-diy intake save: status={status} "
            f"path={json.dumps(str(path), ensure_ascii=False)} "
            f"sha256={hashlib.sha256(raw).hexdigest()} "
            f"seq={seq} chars={len(text)} bytes={len(raw)}"
        )

    def framed_record(self, seq, text):
        raw = text.encode("utf-8")
        return (
            f"<!-- codync-diy intake seq={seq} bytes={len(raw)} -->\n".encode("utf-8")
            + raw
            + f"\n<!-- /codync-diy intake seq={seq} -->\n".encode("utf-8")
        )

    def expected_batch_line(self, status, path, data, seqs, chars):
        return (
            f"codync-diy intake save: status={status} "
            f"path={json.dumps(str(path), ensure_ascii=False)} "
            f"sha256={hashlib.sha256(data).hexdigest()} "
            f"seq={seqs[0]}-{seqs[-1]} "
            f"seqs={','.join(str(seq) for seq in seqs)} "
            f"entries={len(seqs)} chars={chars} bytes={len(data)}"
        )

    def test_intake_save_default_byte_exact_read_only_and_uuid_human(self):
        text = "Human review π\r\nsecond line\n"
        self.write_db(
            [
                (
                    10,
                    self.group_id,
                    "user",
                    {"clientNonce": "outreach-brief-1", "text": "tool 1"},
                ),
                (
                    11,
                    self.group_id,
                    "user",
                    {"clientNonce": "reach-1", "text": "tool 2"},
                ),
                (
                    12,
                    self.group_id,
                    "user",
                    {"clientNonce": "speak-1", "text": "tool 3"},
                ),
                (
                    13,
                    self.group_id,
                    "user",
                    {"clientNonce": "outreach-deliver-1", "text": "tool 4"},
                ),
                (14, self.group_id, "user", "{not json"),
                (15, self.group_id, "user", "[]"),
                (
                    16,
                    self.group_id,
                    "user",
                    {"clientNonce": 123, "text": "non-string nonce"},
                ),
                (
                    17,
                    self.group_id,
                    "user",
                    {"clientNonce": self.uuid_nonce, "text": text},
                ),
                (
                    18,
                    self.group_id,
                    "agent",
                    {"author": self.worker_id, "text": "agent entry"},
                ),
            ]
        )
        before_bytes = self.db_path.read_bytes()
        before_stat = self.db_path.stat()
        proc = self.run_intake([])
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertEqual(proc.stderr, "")
        expected_path = (
            Path(os.path.realpath(str(self.home)))
            / "shared"
            / "inbox"
            / "2026-01-02-17.md"
        )
        lines = proc.stdout.splitlines()
        self.assertEqual(len(lines), 1)
        self.assertEqual(
            lines[0], self.expected_line("saved", expected_path, text, 17)
        )
        self.assertEqual(expected_path.read_bytes(), text.encode("utf-8"))
        self.assertFalse(expected_path.read_bytes().endswith(b"\n\n"))
        if os.name == "posix":
            self.assertEqual(
                stat.S_IMODE(expected_path.stat().st_mode), 0o444
            )
        self.assertEqual(list(expected_path.parent.iterdir()), [expected_path])
        self.assertEqual(self.db_path.read_bytes(), before_bytes)
        self.assertEqual(self.db_path.stat().st_mtime_ns, before_stat.st_mtime_ns)

    def test_intake_save_default_skips_tool_prefixes_and_malformed(self):
        self.write_db(
            [
                (
                    5,
                    self.group_id,
                    "user",
                    {"clientNonce": self.uuid_nonce, "text": "human uuid"},
                ),
                (
                    6,
                    self.group_id,
                    "user",
                    {"clientNonce": "speak-3", "text": "newer tool"},
                ),
                (7, self.group_id, "user", "{not json"),
                (8, self.group_id, "user", "[]"),
                (
                    9,
                    self.group_id,
                    "user",
                    {"clientNonce": 123, "text": "non-string nonce"},
                ),
            ]
        )
        out = self.base / "default-tool-skip.md"
        proc = self.run_intake(["--out", str(out)])
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertEqual(out.read_bytes(), b"human uuid")
        self.assertIn("seq=5", proc.stdout)
        self.assertEqual(
            self.run_intake(["--out", str(out)]).returncode, 0
        )

    def test_intake_save_default_batch_after_completed_agent(self):
        text_one = "first human\r\nline\n"
        text_probe = "probe human"
        text_live = "live-smoke human"
        second_created = self.created_ms + 24 * 3600 * 1000
        self.write_db(
            [
                (1, self.group_id, "user", {"text": "already answered"}),
                (
                    2,
                    self.group_id,
                    "user",
                    {"clientNonce": "outreach-brief-1", "text": "tool brief"},
                ),
                (
                    3,
                    self.group_id,
                    "user",
                    {"clientNonce": "reach-1", "text": "tool reach"},
                ),
                (
                    4,
                    self.group_id,
                    "user",
                    {"clientNonce": "speak-1", "text": "tool speak"},
                ),
                (
                    5,
                    self.group_id,
                    "user",
                    {"clientNonce": "outreach-deliver-1", "text": "tool deliver"},
                ),
                (
                    6,
                    self.group_id,
                    "agent",
                    {"author": self.worker_id, "final": False, "text": "not final"},
                ),
                (
                    7,
                    self.group_id,
                    "agent",
                    {"author": self.worker_id, "text": "partial progress"},
                ),
                (
                    8,
                    self.group_id,
                    "agent",
                    {"author": self.worker_id, "final": True, "text": "completed"},
                ),
                (
                    9,
                    self.group_id,
                    "user",
                    {"clientNonce": self.uuid_nonce, "text": text_one},
                ),
                (
                    10,
                    self.group_id,
                    "user",
                    {"clientNonce": "outreach-heartbeat-1", "text": "heartbeat"},
                ),
                (
                    11,
                    self.group_id,
                    "user",
                    {"clientNonce": "outreach-stuck-1", "text": "stuck"},
                ),
                (
                    12,
                    self.group_id,
                    "user",
                    {"clientNonce": "outreach-close-1", "text": "close"},
                ),
                (13, self.group_id, "user", {"from": "host", "text": "host row"}),
                (14, self.group_id, "user", "{bad json"),
                (15, self.group_id, "user", "[]"),
                (16, self.group_id, "user", {"clientNonce": 123, "text": "bad nonce"}),
                (
                    17,
                    self.group_id,
                    "agent",
                    {"author": self.worker_id, "final": False, "text": "not final"},
                ),
                (
                    18,
                    self.group_id,
                    "agent",
                    {"author": self.worker_id, "final": True, "text": " (pass) "},
                ),
                (
                    19,
                    self.group_id,
                    "user",
                    {"clientNonce": "probe-1", "text": text_probe},
                    second_created,
                ),
                (
                    20,
                    self.group_id,
                    "user",
                    {"clientNonce": "live-smoke-1", "text": text_live},
                ),
                (
                    21,
                    self.group_id,
                    "user",
                    {"clientNonce": "probe-2", "from": "host", "text": "host probe"},
                ),
            ]
        )
        before_bytes = self.db_path.read_bytes()
        before_stat = self.db_path.stat()
        expected_entries = [
            (9, text_one),
            (19, text_probe),
            (20, text_live),
        ]
        expected_data = b"".join(
            self.framed_record(seq, text) for seq, text in expected_entries
        )
        expected_chars = sum(len(text) for _, text in expected_entries)
        expected_path = (
            Path(os.path.realpath(str(self.home)))
            / "shared"
            / "inbox"
            / "2026-01-02-9-20.md"
        )
        proc = self.run_intake([])
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertEqual(proc.stderr, "")
        self.assertEqual(
            proc.stdout.splitlines(),
            [
                self.expected_batch_line(
                    "saved", expected_path, expected_data, [9, 19, 20], expected_chars
                )
            ],
        )
        self.assertEqual(expected_path.read_bytes(), expected_data)
        self.assertIn(b"seq=9 bytes=", expected_data)
        self.assertIn(b"seq=19 bytes=", expected_data)
        self.assertIn(b"seq=20 bytes=", expected_data)
        self.assertNotIn(b"already answered", expected_data)
        self.assertNotIn(b"heartbeat", expected_data)
        self.assertNotIn(b"host row", expected_data)
        if os.name == "posix":
            self.assertEqual(stat.S_IMODE(expected_path.stat().st_mode), 0o444)
            self.assertEqual(
                stat.S_IMODE(expected_path.parent.stat().st_mode), 0o700
            )
        self.assertEqual(list(expected_path.parent.iterdir()), [expected_path])
        self.assertEqual(self.db_path.read_bytes(), before_bytes)
        self.assertEqual(self.db_path.stat().st_mtime_ns, before_stat.st_mtime_ns)

        again = self.run_intake([])
        self.assertEqual(again.returncode, 0, again.stdout + again.stderr)
        self.assertEqual(
            again.stdout.splitlines(),
            [
                self.expected_batch_line(
                    "unchanged",
                    expected_path,
                    expected_data,
                    [9, 19, 20],
                    expected_chars,
                )
            ],
        )

        if os.name == "posix":
            os.chmod(expected_path, 0o644)
        expected_path.write_bytes(b"different bytes")
        mismatch = self.run_intake([])
        self.assertEqual(mismatch.returncode, 2)
        self.assertIn("different content", mismatch.stderr)
        self.assertNotIn("Traceback", mismatch.stderr)
        self.assertEqual(expected_path.read_bytes(), b"different bytes")

    def test_intake_save_batch_boundaries_zero_candidates_and_bad_text(self):
        self.write_db(
            [
                (1, self.group_id, "user", {"text": "first human"}),
                (
                    2,
                    self.group_id,
                    "agent",
                    {"author": self.worker_id, "final": False, "text": "progress"},
                ),
                (
                    3,
                    self.group_id,
                    "agent",
                    {"author": self.worker_id, "final": True, "text": "(pass)"},
                ),
                (4, self.group_id, "user", {"text": "second human"}),
            ]
        )
        expected_data = self.framed_record(1, "first human") + self.framed_record(
            4, "second human"
        )
        expected_path = (
            Path(os.path.realpath(str(self.home)))
            / "shared"
            / "inbox"
            / "2026-01-02-1-4.md"
        )
        proc = self.run_intake([])
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertEqual(expected_path.read_bytes(), expected_data)
        self.assertIn("seq=1-4 seqs=1,4 entries=2", proc.stdout)

        shutil.rmtree(self.home / "shared")
        self.write_db(
            [
                (1, self.group_id, "user", {"text": "answered"}),
                (
                    2,
                    self.group_id,
                    "agent",
                    {"author": self.worker_id, "final": True, "text": "done"},
                ),
            ]
        )
        zero = self.run_intake([])
        self.assertEqual(zero.returncode, 2, zero.stdout + zero.stderr)
        self.assertNotIn("Traceback", zero.stderr)
        self.assertFalse((self.home / "shared").exists())

        self.write_db(
            [
                (
                    1,
                    self.group_id,
                    "agent",
                    {"author": self.worker_id, "final": True, "text": "done"},
                ),
                (2, self.group_id, "user", {"text": 7}),
            ]
        )
        bad_text = self.run_intake([])
        self.assertEqual(bad_text.returncode, 1, bad_text.stdout + bad_text.stderr)
        self.assertNotIn("Traceback", bad_text.stderr)
        self.assertFalse((self.home / "shared").exists())

        self.write_db(
            [
                (
                    1,
                    self.group_id,
                    "agent",
                    {"author": self.worker_id, "final": True, "text": "done"},
                ),
                (2, self.group_id, "user", {"text": "bad\ud800"}),
            ]
        )
        bad_utf8 = self.run_intake([])
        self.assertEqual(bad_utf8.returncode, 1, bad_utf8.stdout + bad_utf8.stderr)
        self.assertNotIn("Traceback", bad_utf8.stderr)
        self.assertFalse((self.home / "shared").exists())

    def test_intake_save_batch_out_preserves_parent_mode(self):
        text_one = "batch one"
        text_two = "batch two π"
        self.write_db(
            [
                (31, self.group_id, "user", {"text": text_one}),
                (32, self.group_id, "user", {"text": text_two}),
            ]
        )
        parent = self.base / "custom-parent"
        parent.mkdir()
        if os.name == "posix":
            os.chmod(parent, 0o750)
            before_mode = stat.S_IMODE(parent.stat().st_mode)
        target = parent / "batch.md"
        expected_data = self.framed_record(31, text_one) + self.framed_record(
            32, text_two
        )
        expected_chars = len(text_one) + len(text_two)
        proc = self.run_intake(["--out", str(target)])
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        expected_path = Path(os.path.realpath(str(parent))) / "batch.md"
        self.assertEqual(proc.stdout.splitlines(), [
            self.expected_batch_line(
                "saved", expected_path, expected_data, [31, 32], expected_chars
            )
        ])
        self.assertEqual(expected_path.read_bytes(), expected_data)
        if os.name == "posix":
            self.assertEqual(stat.S_IMODE(parent.stat().st_mode), before_mode)
            self.assertEqual(stat.S_IMODE(expected_path.stat().st_mode), 0o444)
        self.assertFalse((self.home / "shared").exists())

        empty_out = self.run_intake(["--out", ""])
        self.assertEqual(empty_out.returncode, 2)
        self.assertNotIn("Traceback", empty_out.stderr)
        self.assertFalse((self.home / "shared").exists())

    def test_intake_save_default_inbox_modes_and_refusals(self):
        text = "single inbox human"
        self.write_db([(40, self.group_id, "user", {"text": text})])
        shared = self.home / "shared"
        inbox = shared / "inbox"
        inbox.mkdir(parents=True)
        if os.name == "posix":
            os.chmod(shared, 0o755)
            os.chmod(inbox, 0o755)
        proc = self.run_intake([])
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        expected_path = inbox / "2026-01-02-40.md"
        self.assertEqual(expected_path.read_bytes(), text.encode("utf-8"))
        if os.name == "posix":
            self.assertEqual(stat.S_IMODE(inbox.stat().st_mode), 0o700)
            self.assertEqual(stat.S_IMODE(expected_path.stat().st_mode), 0o444)
        if os.name == "posix":
            os.chmod(expected_path, 0o666)
        shutil.rmtree(shared)

        outside = self.base / "outside-inbox"
        outside.mkdir()
        shared.mkdir()
        try:
            os.symlink(outside, inbox)
            symlink_available = True
        except (OSError, NotImplementedError):
            symlink_available = False
        if symlink_available:
            linked = self.run_intake([])
            self.assertEqual(linked.returncode, 2, linked.stdout + linked.stderr)
            self.assertNotIn("Traceback", linked.stderr)
            self.assertEqual(list(outside.iterdir()), [])
            inbox.unlink()
        else:
            inbox.rmdir()

        inbox.write_bytes(b"not a directory")
        file_at_inbox = self.run_intake([])
        self.assertEqual(
            file_at_inbox.returncode, 2, file_at_inbox.stdout + file_at_inbox.stderr
        )
        self.assertNotIn("Traceback", file_at_inbox.stderr)
        inbox.unlink()
        shutil.rmtree(shared)

        shared.write_bytes(b"not a directory")
        file_at_shared = self.run_intake([])
        self.assertEqual(
            file_at_shared.returncode, 2, file_at_shared.stdout + file_at_shared.stderr
        )
        self.assertNotIn("Traceback", file_at_shared.stderr)

    def test_intake_save_explicit_group_seq_and_failures(self):
        self.write_db(
            [
                (
                    40,
                    self.group_id,
                    "user",
                    {"clientNonce": "uuid", "text": "explicit hello"},
                ),
                (41, self.other_group_id, "user", {"text": "other group"}),
                (42, self.small_group_id, "user", {"text": "small group text"}),
                (43, "group-dup-0001", "user", {"text": "dup group text"}),
                (
                    44,
                    self.group_id,
                    "user",
                    {"clientNonce": "outreach-brief-x", "text": "tool nonce"},
                ),
                (
                    45,
                    self.group_id,
                    "agent",
                    {"author": self.worker_id, "text": "agent row"},
                ),
                (46, self.group_id, "tool", {"title": "tool row"}),
                (47, self.group_id, "user", "{bad json"),
                (48, self.group_id, "user", "[]"),
                (
                    49,
                    self.group_id,
                    "user",
                    {"clientNonce": 3, "text": "bad nonce type"},
                ),
                (50, self.group_id, "user", {"text": 5}),
                (51, self.group_id, "user", {"text": "bad\ud800"}),
                (
                    52,
                    self.group_id,
                    "user",
                    {"clientNonce": None, "text": "none nonce"},
                ),
                (53, self.group_id, "user", {"text": "missing nonce"}),
                (
                    54,
                    self.group_id,
                    "user",
                    {"clientNonce": "", "text": "empty nonce"},
                ),
                (
                    55,
                    self.group_id,
                    "user",
                    {"clientNonce": self.uuid_nonce, "text": "uuid nonce"},
                ),
                (
                    56,
                    self.group_id,
                    "user",
                    {"from": "host", "text": "host message"},
                ),
                (
                    57,
                    self.group_id,
                    "user",
                    {"clientNonce": "outreach-heartbeat-1", "text": "heartbeat tool"},
                ),
                (
                    58,
                    self.group_id,
                    "user",
                    {"clientNonce": "outreach-stuck-1", "text": "stuck tool"},
                ),
                (
                    59,
                    self.group_id,
                    "user",
                    {"clientNonce": "outreach-close-1", "text": "close tool"},
                ),
            ],
            extra_bots=[
                (
                    self.other_group_id,
                    0,
                    {
                        "name": "Other Team",
                        "kind": "group",
                        "members": [
                            self.admin_id,
                            self.lead_id,
                            self.worker_id,
                        ],
                    },
                ),
                (
                    self.small_group_id,
                    0,
                    {
                        "name": "Small Team",
                        "kind": "group",
                        "members": ["bot-only-0001"],
                    },
                ),
                (
                    "group-dup-0001",
                    0,
                    {
                        "name": "Duplicate Team",
                        "kind": "group",
                        "members": [self.admin_id, self.lead_id, self.worker_id],
                    },
                ),
                (
                    "group-dup-0002",
                    0,
                    {
                        "name": "Duplicate Team",
                        "kind": "group",
                        "members": [self.admin_id, self.lead_id, self.worker_id],
                    },
                ),
            ],
        )
        out = self.base / "explicit.md"
        by_id = self.run_intake(
            ["--group", self.group_id, "--seq", "40", "--out", str(out)]
        )
        self.assertEqual(by_id.returncode, 0, by_id.stdout + by_id.stderr)
        self.assertEqual(out.read_bytes(), b"explicit hello")
        by_name = self.run_intake(
            ["--group", "Example Team", "--seq", "40", "--out", str(out)]
        )
        self.assertEqual(by_name.returncode, 0, by_name.stdout + by_name.stderr)
        self.assertIn("status=unchanged", by_name.stdout)

        small_by_name = self.run_intake(
            [
                "--group",
                "Small Team",
                "--seq",
                "42",
                "--out",
                str(self.base / "small.md"),
            ]
        )
        self.assertEqual(
            small_by_name.returncode, 0, small_by_name.stdout + small_by_name.stderr
        )
        self.assertEqual((self.base / "small.md").read_bytes(), b"small group text")

        dup_by_id = self.run_intake(
            [
                "--group",
                "group-dup-0001",
                "--seq",
                "43",
                "--out",
                str(self.base / "dup.md"),
            ]
        )
        self.assertEqual(
            dup_by_id.returncode, 0, dup_by_id.stdout + dup_by_id.stderr
        )

        for seq in ("52", "53", "54", "55"):
            with self.subTest(human_nonce_seq=seq):
                target = self.base / f"human-{seq}.md"
                proc = self.run_intake(
                    [
                        "--group",
                        self.group_id,
                        "--seq",
                        seq,
                        "--out",
                        str(target),
                    ]
                )
                self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
                self.assertTrue(target.is_file())

        # Missing / ambiguous groups and invalid --seq are exit 2.
        for args in (
            ["--group", "Missing Team", "--seq", "40"],
            ["--group", "Duplicate Team", "--seq", "43"],
            ["--group", self.group_id, "--seq", "999"],
            ["--group", self.group_id, "--seq", "41"],
            ["--group", self.group_id, "--seq", "45"],
            ["--group", self.group_id, "--seq", "46"],
            ["--group", self.group_id, "--seq", "44"],
            ["--group", self.group_id, "--seq", "56"],
            ["--group", self.group_id, "--seq", "57"],
            ["--group", self.group_id, "--seq", "58"],
            ["--group", self.group_id, "--seq", "59"],
            ["--group", self.group_id, "--seq", "not-an-int"],
        ):
            with self.subTest(args=args):
                proc = self.run_intake(args)
                self.assertEqual(proc.returncode, 2, proc.stdout + proc.stderr)
                self.assertNotIn("Traceback", proc.stderr)
        # Malformed/non-string/non-UTF8 message data is exit 1.
        for seq in ("47", "48", "49", "50", "51"):
            with self.subTest(malformed_seq=seq):
                proc = self.run_intake(
                    ["--group", self.group_id, "--seq", seq]
                )
                self.assertEqual(proc.returncode, 1, proc.stdout + proc.stderr)
                self.assertNotIn("Traceback", proc.stderr)

    def test_intake_save_out_path_relative_mode_idempotent_mismatch(self):
        text = "relative output without trailing newline"
        self.write_db(
            [(60, self.group_id, "user", {"clientNonce": "uuid", "text": text})]
        )
        cwd = self.base / "cwd"
        cwd.mkdir()
        proc = self.run_intake(
            [
                "--group",
                self.group_id,
                "--seq",
                "60",
                "--out",
                "rel/out/sub/review.md",
            ],
            cwd=cwd,
        )
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        expected_path = (
            Path(os.path.realpath(str(cwd)))
            / "rel"
            / "out"
            / "sub"
            / "review.md"
        )
        self.assertEqual(
            proc.stdout.strip(),
            self.expected_line("saved", expected_path, text, 60),
        )
        self.assertEqual(expected_path.read_bytes(), text.encode("utf-8"))
        if os.name == "posix":
            self.assertEqual(
                stat.S_IMODE(expected_path.stat().st_mode), 0o444
            )

        again = self.run_intake(
            [
                "--group",
                self.group_id,
                "--seq",
                "60",
                "--out",
                "rel/out/sub/review.md",
            ],
            cwd=cwd,
        )
        self.assertEqual(again.returncode, 0, again.stdout + again.stderr)
        self.assertEqual(
            again.stdout.strip(),
            self.expected_line("unchanged", expected_path, text, 60),
        )

        if os.name == "posix":
            os.chmod(expected_path, 0o644)
            fixed = self.run_intake(
                [
                    "--group",
                    self.group_id,
                    "--seq",
                    "60",
                    "--out",
                    str(expected_path),
                ]
            )
            self.assertEqual(fixed.returncode, 0, fixed.stdout + fixed.stderr)
            self.assertIn("status=unchanged", fixed.stdout)
            self.assertEqual(
                stat.S_IMODE(expected_path.stat().st_mode), 0o444
            )

        try:
            os.chmod(expected_path, 0o644)
        except OSError:
            pass
        expected_path.write_bytes(b"different bytes")
        mismatch = self.run_intake(
            [
                "--group",
                self.group_id,
                "--seq",
                "60",
                "--out",
                str(expected_path),
            ]
        )
        self.assertEqual(mismatch.returncode, 2)
        self.assertIn("different content", mismatch.stderr)
        self.assertNotIn("Traceback", mismatch.stderr)
        self.assertEqual(expected_path.read_bytes(), b"different bytes")

    def test_intake_save_refuses_symlink_dir_and_invalid_created_at(self):
        self.write_db(
            [
                (70, self.group_id, "user", {"text": "symlink content"}),
                (
                    71,
                    self.group_id,
                    "user",
                    {"text": "bad time"},
                    "not-a-timestamp",
                ),
            ]
        )
        dir_target = self.base / "existing-dir"
        dir_target.mkdir()
        dir_proc = self.run_intake(
            [
                "--group",
                self.group_id,
                "--seq",
                "70",
                "--out",
                str(dir_target),
            ]
        )
        self.assertEqual(dir_proc.returncode, 2)
        self.assertNotIn("Traceback", dir_proc.stderr)

        bad_time = self.run_intake(["--group", self.group_id, "--seq", "71"])
        self.assertEqual(bad_time.returncode, 1, bad_time.stdout + bad_time.stderr)
        self.assertNotIn("Traceback", bad_time.stderr)

        real = self.base / "real-target.md"
        real.write_bytes(b"original")
        link = self.base / "link-target.md"
        try:
            os.symlink(real, link)
        except (OSError, NotImplementedError):
            return
        link_proc = self.run_intake(
            [
                "--group",
                self.group_id,
                "--seq",
                "70",
                "--out",
                str(link),
            ]
        )
        self.assertEqual(link_proc.returncode, 2)
        self.assertNotIn("Traceback", link_proc.stderr)
        self.assertEqual(real.read_bytes(), b"original")

    def test_intake_save_public_repo_and_profile_failures(self):
        self.write_db(
            [(80, self.group_id, "user", {"text": "repo refusal"})]
        )
        inside = ROOT / "tmp-intake-save-refusal.md"
        if inside.exists():
            inside.unlink()
        try:
            proc = self.run_intake(
                [
                    "--group",
                    self.group_id,
                    "--seq",
                    "80",
                    "--out",
                    str(inside),
                ]
            )
            self.assertEqual(proc.returncode, 2, proc.stdout + proc.stderr)
            self.assertNotIn("Traceback", proc.stderr)
            self.assertFalse(inside.exists())
        finally:
            if inside.exists():
                inside.unlink()

        inside_home = ROOT / "tmp-intake-save-home"
        proc_home = self.run_intake(
            ["--group", self.group_id, "--seq", "80"],
            home=inside_home,
        )
        self.assertEqual(proc_home.returncode, 2, proc_home.stdout + proc_home.stderr)
        self.assertNotIn("Traceback", proc_home.stderr)
        self.assertFalse(inside_home.exists())

        self.write_profile(blackboard=False)
        no_blackboard = self.run_intake([])
        self.assertEqual(no_blackboard.returncode, 2)
        self.assertNotIn("Traceback", no_blackboard.stderr)

        self.write_profile()
        data = json.loads(self.profile_path.read_text(encoding="utf-8"))
        del data["blackboard"]["primary_group"]
        self.profile_path.write_text(json.dumps(data) + "\n", encoding="utf-8")
        no_primary = self.run_intake([])
        self.assertEqual(no_primary.returncode, 2)
        self.assertNotIn("Traceback", no_primary.stderr)

        self.write_profile(primary_group="missing-primary-group")
        missing_primary = self.run_intake([])
        self.assertEqual(missing_primary.returncode, 2)
        self.assertIn("group not found", missing_primary.stderr)

        self.profile_path.unlink()
        missing_profile = self.run_intake([])
        self.assertEqual(missing_profile.returncode, 2)
        self.assertNotIn("Traceback", missing_profile.stderr)


class IntakeSyncTests(unittest.TestCase):
    def setUp(self):
        from datetime import datetime, timezone

        self._td = tempfile.TemporaryDirectory(prefix="codync-intake-sync-")
        self.base = Path(self._td.name)
        self.addCleanup(self._cleanup)
        self.home = self.base / "home"
        self.home.mkdir()
        self.db_path = self.home / "codync.db"
        self.profile_path = self.home / "diy" / "team_profile.json"
        self.profile_path.parent.mkdir(parents=True)
        self.admin_id = "bot-admin-0001"
        self.lead_id = "bot-lead-0001"
        self.worker_id = "bot-worker-0001"
        self.lens_id = "bot-lens-0001"
        self.group_id = "group-example-0001"
        self.other_group_id = "group-other-0001"
        self.created_ms = int(
            datetime(2026, 1, 2, 0, 30, tzinfo=timezone.utc).timestamp() * 1000
        )
        self.write_profile()
        self.write_db()

    def _cleanup(self):
        if self.base.exists():
            for current, dirs, files in os.walk(self.base, topdown=False):
                for name in files:
                    try:
                        os.chmod(Path(current) / name, 0o666)
                    except OSError:
                        pass
                for name in dirs:
                    try:
                        os.chmod(Path(current) / name, 0o700)
                    except OSError:
                        pass
        self._td.cleanup()

    def write_profile(self, *, blackboard=True, primary_group=None):
        data = json.loads(
            (ROOT / "schemas" / "examples" / "team_profile.example.json").read_text(
                encoding="utf-8"
            )
        )
        if blackboard:
            data["blackboard"]["primary_group"] = (
                self.group_id if primary_group is None else primary_group
            )
        else:
            data.pop("blackboard", None)
        self.profile_path.write_text(
            json.dumps(data, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )

    def write_db(self, entries=()):
        if self.db_path.exists():
            self.db_path.unlink()
        connection = sqlite3.connect(str(self.db_path))
        try:
            connection.execute(
                "create table bots (id text primary key, deleted integer default 0, config text)"
            )
            connection.execute(
                "create table entries (seq integer primary key, bot_id text, kind text, "
                "turn integer, created_at text, data text)"
            )
            connection.execute("create table kv (k text primary key, v text)")
            bots = [
                (self.admin_id, 0, {"name": "Example Admin", "kind": "agent"}),
                (self.lead_id, 0, {"name": "Example Lead", "kind": "agent"}),
                (self.worker_id, 0, {"name": "Example Worker", "kind": "agent"}),
                (self.lens_id, 0, {"name": "Example Lens", "kind": "agent"}),
                (
                    self.group_id,
                    0,
                    {
                        "name": "Example Team",
                        "kind": "group",
                        "members": [
                            self.admin_id,
                            self.lead_id,
                            self.worker_id,
                            self.lens_id,
                        ],
                    },
                ),
            ]
            for bot_id, bot_deleted, config in bots:
                connection.execute(
                    "insert into bots (id, deleted, config) values (?, ?, ?)",
                    (bot_id, bot_deleted, json.dumps(config)),
                )
            for spec in entries:
                if len(spec) == 4:
                    seq, bot_id, kind, data = spec
                    created_at = self.created_ms
                else:
                    seq, bot_id, kind, data, created_at = spec
                if data is None:
                    raw_data = None
                elif isinstance(data, str):
                    raw_data = data
                else:
                    raw_data = json.dumps(data)
                connection.execute(
                    "insert into entries (seq, bot_id, kind, turn, created_at, data) "
                    "values (?, ?, ?, ?, ?, ?)",
                    (seq, bot_id, kind, seq, created_at, raw_data),
                )
            connection.commit()
        finally:
            connection.close()

    def reset_sync_state(self):
        diy = self.home / "diy"
        for name in ("intake-state.json", "intake-sync.lock"):
            path = diy / name
            if path.exists() or path.is_symlink():
                try:
                    os.chmod(path, 0o600)
                except OSError:
                    pass
                path.unlink()
        shared = self.home / "shared"
        if shared.exists():
            for current, dirs, files in os.walk(shared, topdown=False):
                for name in files:
                    try:
                        os.chmod(Path(current) / name, 0o666)
                    except OSError:
                        pass
                for name in dirs:
                    try:
                        os.chmod(Path(current) / name, 0o700)
                    except OSError:
                        pass
            shutil.rmtree(shared)

    def home_real(self):
        return Path(os.path.realpath(str(self.home)))

    def inbox_dir(self):
        return self.home_real() / "shared" / "inbox"

    def state_path(self):
        return self.home_real() / "diy" / "intake-state.json"

    def latest_path(self):
        return self.inbox_dir() / "LATEST.json"

    def lock_path(self):
        return self.home_real() / "diy" / "intake-sync.lock"

    def read_json(self, path):
        return json.loads(path.read_text(encoding="utf-8"))

    def write_state(
        self, last_seq, *, group_id=None, updated_at="2026-01-01T00:00:00Z"
    ):
        data = {
            "version": 1,
            "group_id": self.group_id if group_id is None else group_id,
            "last_seq": last_seq,
            "updated_at": updated_at,
        }
        self.state_path().parent.mkdir(parents=True, exist_ok=True)
        self.state_path().write_bytes(
            (
                json.dumps(data, ensure_ascii=False, indent=2, sort_keys=True) + "\n"
            ).encode("utf-8")
        )
        if os.name == "posix":
            os.chmod(self.state_path(), 0o600)

    def write_latest_raw(self, payload):
        self.inbox_dir().mkdir(parents=True, exist_ok=True)
        if os.name == "posix":
            os.chmod(self.inbox_dir(), 0o700)
        if isinstance(payload, bytes):
            data = payload
        else:
            data = (
                json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True) + "\n"
            ).encode("utf-8")
        self.latest_path().write_bytes(data)
        if os.name == "posix":
            os.chmod(self.latest_path(), 0o600)

    def run_sync(self, extra=None, *, home=None):
        active_home = self.home if home is None else home
        env = os.environ.copy()
        env["CODYNC_HOME"] = str(active_home)
        env["CODYNC_PORT"] = "1"
        for key in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY"):
            env.pop(key, None)
        command = [
            sys.executable,
            str(ROOT_SCRIPT),
            "intake",
            "sync",
            "--codync-home",
            str(active_home),
        ] + list(extra or [])
        return subprocess.run(
            command,
            env=env,
            capture_output=True,
            text=True,
            encoding="utf-8",
        )

    def framed_record(self, seq, text):
        raw = text.encode("utf-8")
        return (
            f"<!-- codync-diy intake seq={seq} bytes={len(raw)} -->\n".encode("utf-8")
            + raw
            + f"\n<!-- /codync-diy intake seq={seq} -->\n".encode("utf-8")
        )

    def archive_line(self, status, path, data, seq_text):
        return (
            f"codync-diy intake sync: archive status={status} "
            f"path={json.dumps(str(path), ensure_ascii=False)} "
            f"sha256={hashlib.sha256(data).hexdigest()} "
            f"seq={seq_text} bytes={len(data)}"
        )

    def summary_line(self, scanned, archived, skipped, last_seq):
        return (
            f"codync-diy intake sync: status=ok scanned={scanned} "
            f"archived={archived} skipped={skipped} last_seq={last_seq}"
        )

    def test_intake_sync_bootstrap_backfill_exact_single_batch_and_modes(self):
        single_text = "First line\n" + "a" * 1600
        batch_one = "Batch first\n" + "b" * 800
        batch_two = "Batch second\n" + "c" * 800
        second_day_ms = self.created_ms + 24 * 3600 * 1000
        self.write_db(
            [
                (
                    1000,
                    self.group_id,
                    "user",
                    {"text": "before bootstrap " + "z" * 2000},
                ),
                (
                    1001,
                    self.group_id,
                    "agent",
                    {"author": self.worker_id, "final": True, "text": "done"},
                ),
                (45397, self.group_id, "user", {"text": single_text}),
                (
                    45398,
                    self.group_id,
                    "agent",
                    {"author": self.worker_id, "final": True, "text": "done"},
                ),
                (45400, self.group_id, "user", {"text": batch_one}),
                (
                    45401,
                    self.group_id,
                    "user",
                    {"text": batch_two},
                    second_day_ms,
                ),
                (
                    45402,
                    self.group_id,
                    "agent",
                    {"author": self.worker_id, "final": True, "text": "done"},
                ),
            ]
        )
        before_bytes = self.db_path.read_bytes()
        before_stat = self.db_path.stat()
        single_data = single_text.encode("utf-8")
        batch_data = self.framed_record(45400, batch_one) + self.framed_record(
            45401, batch_two
        )
        single_path = self.inbox_dir() / "2026-01-02-45397.md"
        batch_path = self.inbox_dir() / "2026-01-02-45400-45401.md"
        proc = self.run_sync(["--bootstrap-last-seq", "45000"])
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertEqual(proc.stderr, "")
        self.assertEqual(
            proc.stdout.splitlines(),
            [
                self.archive_line("saved", single_path, single_data, "45397"),
                self.archive_line(
                    "saved", batch_path, batch_data, "45400-45401"
                ),
                self.summary_line(5, 2, 0, 45402),
            ],
        )
        self.assertEqual(single_path.read_bytes(), single_data)
        self.assertEqual(batch_path.read_bytes(), batch_data)
        state = self.read_json(self.state_path())
        self.assertEqual(state["version"], 1)
        self.assertEqual(state["group_id"], self.group_id)
        self.assertEqual(state["last_seq"], 45402)
        self.assertTrue(state["updated_at"].endswith("Z"))
        latest = self.read_json(self.latest_path())
        self.assertEqual(latest["version"], 1)
        self.assertTrue(latest["updated_at"].endswith("Z"))
        archives = latest["archives"]
        self.assertEqual(len(archives), 2)
        self.assertEqual(
            [item["path"] for item in archives], [str(single_path), str(batch_path)]
        )
        self.assertEqual(
            archives[0],
            {
                "seq": 45397,
                "first_seq": 45397,
                "last_seq": 45397,
                "created_at": "2026-01-02T00:30:00Z",
                "bytes": len(single_data),
                "sha256": hashlib.sha256(single_data).hexdigest(),
                "path": str(single_path),
                "preview": "First line",
            },
        )
        self.assertEqual(
            archives[1],
            {
                "seq": 45400,
                "first_seq": 45400,
                "last_seq": 45401,
                "created_at": "2026-01-02T00:30:00Z",
                "bytes": len(batch_data),
                "sha256": hashlib.sha256(batch_data).hexdigest(),
                "path": str(batch_path),
                "preview": "Batch first",
            },
        )
        self.assertEqual(
            sorted(path.name for path in self.inbox_dir().iterdir()),
            ["2026-01-02-45397.md", "2026-01-02-45400-45401.md", "LATEST.json"],
        )
        if os.name == "posix":
            self.assertEqual(stat.S_IMODE(self.state_path().stat().st_mode), 0o600)
            self.assertEqual(stat.S_IMODE(self.latest_path().stat().st_mode), 0o600)
            self.assertEqual(stat.S_IMODE(self.inbox_dir().stat().st_mode), 0o700)
            self.assertEqual(stat.S_IMODE(single_path.stat().st_mode), 0o444)
            self.assertEqual(stat.S_IMODE(batch_path.stat().st_mode), 0o444)
            self.assertEqual(stat.S_IMODE(self.lock_path().stat().st_mode), 0o600)
            self.assertEqual(
                stat.S_IMODE(self.state_path().parent.stat().st_mode), 0o700
            )
        self.assertEqual(self.db_path.read_bytes(), before_bytes)
        self.assertEqual(self.db_path.stat().st_mtime_ns, before_stat.st_mtime_ns)

    def test_intake_sync_bootstrap_excludes_seed_and_includes_next_seq(self):
        text = "after seed\n" + "s" * 1600
        self.write_db(
            [
                (45396, self.group_id, "user", {"text": "seed\n" + "x" * 1600}),
                (45397, self.group_id, "user", {"text": text}),
                (
                    45398,
                    self.group_id,
                    "agent",
                    {"author": self.worker_id, "final": True, "text": "done"},
                ),
            ]
        )
        proc = self.run_sync(["--bootstrap-last-seq", "45396"])
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        path = self.inbox_dir() / "2026-01-02-45397.md"
        self.assertEqual(
            proc.stdout.splitlines(),
            [
                self.archive_line("saved", path, text.encode("utf-8"), "45397"),
                self.summary_line(2, 1, 0, 45398),
            ],
        )
        self.assertEqual(path.read_bytes(), text.encode("utf-8"))
        self.assertEqual(self.read_json(self.state_path())["last_seq"], 45398)
        self.assertEqual(
            sorted(p.name for p in self.inbox_dir().iterdir()),
            ["2026-01-02-45397.md", "LATEST.json"],
        )

    def test_intake_sync_threshold_watermarks_and_merge_followups(self):
        # 1600 raw bytes is skipped; 1601 raw bytes is archived.
        self.write_db(
            [
                (1, self.group_id, "user", {"text": "a" * 1600}),
                (
                    2,
                    self.group_id,
                    "agent",
                    {"author": self.worker_id, "final": True, "text": "done"},
                ),
            ]
        )
        proc = self.run_sync(["--bootstrap-last-seq", "0"])
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertEqual(proc.stdout.splitlines(), [self.summary_line(2, 0, 1, 2)])
        self.assertEqual(self.read_json(self.state_path())["last_seq"], 2)
        self.assertFalse((self.home / "shared").exists())

        self.reset_sync_state()
        self.write_db(
            [
                (10, self.group_id, "user", {"text": "b" * 1601}),
                (
                    11,
                    self.group_id,
                    "agent",
                    {"author": self.worker_id, "final": True, "text": "done"},
                ),
            ]
        )
        proc = self.run_sync(["--bootstrap-last-seq", "0"])
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        path = self.inbox_dir() / "2026-01-02-10.md"
        self.assertEqual(
            proc.stdout.splitlines(),
            [
                self.archive_line("saved", path, b"b" * 1601, "10"),
                self.summary_line(2, 1, 0, 11),
            ],
        )
        self.assertEqual(path.read_bytes(), b"b" * 1601)
        self.assertEqual(self.read_json(self.state_path())["last_seq"], 11)

        # Short closed batch skipped, watermark advances to completed agent.
        self.reset_sync_state()
        self.write_db(
            [
                (20, self.group_id, "user", {"text": "one"}),
                (21, self.group_id, "user", {"text": "two"}),
                (
                    22,
                    self.group_id,
                    "agent",
                    {"author": self.worker_id, "final": True, "text": "done"},
                ),
            ]
        )
        proc = self.run_sync(["--bootstrap-last-seq", "0"])
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertEqual(proc.stdout.splitlines(), [self.summary_line(3, 0, 1, 22)])
        self.assertEqual(self.read_json(self.state_path())["last_seq"], 22)

        # Trailing long open batch followed by a non-final agent is archived and
        # advances watermark to max scanned seq.
        self.reset_sync_state()
        self.write_db(
            [
                (30, self.group_id, "user", {"text": "c" * 1601}),
                (
                    31,
                    self.group_id,
                    "agent",
                    {"author": self.worker_id, "final": False, "text": "progress"},
                ),
            ]
        )
        proc = self.run_sync(["--bootstrap-last-seq", "0"])
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        path = self.inbox_dir() / "2026-01-02-30.md"
        self.assertEqual(
            proc.stdout.splitlines(),
            [
                self.archive_line("saved", path, b"c" * 1601, "30"),
                self.summary_line(2, 1, 0, 31),
            ],
        )
        self.assertEqual(self.read_json(self.state_path())["last_seq"], 31)

        # Trailing short open batch is not advanced; the next tick merges the
        # follow-up until the completed agent closes it.
        self.reset_sync_state()
        self.write_db(
            [
                (40, self.group_id, "user", {"text": "short"}),
                (
                    41,
                    self.group_id,
                    "agent",
                    {"author": self.worker_id, "final": False, "text": "progress"},
                ),
            ]
        )
        proc = self.run_sync(["--bootstrap-last-seq", "0"])
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertEqual(proc.stdout.splitlines(), [self.summary_line(2, 0, 1, 0)])
        self.assertEqual(self.read_json(self.state_path())["last_seq"], 0)
        self.assertFalse((self.home / "shared").exists())
        self.write_db(
            [
                (40, self.group_id, "user", {"text": "short"}),
                (
                    41,
                    self.group_id,
                    "agent",
                    {"author": self.worker_id, "final": False, "text": "progress"},
                ),
                (42, self.group_id, "user", {"text": "d" * 1600}),
                (
                    43,
                    self.group_id,
                    "agent",
                    {"author": self.worker_id, "final": True, "text": "done"},
                ),
            ]
        )
        proc = self.run_sync([])
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        path = self.inbox_dir() / "2026-01-02-40-42.md"
        batch_data = self.framed_record(40, "short") + self.framed_record(
            42, "d" * 1600
        )
        self.assertEqual(
            proc.stdout.splitlines(),
            [
                self.archive_line("saved", path, batch_data, "40-42"),
                self.summary_line(4, 1, 0, 43),
            ],
        )
        self.assertEqual(path.read_bytes(), batch_data)
        self.assertEqual(self.read_json(self.state_path())["last_seq"], 43)

        # Closed short batch followed by trailing short open keeps the closed
        # agent boundary as watermark.
        self.reset_sync_state()
        self.write_db(
            [
                (50, self.group_id, "user", {"text": "e" * 100}),
                (
                    51,
                    self.group_id,
                    "agent",
                    {"author": self.worker_id, "final": True, "text": "done"},
                ),
                (52, self.group_id, "user", {"text": "trailing short"}),
            ]
        )
        proc = self.run_sync(["--bootstrap-last-seq", "0"])
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertEqual(proc.stdout.splitlines(), [self.summary_line(3, 0, 2, 51)])
        self.assertEqual(self.read_json(self.state_path())["last_seq"], 51)

        # Only non-completed agent rows advance to max scanned seq.
        self.reset_sync_state()
        self.write_db(
            [
                (
                    60,
                    self.group_id,
                    "agent",
                    {"author": self.worker_id, "final": False, "text": "progress"},
                ),
                (61, self.group_id, "agent", {"author": self.worker_id, "text": "x"}),
            ]
        )
        proc = self.run_sync(["--bootstrap-last-seq", "0"])
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertEqual(proc.stdout.splitlines(), [self.summary_line(2, 0, 0, 61)])
        self.assertEqual(self.read_json(self.state_path())["last_seq"], 61)

    def test_intake_sync_filters_malformed_host_tools_and_fails_closed(self):
        self.write_db(
            [
                (70, self.group_id, "user", {"from": "host", "text": "h" * 1601}),
                (
                    71,
                    self.group_id,
                    "user",
                    {"clientNonce": "outreach-brief-1", "text": "t" * 1601},
                ),
                (72, self.group_id, "user", "{bad json"),
                (73, self.group_id, "user", "[]"),
                (74, self.group_id, "user", {"text": "human short"}),
                (75, self.group_id, "agent", "{bad json"),
                (76, self.group_id, "agent", "[]"),
                (
                    77,
                    self.group_id,
                    "agent",
                    {"author": self.worker_id, "final": True, "text": "done"},
                ),
            ]
        )
        proc = self.run_sync(["--bootstrap-last-seq", "0"])
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertEqual(proc.stdout.splitlines(), [self.summary_line(8, 0, 1, 77)])
        self.assertEqual(self.read_json(self.state_path())["last_seq"], 77)
        self.assertFalse((self.home / "shared").exists())

        self.reset_sync_state()
        self.write_db(
            [
                (80, self.group_id, "user", {"text": "f" * 1601}),
                (81, self.group_id, "user", {"text": 7}),
            ]
        )
        proc = self.run_sync(["--bootstrap-last-seq", "0"])
        self.assertEqual(proc.returncode, 1, proc.stdout + proc.stderr)
        self.assertNotIn("Traceback", proc.stderr)
        self.assertFalse(self.state_path().exists())
        self.assertFalse((self.home / "shared").exists())

        self.reset_sync_state()
        self.write_db([])
        seeded = self.run_sync(["--bootstrap-last-seq", "5"])
        self.assertEqual(seeded.returncode, 0, seeded.stdout + seeded.stderr)
        before_state = self.state_path().read_bytes()
        before_stat = self.state_path().stat()
        self.write_db(
            [
                (6, self.group_id, "user", {"text": "g" * 1601}),
                (7, self.group_id, "user", {"text": "bad\ud800"}),
            ]
        )
        proc = self.run_sync([])
        self.assertEqual(proc.returncode, 1, proc.stdout + proc.stderr)
        self.assertNotIn("Traceback", proc.stderr)
        self.assertEqual(self.state_path().read_bytes(), before_state)
        self.assertEqual(self.state_path().stat().st_mtime_ns, before_stat.st_mtime_ns)
        self.assertFalse((self.home / "shared").exists())

    def test_intake_sync_latest_merge_dedupe_sort_and_preview(self):
        preview_line = "  Preview line " + "p" * 100
        text_a = preview_line + "\nsecond line" + "q" * 1500
        batch_first = "  Batch raw line  \n" + "r" * 700
        batch_second = "s" * 900
        self.write_db(
            [
                (1, self.group_id, "user", {"text": text_a}),
                (
                    2,
                    self.group_id,
                    "agent",
                    {"author": self.worker_id, "final": True, "text": "done"},
                ),
                (3, self.group_id, "user", {"text": batch_first}),
                (4, self.group_id, "user", {"text": batch_second}),
                (
                    5,
                    self.group_id,
                    "agent",
                    {"author": self.worker_id, "final": True, "text": "done"},
                ),
            ]
        )
        proc = self.run_sync(["--bootstrap-last-seq", "0"])
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertEqual(
            proc.stdout.splitlines()[-1], self.summary_line(5, 2, 0, 5)
        )
        latest = self.read_json(self.latest_path())
        archives = latest["archives"]
        self.assertEqual(len(archives), 2)
        self.assertEqual(archives[0]["preview"], preview_line.strip()[:80])
        self.assertEqual(len(archives[0]["preview"]), 80)
        self.assertEqual(archives[1]["preview"], "Batch raw line")
        self.assertNotIn("<!--", archives[1]["preview"])
        path_a = archives[0]["path"]
        path_b = archives[1]["path"]

        fake_old = {
            "seq": 0,
            "first_seq": 0,
            "last_seq": 0,
            "created_at": "2025-12-31T00:00:00Z",
            "bytes": 10,
            "sha256": "0" * 64,
            "path": str(self.base / "old-archive.md"),
            "preview": "old",
        }
        self.write_latest_raw(
            {
                "version": 1,
                "updated_at": "2026-01-02T00:00:00Z",
                "archives": [
                    archives[1],
                    archives[0],
                    dict(archives[0]),
                    fake_old,
                ],
            }
        )
        self.write_db(
            [
                (1, self.group_id, "user", {"text": text_a}),
                (
                    2,
                    self.group_id,
                    "agent",
                    {"author": self.worker_id, "final": True, "text": "done"},
                ),
                (3, self.group_id, "user", {"text": batch_first}),
                (4, self.group_id, "user", {"text": batch_second}),
                (
                    5,
                    self.group_id,
                    "agent",
                    {"author": self.worker_id, "final": True, "text": "done"},
                ),
                (6, self.group_id, "user", {"text": "n" * 1601}),
                (
                    7,
                    self.group_id,
                    "agent",
                    {"author": self.worker_id, "final": True, "text": "done"},
                ),
            ]
        )
        proc = self.run_sync([])
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        new_path = self.inbox_dir() / "2026-01-02-6.md"
        self.assertEqual(
            proc.stdout.splitlines(),
            [
                self.archive_line("saved", new_path, b"n" * 1601, "6"),
                self.summary_line(2, 1, 0, 7),
            ],
        )
        merged = self.read_json(self.latest_path())["archives"]
        self.assertEqual(
            [item["path"] for item in merged],
            [fake_old["path"], path_a, path_b, str(new_path)],
        )
        self.assertEqual(len({item["path"] for item in merged}), len(merged))
        self.assertEqual([item["last_seq"] for item in merged], [0, 1, 4, 6])

    def test_intake_sync_latest_trims_to_newest_fifty(self):
        self.write_state(0)
        fake_items = []
        for index in range(1, 51):
            last_seq = index * 10
            fake_items.append(
                {
                    "seq": last_seq,
                    "first_seq": last_seq,
                    "last_seq": last_seq,
                    "created_at": "2026-01-01T00:00:00Z",
                    "bytes": 10,
                    "sha256": "0" * 64,
                    "path": str(self.base / f"old-{index}.md"),
                    "preview": f"old {index}",
                }
            )
        self.write_latest_raw(
            {
                "version": 1,
                "updated_at": "2026-01-01T00:00:00Z",
                "archives": fake_items,
            }
        )
        self.write_db(
            [
                (600, self.group_id, "user", {"text": "z" * 1601}),
                (
                    601,
                    self.group_id,
                    "agent",
                    {"author": self.worker_id, "final": True, "text": "done"},
                ),
            ]
        )
        proc = self.run_sync([])
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        new_path = self.inbox_dir() / "2026-01-02-600.md"
        self.assertEqual(
            proc.stdout.splitlines()[-1], self.summary_line(2, 1, 0, 601)
        )
        merged = self.read_json(self.latest_path())["archives"]
        self.assertEqual(len(merged), 50)
        self.assertEqual(merged[0]["last_seq"], 20)
        self.assertEqual(merged[-1]["path"], str(new_path))
        self.assertEqual(merged[-1]["last_seq"], 600)
        self.assertNotIn(
            str(self.base / "old-1.md"), [item["path"] for item in merged]
        )
        self.assertEqual(
            [item["last_seq"] for item in merged],
            [index * 10 for index in range(2, 51)] + [600],
        )

    def test_intake_sync_noop_preserves_bytes_and_mtimes(self):
        import time

        self.write_db(
            [
                (1, self.group_id, "user", {"text": "a" * 1601}),
                (
                    2,
                    self.group_id,
                    "agent",
                    {"author": self.worker_id, "final": True, "text": "done"},
                ),
            ]
        )
        proc = self.run_sync(["--bootstrap-last-seq", "0"])
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        archive_path = self.inbox_dir() / "2026-01-02-1.md"
        state = self.read_json(self.state_path())
        state["updated_at"] = "2000-01-01T00:00:00Z"
        self.state_path().write_bytes(
            (
                json.dumps(state, ensure_ascii=False, indent=2, sort_keys=True) + "\n"
            ).encode("utf-8")
        )
        if os.name == "posix":
            os.chmod(self.state_path(), 0o600)
        latest = self.read_json(self.latest_path())
        latest["updated_at"] = "2000-01-01T00:00:00Z"
        self.latest_path().write_bytes(
            (
                json.dumps(latest, ensure_ascii=False, indent=2, sort_keys=True) + "\n"
            ).encode("utf-8")
        )
        if os.name == "posix":
            os.chmod(self.latest_path(), 0o600)
        state_before = self.state_path().read_bytes()
        latest_before = self.latest_path().read_bytes()
        archive_before = archive_path.read_bytes()
        state_mtime = self.state_path().stat().st_mtime_ns
        latest_mtime = self.latest_path().stat().st_mtime_ns
        archive_mtime = archive_path.stat().st_mtime_ns
        time.sleep(0.02)
        again = self.run_sync([])
        self.assertEqual(again.returncode, 0, again.stdout + again.stderr)
        self.assertEqual(again.stdout.splitlines(), [self.summary_line(0, 0, 0, 2)])
        self.assertEqual(self.state_path().read_bytes(), state_before)
        self.assertEqual(self.latest_path().read_bytes(), latest_before)
        self.assertEqual(archive_path.read_bytes(), archive_before)
        self.assertEqual(self.state_path().stat().st_mtime_ns, state_mtime)
        self.assertEqual(self.latest_path().stat().st_mtime_ns, latest_mtime)
        self.assertEqual(archive_path.stat().st_mtime_ns, archive_mtime)

    def test_intake_sync_latest_not_rewritten_when_list_unchanged(self):
        self.reset_sync_state()
        self.write_db(
            [
                (1, self.group_id, "user", {"text": "a" * 1601}),
                (
                    2,
                    self.group_id,
                    "agent",
                    {"author": self.worker_id, "final": True, "text": "done"},
                ),
            ]
        )
        self.write_state(0)
        raw = b"a" * 1601
        archive_path = self.inbox_dir() / "2026-01-02-1.md"
        item = {
            "seq": 1,
            "first_seq": 1,
            "last_seq": 1,
            "created_at": "2026-01-02T00:30:00Z",
            "bytes": len(raw),
            "sha256": hashlib.sha256(raw).hexdigest(),
            "path": str(archive_path),
            "preview": "a" * 80,
        }
        self.write_latest_raw(
            {
                "version": 1,
                "updated_at": "2000-01-01T00:00:00Z",
                "archives": [item],
            }
        )
        latest_before = self.latest_path().read_bytes()
        latest_mtime = self.latest_path().stat().st_mtime_ns
        proc = self.run_sync([])
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertEqual(
            proc.stdout.splitlines(),
            [
                self.archive_line("saved", archive_path, raw, "1"),
                self.summary_line(2, 1, 0, 2),
            ],
        )
        self.assertEqual(archive_path.read_bytes(), raw)
        self.assertEqual(self.read_json(self.state_path())["last_seq"], 2)
        self.assertEqual(self.latest_path().read_bytes(), latest_before)
        self.assertEqual(self.latest_path().stat().st_mtime_ns, latest_mtime)

    def snapshot_tree(self, root):
        result = {}

        def record(path):
            info = os.lstat(str(path))
            rel = path.relative_to(root).as_posix()
            if stat.S_ISDIR(info.st_mode):
                result[rel] = ("dir", stat.S_IMODE(info.st_mode), info.st_mtime_ns)
                for child in sorted(path.iterdir()):
                    record(child)
            elif stat.S_ISLNK(info.st_mode):
                result[rel] = ("link", os.readlink(str(path)), info.st_mtime_ns)
            else:
                result[rel] = (
                    "file",
                    stat.S_IMODE(info.st_mode),
                    info.st_mtime_ns,
                    path.read_bytes(),
                )

        for child in sorted(root.iterdir()):
            record(child)
        return result

    def dry_archive_line(self, status, path, data, seq_text):
        return (
            f"codync-diy intake sync: dry-run would_archive status={status} "
            f"path={json.dumps(str(path), ensure_ascii=False)} "
            f"sha256={hashlib.sha256(data).hexdigest()} "
            f"seq={seq_text} bytes={len(data)}"
        )

    def dry_skip_line(self, seq_text, batch_bytes):
        return (
            f"codync-diy intake sync: dry-run would_skip "
            f"seq={seq_text} bytes={batch_bytes}"
        )

    def dry_summary_line(self, scanned, would_archive, skipped, last_seq):
        return (
            f"codync-diy intake sync: status=dry-run scanned={scanned} "
            f"would_archive={would_archive} skipped={skipped} last_seq={last_seq}"
        )

    def test_intake_sync_dry_run_read_only_plan(self):
        import time

        self.write_state(0)
        self.write_db(
            [
                (100, self.group_id, "user", {"text": "a" * 1601}),
                (
                    101,
                    self.group_id,
                    "agent",
                    {"author": self.worker_id, "final": True, "text": "done"},
                ),
                (102, self.group_id, "user", {"text": "short"}),
                (
                    103,
                    self.group_id,
                    "agent",
                    {"author": self.worker_id, "final": True, "text": "done"},
                ),
                (104, self.group_id, "user", {"text": "e" * 1601}),
                (
                    105,
                    self.group_id,
                    "agent",
                    {"author": self.worker_id, "final": False, "text": "progress"},
                ),
            ]
        )
        before = self.snapshot_tree(self.home)
        time.sleep(0.02)
        proc = self.run_sync(["--dry-run"])
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertEqual(proc.stderr, "")
        long_path = self.inbox_dir() / "2026-01-02-100.md"
        trailing_path = self.inbox_dir() / "2026-01-02-104.md"
        self.assertEqual(
            proc.stdout.splitlines(),
            [
                self.dry_archive_line("saved", long_path, b"a" * 1601, "100"),
                self.dry_skip_line("102", len(b"short")),
                self.dry_archive_line("saved", trailing_path, b"e" * 1601, "104"),
                self.dry_summary_line(6, 2, 1, 105),
            ],
        )
        self.assertEqual(self.snapshot_tree(self.home), before)
        self.assertFalse(self.inbox_dir().exists())
        self.assertFalse(self.lock_path().exists())

    def test_intake_sync_dry_run_bootstrap_missing_state_creates_nothing(self):
        self.write_db(
            [
                (1, self.group_id, "user", {"text": "short"}),
                (
                    2,
                    self.group_id,
                    "agent",
                    {"author": self.worker_id, "final": True, "text": "done"},
                ),
                (3, self.group_id, "user", {"text": "x" * 1601}),
            ]
        )
        before = self.snapshot_tree(self.home)
        proc = self.run_sync(["--dry-run", "--bootstrap-last-seq", "0"])
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertEqual(proc.stderr, "")
        trailing_path = self.inbox_dir() / "2026-01-02-3.md"
        self.assertEqual(
            proc.stdout.splitlines(),
            [
                self.dry_skip_line("1", len(b"short")),
                self.dry_archive_line("saved", trailing_path, b"x" * 1601, "3"),
                self.dry_summary_line(3, 1, 1, 3),
            ],
        )
        self.assertEqual(self.snapshot_tree(self.home), before)
        self.assertFalse(self.state_path().exists())
        self.assertFalse(self.lock_path().exists())
        self.assertFalse((self.home / "shared").exists())

    def test_intake_sync_dry_run_fails_closed_without_writes(self):
        self.write_db(
            [
                (1, self.group_id, "user", {"text": "a" * 1601}),
                (
                    2,
                    self.group_id,
                    "agent",
                    {"author": self.worker_id, "final": True, "text": "done"},
                ),
            ]
        )
        before = self.snapshot_tree(self.home)
        missing = self.run_sync(["--dry-run"])
        self.assertEqual(missing.returncode, 2, missing.stdout + missing.stderr)
        self.assertNotIn("Traceback", missing.stderr)
        self.assertIn("intake state not found", missing.stderr)
        self.assertEqual(self.snapshot_tree(self.home), before)

        negative = self.run_sync(["--dry-run", "--bootstrap-last-seq", "-1"])
        self.assertEqual(negative.returncode, 2, negative.stdout + negative.stderr)
        self.assertNotIn("Traceback", negative.stderr)
        self.assertEqual(self.snapshot_tree(self.home), before)

        bad_arg = self.run_sync(["--dry-run", "--bootstrap-last-seq", "abc"])
        self.assertEqual(bad_arg.returncode, 2, bad_arg.stdout + bad_arg.stderr)
        self.assertEqual(self.snapshot_tree(self.home), before)

        self.write_state(0)
        state_before = self.state_path().read_bytes()
        state_mtime = self.state_path().stat().st_mtime_ns
        conflict_bootstrap = self.run_sync(
            ["--dry-run", "--bootstrap-last-seq", "1"]
        )
        self.assertEqual(
            conflict_bootstrap.returncode, 2,
            conflict_bootstrap.stdout + conflict_bootstrap.stderr,
        )
        self.assertNotIn("Traceback", conflict_bootstrap.stderr)
        self.assertEqual(self.state_path().read_bytes(), state_before)
        self.assertEqual(self.state_path().stat().st_mtime_ns, state_mtime)
        self.assertFalse((self.home / "shared").exists())

        self.reset_sync_state()
        self.write_state(0)
        self.write_latest_raw(b"{not json")
        before = self.snapshot_tree(self.home)
        bad_latest = self.run_sync(["--dry-run"])
        self.assertEqual(bad_latest.returncode, 1, bad_latest.stdout + bad_latest.stderr)
        self.assertNotIn("Traceback", bad_latest.stderr)
        self.assertEqual(self.snapshot_tree(self.home), before)

        self.reset_sync_state()
        self.write_state(0)
        inbox = self.inbox_dir()
        inbox.mkdir(parents=True)
        target = inbox / "2026-01-02-1.md"
        target.write_bytes(b"different bytes")
        before = self.snapshot_tree(self.home)
        conflict = self.run_sync(["--dry-run"])
        self.assertEqual(conflict.returncode, 2, conflict.stdout + conflict.stderr)
        self.assertIn("different content", conflict.stderr)
        self.assertNotIn("Traceback", conflict.stderr)
        self.assertEqual(target.read_bytes(), b"different bytes")
        self.assertEqual(self.snapshot_tree(self.home), before)

        self.reset_sync_state()
        self.write_state(0)
        inbox = self.inbox_dir()
        inbox.mkdir(parents=True)
        target = inbox / "2026-01-02-1.md"
        other = self.base / "outside.md"
        other.write_bytes(b"outside")
        try:
            os.symlink(other, target)
        except (OSError, NotImplementedError):
            return
        before = self.snapshot_tree(self.home)
        linked = self.run_sync(["--dry-run"])
        self.assertEqual(linked.returncode, 2, linked.stdout + linked.stderr)
        self.assertIn("symlink", linked.stderr)
        self.assertNotIn("Traceback", linked.stderr)
        self.assertEqual(other.read_bytes(), b"outside")
        self.assertEqual(self.snapshot_tree(self.home), before)

    def test_intake_sync_preflight_errors_and_refusals(self):
        self.write_db(
            [
                (1, self.group_id, "user", {"text": "a" * 1601}),
                (
                    2,
                    self.group_id,
                    "agent",
                    {"author": self.worker_id, "final": True, "text": "done"},
                ),
            ]
        )
        # Missing state without bootstrap fails closed with no writes.
        proc = self.run_sync([])
        self.assertEqual(proc.returncode, 2, proc.stdout + proc.stderr)
        self.assertNotIn("Traceback", proc.stderr)
        self.assertFalse(self.state_path().exists())
        self.assertFalse(self.lock_path().exists())
        self.assertFalse((self.home / "shared").exists())

        # Negative bootstrap value is exit 2 with no writes.
        proc = self.run_sync(["--bootstrap-last-seq", "-1"])
        self.assertEqual(proc.returncode, 2, proc.stdout + proc.stderr)
        self.assertFalse(self.state_path().exists())
        self.assertFalse(self.lock_path().exists())
        self.assertFalse((self.home / "shared").exists())

        # Bootstrap with existing state fails closed exit 2.
        self.reset_sync_state()
        self.write_db([])
        seeded = self.run_sync(["--bootstrap-last-seq", "3"])
        self.assertEqual(seeded.returncode, 0, seeded.stdout + seeded.stderr)
        state_before = self.state_path().read_bytes()
        state_mtime = self.state_path().stat().st_mtime_ns
        proc = self.run_sync(["--bootstrap-last-seq", "4"])
        self.assertEqual(proc.returncode, 2, proc.stdout + proc.stderr)
        self.assertNotIn("Traceback", proc.stderr)
        self.assertEqual(self.state_path().read_bytes(), state_before)
        self.assertEqual(self.state_path().stat().st_mtime_ns, state_mtime)
        self.assertFalse((self.home / "shared").exists())

        # Group mismatch fails closed exit 2 without touching state.
        self.reset_sync_state()
        self.write_state(0, group_id=self.other_group_id)
        state_before = self.state_path().read_bytes()
        proc = self.run_sync([])
        self.assertEqual(proc.returncode, 2, proc.stdout + proc.stderr)
        self.assertNotIn("Traceback", proc.stderr)
        self.assertIn("group_id", proc.stderr)
        self.assertEqual(self.state_path().read_bytes(), state_before)
        self.assertFalse(self.lock_path().exists())
        self.assertFalse((self.home / "shared").exists())

        # Corrupt / unsupported state schema exits 1 with no writes.
        for raw_state in (
            b"{not json",
            b'{"version":2,"group_id":"'
            + self.group_id.encode()
            + b'","last_seq":0,"updated_at":"x"}',
            b'{"version":1,"group_id":"'
            + self.group_id.encode()
            + b'","last_seq":-1,"updated_at":"x"}',
        ):
            with self.subTest(state=raw_state[:30]):
                self.reset_sync_state()
                self.state_path().write_bytes(raw_state)
                if os.name == "posix":
                    os.chmod(self.state_path(), 0o600)
                proc = self.run_sync([])
                self.assertEqual(proc.returncode, 1, proc.stdout + proc.stderr)
                self.assertNotIn("Traceback", proc.stderr)
                self.assertEqual(self.state_path().read_bytes(), raw_state)
                self.assertFalse(self.lock_path().exists())
                self.assertFalse((self.home / "shared").exists())

        # Corrupt / unsupported LATEST.json exits 1 before archive writes.
        self.write_db(
            [
                (1, self.group_id, "user", {"text": "a" * 1601}),
                (
                    2,
                    self.group_id,
                    "agent",
                    {"author": self.worker_id, "final": True, "text": "done"},
                ),
            ]
        )
        for latest_payload in (
            b"{not json",
            b'{"version":2,"updated_at":"x","archives":[]}',
            b'{"version":1,"updated_at":"x","archives":[{"seq":1}]}',
        ):
            with self.subTest(latest=latest_payload[:30]):
                self.reset_sync_state()
                self.write_latest_raw(latest_payload)
                proc = self.run_sync(["--bootstrap-last-seq", "0"])
                self.assertEqual(proc.returncode, 1, proc.stdout + proc.stderr)
                self.assertNotIn("Traceback", proc.stderr)
                self.assertFalse(self.state_path().exists())
                self.assertEqual(self.latest_path().read_bytes(), latest_payload)
                self.assertEqual(
                    [path.name for path in self.inbox_dir().iterdir()],
                    ["LATEST.json"],
                )
                self.assertFalse(self.lock_path().exists())

        # Conflicting existing target exits 2 with no state/LATEST advance.
        self.reset_sync_state()
        inbox = self.inbox_dir()
        inbox.mkdir(parents=True)
        if os.name == "posix":
            os.chmod(inbox, 0o700)
        target = inbox / "2026-01-02-1.md"
        target.write_bytes(b"different bytes")
        if os.name == "posix":
            os.chmod(target, 0o444)
        proc = self.run_sync(["--bootstrap-last-seq", "0"])
        self.assertEqual(proc.returncode, 2, proc.stdout + proc.stderr)
        self.assertIn("different content", proc.stderr)
        self.assertNotIn("Traceback", proc.stderr)
        self.assertEqual(target.read_bytes(), b"different bytes")
        self.assertFalse(self.state_path().exists())
        self.assertFalse(self.latest_path().exists())

    def test_intake_sync_lock_exclusivity_redaction_and_no_host_api(self):
        import contextlib
        import inspect
        import io
        import urllib.request
        from unittest import mock

        from core import projection, storage
        from tools import cli

        self.reset_sync_state()
        self.write_db([])
        seeded = self.run_sync(["--bootstrap-last-seq", "0"])
        self.assertEqual(seeded.returncode, 0, seeded.stdout + seeded.stderr)
        self.assertTrue(self.lock_path().is_file())
        if os.name == "posix":
            self.assertEqual(stat.S_IMODE(self.lock_path().stat().st_mode), 0o600)
        state_before = self.state_path().read_bytes()
        with storage.file_lock(self.lock_path(), timeout=1, mode=0o600):
            with mock.patch.object(projection, "INTAKE_SYNC_LOCK_TIMEOUT", 0.05):
                out = io.StringIO()
                err = io.StringIO()
                with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                    code = cli.main(
                        [
                            "intake",
                            "sync",
                            "--codync-home",
                            str(self.home),
                            "--profile",
                            str(self.profile_path),
                        ]
                    )
            self.assertEqual(code, 2, out.getvalue() + err.getvalue())
            self.assertIn("lock", err.getvalue().lower())
            self.assertNotIn("Traceback", out.getvalue() + err.getvalue())
            self.assertNotIn(str(self.home), out.getvalue() + err.getvalue())
        self.assertEqual(self.state_path().read_bytes(), state_before)

        out = io.StringIO()
        err = io.StringIO()
        with mock.patch.object(
            projection._host, "host_api", side_effect=AssertionError("host API called")
        ), mock.patch.object(
            urllib.request, "urlopen", side_effect=AssertionError("HTTP called")
        ):
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                code = cli.main(
                    [
                        "intake",
                        "sync",
                        "--codync-home",
                        str(self.home),
                        "--profile",
                        str(self.profile_path),
                    ]
                )
        self.assertEqual(code, 0, out.getvalue() + err.getvalue())
        self.assertEqual(
            out.getvalue().splitlines(), [self.summary_line(0, 0, 0, 0)]
        )
        for fn in (
            projection.command_intake_sync,
            projection._intake_sync_run_locked,
            projection._intake_sync_publish_batch,
        ):
            source = inspect.getsource(fn)
            self.assertNotIn("host_api", source)
            self.assertNotIn("urllib", source)

    def test_intake_sync_cli_help_and_systemd_templates(self):
        help_proc = self.run_sync(["--help"])
        self.assertEqual(help_proc.returncode, 0, help_proc.stderr)
        self.assertIn("--bootstrap-last-seq", help_proc.stdout)
        self.assertIn("--codync-home", help_proc.stdout)
        self.assertIn("--profile", help_proc.stdout)
        self.assertIn("--dry-run", help_proc.stdout)
        version_command = (
            [sys.executable, str(ROOT_CLI), "--version"]
            if os.name == "nt"
            else [str(ROOT_CLI), "--version"]
        )
        version = subprocess.run(
            version_command,
            capture_output=True,
            text=True,
            encoding="utf-8",
        )
        self.assertEqual(version.returncode, 0)
        self.assertEqual(version.stdout.strip(), "codync-diy 0.8.0")


        service = ROOT / "ops" / "systemd" / "codync-diy-intake.service"
        timer = ROOT / "ops" / "systemd" / "codync-diy-intake.timer"
        self.assertTrue(service.is_file())
        self.assertTrue(timer.is_file())
        service_text = service.read_bytes()
        timer_text = timer.read_bytes()
        for data in (service_text, timer_text):
            self.assertFalse(data.startswith(b"\xef\xbb\xbf"))
            self.assertNotIn(b"\r", data)
        service_str = service_text.decode("utf-8")
        timer_str = timer_text.decode("utf-8")
        self.assertIn("Type=oneshot", service_str)
        self.assertIn("WorkingDirectory=%h/codync-diy", service_str)
        self.assertIn(
            "ExecStart=%h/codync-diy/codync-diy intake sync "
            "--codync-home %h/.codync --profile %h/.codync/diy/team_profile.json",
            service_str,
        )
        for forbidden in ("http://", "https://", "19222", "curl", "host_api"):
            self.assertNotIn(forbidden, service_str)
        for line in (
            "OnBootSec=30s",
            "OnUnitActiveSec=20s",
            "AccuracySec=5s",
            "WantedBy=timers.target",
        ):
            self.assertIn(line, timer_str)
