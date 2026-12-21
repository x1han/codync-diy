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
BACKUP_RE = re.compile(r"\.bak\.\d{8}T\d{6}Z$")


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
        ["bash", str(INSTALLER)] + args,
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
            ["outreach", "blackboard", "bpc.manage"],
        )
        outreach = data["modules"][0]
        self.assertEqual(outreach["path"], "extensions/outreach")
        self.assertEqual(outreach["version"], "1.0.0")
        self.assertEqual(outreach["layer"], "L4/L5 transport")
        self.assertEqual(outreach["entry"], "extensions/outreach")
        self.assertIs(outreach["frozen"], True)
        self.assertEqual(outreach["tested_hosts"], ["codync-host 2.64.3"])
        self.assertIsInstance(outreach["verify"], list)
        self.assertTrue(outreach["verify"])

        blackboard = data["modules"][1]
        self.assertEqual(blackboard["path"], "extensions/blackboard")
        self.assertEqual(blackboard["version"], "0.5.0")
        self.assertEqual(blackboard["layer"], "L7 collaboration protocol")
        self.assertEqual(blackboard["entry"], "extensions/blackboard/core")
        self.assertIs(blackboard["frozen"], False)
        self.assertEqual(blackboard["tested_hosts"], ["codync-host 2.64.3"])
        self.assertIsInstance(blackboard["verify"], list)
        self.assertTrue(blackboard["verify"])

        bpc_manage = data["modules"][2]
        self.assertEqual(bpc_manage["path"], "extensions/bpc.manage")
        self.assertEqual(bpc_manage["version"], "0.5.0")
        self.assertEqual(bpc_manage["layer"], "L2 instruction compiler")
        self.assertEqual(bpc_manage["entry"], "extensions/bpc.manage/scripts")
        self.assertIs(bpc_manage["frozen"], False)
        self.assertEqual(bpc_manage["tested_hosts"], ["codync-host 2.64.3"])
        self.assertIsInstance(bpc_manage["verify"], list)
        self.assertTrue(bpc_manage["verify"])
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
        self.assertEqual(root["version"], "0.5.5")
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
            (item for item in data["tested"] if item.get("version") == "2.64.3"),
            None,
        )
        self.assertIsNotNone(entry)
        self.assertEqual(entry["status"], "tested")
        self.assertEqual(entry["verified_at"], "2026-12-18")
        self.assertIn("Linux + systemd --user", entry["notes"])
        self.assertIn("isolated test group", entry["notes"])
        self.assertIn("Claude Code backend", entry["notes"])
        self.assertIn("Linux + systemd --user", data["supported_runtime"])
        self.assertIn("Python 3", data["supported_runtime"])
        self.assertIn("does not enforce", data["installer_behavior"])
        self.assertIn("preflight", data["installer_behavior"])
        self.assertIn("No submodules are required", data["installer_behavior"])
        self.assertIsInstance(data["modules"], dict)
        outreach = data["modules"]["outreach"]
        self.assertEqual(outreach["version"], "1.0.0")
        self.assertEqual(outreach["path"], "extensions/outreach")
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
        self.assertEqual(bpc_manage["version"], "0.5.0")
        self.assertEqual(bpc_manage["path"], "extensions/bpc.manage")
        self.assertNotIn("pinned_tag", bpc_manage)
        self.assertNotIn("pinned_commit", bpc_manage)
        self.assertIsInstance(bpc_manage["requirements"], list)
        self.assertTrue(bpc_manage["requirements"])
        self.assertIn("rollback", " ".join(bpc_manage["requirements"]))
        self.assertIn("on_demand", " ".join(bpc_manage["requirements"]))
        root = data["root"]
        self.assertEqual(root["version"], "0.5.5")
        self.assertEqual(root["entry"], "codync-diy")
        self.assertEqual(root["module"], "ops/codync-diy.py")
        self.assertIsInstance(root["requirements"], list)
        self.assertTrue(root["requirements"])

    def test_registry_and_compatibility_agree(self):
        registry = json.loads(REGISTRY.read_text(encoding="utf-8"))
        compat = json.loads(COMPAT.read_text(encoding="utf-8"))
        tested_versions = [item["version"] for item in compat["tested"]]
        expected_hosts = ["codync-host %s" % v for v in tested_versions]
        self.assertEqual(
            set(compat["modules"]), {item["id"] for item in registry["modules"]}
        )
        for module in registry["modules"]:
            module_id = module["id"]
            self.assertEqual(
                compat["modules"][module_id]["version"], module["version"]
            )
            self.assertEqual(compat["modules"][module_id]["path"], module["path"])
            self.assertEqual(module["tested_hosts"], expected_hosts)
        self.assertEqual(compat["root"]["version"], registry["root"]["version"])
        self.assertEqual(compat["root"]["entry"], registry["root"]["entry"])
        self.assertEqual(compat["root"]["module"], registry["root"]["module"])

    def test_extension_paths_exist(self):
        self.assertTrue(OUTREACH_DIR.is_dir())
        self.assertTrue(BLACKBOARD_DIR.is_dir())
        self.assertTrue(BPC_MANAGE_DIR.is_dir())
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
        for extension in (OUTREACH_DIR, BLACKBOARD_DIR, BPC_MANAGE_DIR):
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

    def test_bash_syntax_and_help(self):
        syntax = subprocess.run(
            ["bash", "-n", str(INSTALLER)],
            capture_output=True,
            text=True,
            encoding="utf-8",
        )
        self.assertEqual(syntax.returncode, 0, syntax.stderr)
        help_result = subprocess.run(
            ["bash", str(INSTALLER), "--help"],
            capture_output=True,
            text=True,
            encoding="utf-8",
        )
        self.assertEqual(help_result.returncode, 0, help_result.stderr)
        for token in (
            "--allow-downgrade",
            "--claude-project",
            "--skip-outreach",
            "--help",
        ):
            self.assertIn(token, help_result.stdout)

    def test_skip_outreach_discovers_workspaces_and_explicit(self):
        bot_a = self.cody_home / "bots" / "a" / "workspace"
        bot_b = self.cody_home / "bots" / "b" / "workspace"
        not_workspace = self.cody_home / "bots" / "c" / "workspace"
        explicit = self.base / "explicit" / "project"
        for path in (bot_a, bot_b, explicit):
            path.mkdir(parents=True)
        not_workspace.parent.mkdir(parents=True)
        not_workspace.write_text("not a directory", encoding="utf-8")

        result = run_installer(
            self.fake_home,
            self.cody_home,
            ["--skip-outreach", "--claude-project", str(explicit) + "/"],
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("compatibility matrix", result.stdout)
        self.assertIn("Skipping outreach extension installer", result.stdout)
        self.assertIn("Summary", result.stdout)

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
            self.assertEqual(entry["args"], [server])
            self.assertEqual(entry["env"], {})

        # A rerun remains a no-op.
        rerun = run_installer(
            self.fake_home,
            self.cody_home,
            ["--skip-outreach", "--claude-project", str(explicit) + "/"],
        )
        self.assertEqual(rerun.returncode, 0, rerun.stderr)
        self.assertIn("unchanged", rerun.stdout)

    def test_skip_outreach_no_projects_warns_and_succeeds(self):
        result = run_installer(
            self.fake_home, self.cody_home, ["--skip-outreach"]
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("warning: no Claude Code project directories", result.stderr)
        self.assertFalse((self.fake_home / ".claude.json").exists())

    def test_missing_outreach_installer_fails_without_skip(self):
        # Simulate a checkout missing extensions/outreach in a temporary
        # copy; never invoke the real outreach installer.
        temp_root = self.base / "repo-copy"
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
        env = os.environ.copy()
        env["HOME"] = str(self.fake_home)
        env["CODYNC_HOME"] = str(self.cody_home)
        env["PYTHON"] = sys.executable
        missing = subprocess.run(
            ["bash", str(temp_root / "install-codync-diy.sh")],
            env=env,
            capture_output=True,
            text=True,
            encoding="utf-8",
        )
        self.assertNotEqual(missing.returncode, 0)
        self.assertIn("missing outreach extension installer", missing.stderr)
        self.assertIn("git checkout -- extensions/outreach", missing.stderr)
        self.assertNotIn("git submodule", missing.stderr)

    def test_allow_downgrade_forwarded_and_failure_propagates(self):
        temp_root = self.base / "repo-fake-outreach"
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
        fake_install = (
            temp_root
            / "extensions"
            / "outreach"
            / "ops"
            / "install-codync-outreach-mcp.sh"
        )
        fake_install.parent.mkdir(parents=True)
        log_file = self.base / "installer-args.txt"
        fake_install.write_text(
            "#!/usr/bin/env bash\n"
            'printf "%s\\n" "$@" > "%s"\n' % ("%s", log_file.as_posix()),
            encoding="utf-8",
        )
        bot = self.cody_home / "bots" / "a" / "workspace"
        bot.mkdir(parents=True)

        env = os.environ.copy()
        env["HOME"] = str(self.fake_home)
        env["CODYNC_HOME"] = str(self.cody_home)
        env["CODYNC_PORT"] = "19222"
        env["PYTHON"] = sys.executable

        ok = subprocess.run(
            [
                "bash",
                str(temp_root / "install-codync-diy.sh"),
                "--allow-downgrade",
            ],
            env=env,
            capture_output=True,
            text=True,
            encoding="utf-8",
        )
        self.assertEqual(ok.returncode, 0, ok.stderr)
        self.assertEqual(
            log_file.read_text(encoding="utf-8").splitlines(), ["--allow-downgrade"]
        )
        self.assertTrue((self.fake_home / ".claude.json").exists())

        # Failure from the outreach installer propagates as nonzero.
        fake_install.write_text("#!/usr/bin/env bash\nexit 7\n", encoding="utf-8")
        failed = subprocess.run(
            ["bash", str(temp_root / "install-codync-diy.sh")],
            env=env,
            capture_output=True,
            text=True,
            encoding="utf-8",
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
        self.assertEqual(version.stdout.strip(), "codync-diy 0.5.5")
        help_proc = self.run_cli(["--help"])
        self.assertEqual(help_proc.returncode, 0)
        for verb in ("init", "doctor", "sync", "check", "status", "run", "rollback", "gc"):
            self.assertIn(verb, help_proc.stdout)
        bad = self.run_cli(["unknown-command"])
        self.assertEqual(bad.returncode, 2)
        no_cmd = self.run_cli([])
        self.assertEqual(no_cmd.returncode, 2)

    def test_sync_projects_three_surfaces_backs_up_outreach_and_installs_on_demand(self):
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

        proc = self.run_cli(self.sync_args())
        self.assertEqual(proc.returncode, 0, proc.stderr)

        data = json.loads(policy_path.read_text(encoding="utf-8"))
        self.assertEqual(data["defaults"]["briefing_mode"], "cooldown")
        self.assertEqual(data["defaults"]["allow_cross_group_reach"], True)
        self.assertEqual(data["defaults"]["brief_quota_without_boss"], 5)
        self.assertEqual(data["defaults"]["strict_workorder"], True)
        self.assertEqual(data["defaults"]["custom_default"], "keep-me")
        self.assertEqual(data["groups"], old_policy["groups"])
        self.assertEqual(data["custom_top"], {"unchanged": True})
        backups = list(policy_path.parent.glob("group_policy.json.bak.*"))
        self.assertEqual(len(backups), 1)
        self.assertEqual(backups[0].read_bytes(), old_bytes)
        self.assertIn(f"backup={backups[0].name}", proc.stdout)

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
        self.assertEqual(state["outreach"]["previous_file_sha256"], hashlib.sha256(old_bytes).hexdigest())
        self.assertEqual(state["outreach"]["file_sha256"], sha256_file(policy_path))
        self.assertEqual(state["outreach"]["backup"], backups[0].name)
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
        self.assertEqual(
            len(list(policy_path.parent.glob("group_policy.json.bak.*"))), 1
        )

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
        self.assertIn("[ok] profile:", ok.stdout)
        self.assertIn("[ok] outreach-hash:", ok.stdout)
        self.assertIn("[ok] blackboard-hash:", ok.stdout)
        self.assertIn("[ok] bpc.manage:example-worker.json:", ok.stdout)
        self.assertIn("[ok] check-live:example-worker.json:", ok.stdout)
        self.assertIn("[ok] outreach-preflight:", ok.stdout)
        self.assert_no_leak(ok.stdout + ok.stderr)

        policy_path = self.home / "outreach" / "group_policy.json"
        good_policy = policy_path.read_bytes()
        data = json.loads(good_policy.decode("utf-8"))
        data["defaults"]["strict_workorder"] = False
        policy_path.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
        drift = self.run_cli(self.check_args(), extra_env={"CODYNC_PORT": str(mock.port)})
        self.assertEqual(drift.returncode, 1, drift.stdout + drift.stderr)
        self.assertIn("[FAIL] outreach-hash:", drift.stdout)
        self.assertIn("codync-diy check: failed", drift.stdout)
        self.assert_no_leak(drift.stdout + drift.stderr)
        policy_path.write_bytes(good_policy)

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

        fail_mock = MockHostServer(self.db_path, fail_preflight=True)
        self.addCleanup(fail_mock.close)
        preflight_fail = self.run_cli(
            self.check_args(),
            extra_env={"CODYNC_PORT": str(fail_mock.port)},
        )
        self.assertEqual(preflight_fail.returncode, 1)
        self.assertIn("[FAIL] outreach-preflight:", preflight_fail.stdout)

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
                + 'if [ "$2" = "is-active" ]; then echo active; exit 0; fi' + chr(10)
                + "exit 1" + chr(10),
                encoding="utf-8",
            )
            os.chmod(script, 0o755)
            extra["PATH"] = str(bin_dir) + os.pathsep + self.env.get("PATH", "")
        return extra

    def test_doctor_ok_and_untracked_vs_drift(self):
        mock = MockHostServer(self.db_path)
        self.addCleanup(mock.close)
        extra = {"CODYNC_PORT": str(mock.port)}
        extra.update(self._fake_systemctl_env())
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
            "outreach-hash",
            "blackboard-hash",
            "manifest-hash:example-worker.json",
            "bpc.manage:example-worker.json",
            "on_demand:example-worker.json",
            "compiled-hash:example-worker.json",
            "timer",
        ):
            self.assertIn(f"[ok] {name}:", ok.stdout)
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

    def test_lifecycle_init_status_run_gc_and_rollback(self):
        new_home = self.base / "init-home"
        init = self.run_cli(["init", "--codync-home", str(new_home)])
        self.assertEqual(init.returncode, 0, init.stderr)
        self.assertIn("created_profile=yes", init.stdout)
        profile = new_home / "diy" / "team_profile.json"
        self.assertTrue(profile.is_file())
        self.assertTrue((new_home / "diy" / "manifests").is_dir())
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
        self.assertIn("outreach=", status.stdout)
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
        policy_path.write_text(
            json.dumps(
                {"version": 1, "defaults": {"strict_workorder": False}, "groups": {}},
                indent=2,
            )
            + "\n",
            encoding="utf-8",
        )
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
        self.assertEqual(writes, [policy_path, blackboard_path, state_path])

    def test_sync_failure_after_outreach_write_then_rerun_recovers(self):
        import io
        from contextlib import redirect_stderr, redirect_stdout
        from unittest import mock
        from core import projection
        from tools import cli

        policy_path = self.home / "outreach" / "group_policy.json"
        policy_path.parent.mkdir(parents=True)
        old_policy = (
            json.dumps(
                {"version": 1, "defaults": {"strict_workorder": False}, "groups": {}},
                indent=2,
            )
            + "\n"
        ).encode("utf-8")
        policy_path.write_bytes(old_policy)
        first = self.run_cli(self.sync_args())
        self.assertEqual(first.returncode, 0, first.stderr)
        state_path = self.home / "diy" / "projections.json"
        blackboard_path = self.home / "blackboard" / "team_bindings.json"
        state_path.unlink()
        blackboard_path.unlink()
        policy_path.write_bytes(old_policy)
        for backup in policy_path.parent.glob("group_policy.json.bak.*"):
            backup.unlink()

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
        self.assertIn(policy_path, written)
        self.assertIn(blackboard_path, written)
        self.assertFalse(state_path.exists())
        backups = list(policy_path.parent.glob("group_policy.json.bak.*"))
        self.assertEqual(len(backups), 1)

        rerun = self.run_cli(self.sync_args())
        self.assertEqual(rerun.returncode, 0, rerun.stderr)
        self.assertIn("changed=no", rerun.stdout)
        state = json.loads(state_path.read_text(encoding="utf-8"))
        self.assertEqual(state["outreach"]["file_sha256"], sha256_file(policy_path))
        self.assertIsNone(state["outreach"]["backup"])
        self.assertEqual(
            state["blackboard"]["file_sha256"], sha256_file(blackboard_path)
        )
        self.assertEqual(
            len(list(policy_path.parent.glob("group_policy.json.bak.*"))), 1
        )
        again = self.run_cli(self.sync_args())
        self.assertEqual(again.returncode, 0, again.stderr)
        self.assertIn("changed=no", again.stdout)
        self.assertEqual(
            len(list(policy_path.parent.glob("group_policy.json.bak.*"))), 1
        )

    def test_blackboard_require_skip_and_v050_state_compatibility(self):
        mock = MockHostServer(self.db_path)
        self.addCleanup(mock.close)
        extra = {"CODYNC_PORT": str(mock.port)}
        extra.update(self._fake_systemctl_env())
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


# --- shared core modules (v0.5.5) ------------------------------------------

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

    def test_pyproject_and_version_metadata(self):
        import tomllib

        data = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
        self.assertEqual(data["project"]["name"], "codync-diy")
        self.assertEqual(data["project"]["version"], "0.5.5")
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

        self.assertEqual(projection.VERSION, "0.5.5")
        self.assertEqual(cli.VERSION, "0.5.5")
