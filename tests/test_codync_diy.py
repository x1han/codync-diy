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
import time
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
        self.assertEqual(blackboard["version"], "0.2.0")
        self.assertEqual(blackboard["layer"], "L7 collaboration protocol")
        self.assertEqual(blackboard["entry"], "extensions/blackboard/core")
        self.assertIs(blackboard["frozen"], False)
        self.assertEqual(blackboard["tested_hosts"], ["codync-host 2.64.3"])
        self.assertIsInstance(blackboard["verify"], list)
        self.assertTrue(blackboard["verify"])

        bpc_manage = data["modules"][2]
        self.assertEqual(bpc_manage["path"], "extensions/bpc.manage")
        self.assertEqual(bpc_manage["version"], "0.2.0")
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
        self.assertEqual(root["version"], "0.3.0")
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
        self.assertEqual(blackboard["version"], "0.2.0")
        self.assertEqual(blackboard["path"], "extensions/blackboard")
        self.assertNotIn("pinned_tag", blackboard)
        self.assertNotIn("pinned_commit", blackboard)
        self.assertIsInstance(blackboard["requirements"], list)
        self.assertTrue(blackboard["requirements"])
        bpc_manage = data["modules"]["bpc.manage"]
        self.assertEqual(bpc_manage["version"], "0.2.0")
        self.assertEqual(bpc_manage["path"], "extensions/bpc.manage")
        self.assertNotIn("pinned_tag", bpc_manage)
        self.assertNotIn("pinned_commit", bpc_manage)
        self.assertIsInstance(bpc_manage["requirements"], list)
        self.assertTrue(bpc_manage["requirements"])
        self.assertIn("rollback", " ".join(bpc_manage["requirements"]))
        self.assertIn("on_demand", " ".join(bpc_manage["requirements"]))
        root = data["root"]
        self.assertEqual(root["version"], "0.3.0")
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
        for relative in (
            "install-codync-diy.sh",
            "compatibility.json",
            "registry.json",
            "ops/register-claude-mcp.py",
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
        for relative in (
            "install-codync-diy.sh",
            "compatibility.json",
            "registry.json",
            "ops/register-claude-mcp.py",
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
        profile = json.loads((examples / "team_profile.example.json").read_text(encoding="utf-8"))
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
        self.assertEqual(version.stdout.strip(), "codync-diy 0.3.0")
        help_proc = self.run_cli(["--help"])
        self.assertEqual(help_proc.returncode, 0)
        self.assertIn("sync", help_proc.stdout)
        self.assertIn("check", help_proc.stdout)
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
        self.assertIn("would_install=1", proc.stdout)
        self.assertFalse((self.home / "outreach" / "group_policy.json").exists())
        self.assertFalse((self.home / "blackboard" / "team_bindings.json").exists())
        self.assertFalse((self.home / "diy" / "projections.json").exists())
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

        dry_after = self.run_cli(self.sync_args("--dry-run"))
        self.assertEqual(dry_after.returncode, 0, dry_after.stderr)
        self.assertIn("would_install=0", dry_after.stdout)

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

    def test_check_undecidable_without_projection_state(self):
        mock = MockHostServer(self.db_path)
        self.addCleanup(mock.close)
        proc = self.run_cli(self.check_args(), extra_env={"CODYNC_PORT": str(mock.port)})
        self.assertEqual(proc.returncode, 2, proc.stdout + proc.stderr)
        self.assertIn("[UNDECIDABLE] state:", proc.stdout)
        self.assertIn("codync-diy check: undecidable", proc.stdout)
        self.assert_no_leak(proc.stdout + proc.stderr)

    def test_check_undecidable_when_db_missing_after_db_cwd_install(self):
        mock = MockHostServer(self.db_path)
        self.addCleanup(mock.close)
        sync = self.run_cli(self.sync_args(), extra_env={"CODYNC_PORT": str(mock.port)})
        self.assertEqual(sync.returncode, 0, sync.stderr)
        installed = self.cwd / "bpc.manage" / "on_demand" / "deep-review.md"
        self.assertTrue(installed.is_file())
        self.db_path.unlink()

        check = self.run_cli(
            self.check_args(), extra_env={"CODYNC_PORT": str(mock.port)}
        )
        self.assertEqual(check.returncode, 2, check.stdout + check.stderr)
        self.assertIn("codync-diy check: undecidable", check.stdout)
        self.assertIn("[UNDECIDABLE] bpc.manage:example-worker.json:", check.stdout)
        self.assertIn("[UNDECIDABLE] check-live:example-worker.json:", check.stdout)
        self.assertNotIn("Traceback", check.stdout + check.stderr)
        self.assert_no_leak(check.stdout + check.stderr)

        resync = self.run_cli(
            self.sync_args(), extra_env={"CODYNC_PORT": str(mock.port)}
        )
        self.assertEqual(resync.returncode, 2, resync.stdout + resync.stderr)
        self.assertIn("cannot determine on_demand install root", resync.stderr)
        self.assertNotIn("Traceback", resync.stderr)

    def test_sync_blackboard_parent_file_fails_controlled_without_partial_projection(self):
        policy_path = self.home / "outreach" / "group_policy.json"
        policy_path.parent.mkdir(parents=True)
        old_bytes = b'{"version": 1, "defaults": {"custom_default": "keep"}}\n'
        policy_path.write_bytes(old_bytes)
        (self.home / "blackboard").write_text("blocking file\n", encoding="utf-8")
        proc = self.run_cli(self.sync_args())
        self.assertEqual(proc.returncode, 2, proc.stdout + proc.stderr)
        self.assertIn("codync-diy: error:", proc.stderr)
        self.assertIn("blackboard", proc.stderr)
        self.assertNotIn("Traceback", proc.stderr)
        self.assertEqual(policy_path.read_bytes(), old_bytes)
        self.assertEqual(list(policy_path.parent.glob("group_policy.json.bak.*")), [])
        self.assertFalse((self.home / "diy" / "projections.json").exists())
        self.assertFalse(
            (self.cwd / "bpc.manage" / "on_demand" / "deep-review.md").exists()
        )

    def test_sync_blackboard_target_directory_fails_controlled_without_partial_projection(self):
        (self.home / "blackboard" / "team_bindings.json").mkdir(parents=True)
        proc = self.run_cli(self.sync_args())
        self.assertEqual(proc.returncode, 2, proc.stdout + proc.stderr)
        self.assertIn("codync-diy: error:", proc.stderr)
        self.assertNotIn("Traceback", proc.stderr)
        self.assertFalse((self.home / "outreach" / "group_policy.json").exists())
        self.assertFalse((self.home / "diy" / "projections.json").exists())
        self.assertFalse(
            (self.cwd / "bpc.manage" / "on_demand" / "deep-review.md").exists()
        )

    def test_sync_state_target_directory_fails_controlled_without_partial_projection(self):
        (self.home / "diy" / "projections.json").mkdir()
        proc = self.run_cli(self.sync_args())
        self.assertEqual(proc.returncode, 2, proc.stdout + proc.stderr)
        self.assertIn("codync-diy: error:", proc.stderr)
        self.assertNotIn("Traceback", proc.stderr)
        self.assertFalse((self.home / "outreach" / "group_policy.json").exists())
        self.assertFalse((self.home / "blackboard" / "team_bindings.json").exists())
        self.assertFalse(
            (self.cwd / "bpc.manage" / "on_demand" / "deep-review.md").exists()
        )

    def test_sync_projection_permission_preflight_blocks_before_writes(self):
        if os.geteuid() == 0:
            self.skipTest("permission preflight cannot be observed as root")
        blackboard_dir = self.home / "blackboard"
        blackboard_dir.mkdir()
        os.chmod(blackboard_dir, 0o555)
        self.addCleanup(os.chmod, blackboard_dir, 0o755)
        proc = self.run_cli(self.sync_args())
        self.assertEqual(proc.returncode, 2, proc.stdout + proc.stderr)
        self.assertIn("not writable", proc.stderr)
        self.assertNotIn("Traceback", proc.stderr)
        self.assertFalse((self.home / "outreach" / "group_policy.json").exists())
        self.assertFalse((self.home / "diy" / "projections.json").exists())
        self.assertFalse(
            (self.cwd / "bpc.manage" / "on_demand" / "deep-review.md").exists()
        )

    def test_sync_rejects_symlink_backup_target_outside_home(self):
        policy_path = self.home / "outreach" / "group_policy.json"
        policy_path.parent.mkdir(parents=True)
        old_bytes = b'{"version": 1, "defaults": {"custom_default": "keep"}}\n'
        policy_path.write_bytes(old_bytes)
        outside = self.base / "outside"
        outside.mkdir()

        def place_symlinks(target_factory):
            now = int(time.time())
            links = []
            for offset in (0, 1, 2, 3):
                stamp = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime(now + offset))
                link = policy_path.parent / f"group_policy.json.bak.{stamp}"
                os.symlink(str(target_factory(offset)), link)
                links.append(link)
            return links

        links = place_symlinks(lambda offset: outside / f"escaped-{offset}.json")
        proc = self.run_cli(self.sync_args())
        self.assertEqual(proc.returncode, 2, proc.stdout + proc.stderr)
        self.assertIn("codync-diy: error:", proc.stderr)
        self.assertIn("symlink", proc.stderr)
        self.assertNotIn("Traceback", proc.stdout + proc.stderr)
        self.assertNotIn("[ok]", proc.stdout)
        self.assertNotIn("codync-diy sync: ok", proc.stdout)
        self.assertEqual(list(outside.iterdir()), [])
        self.assertEqual(policy_path.read_bytes(), old_bytes)
        self.assertFalse((self.home / "diy" / "projections.json").exists())
        self.assertFalse((self.home / "blackboard" / "team_bindings.json").exists())
        self.assertFalse(
            (self.cwd / "bpc.manage" / "on_demand" / "deep-review.md").exists()
        )
        for link in links:
            link.unlink()

        existing_target = outside / "existing-target.json"
        existing_target.write_bytes(b"keep-outside-bytes")
        links = place_symlinks(lambda offset: existing_target)
        proc = self.run_cli(self.sync_args())
        self.assertEqual(proc.returncode, 2, proc.stdout + proc.stderr)
        self.assertIn("symlink", proc.stderr)
        self.assertNotIn("Traceback", proc.stdout + proc.stderr)
        self.assertNotIn("[ok]", proc.stdout)
        self.assertEqual(existing_target.read_bytes(), b"keep-outside-bytes")
        self.assertEqual(list(outside.iterdir()), [existing_target])
        self.assertEqual(policy_path.read_bytes(), old_bytes)
        self.assertFalse((self.home / "diy" / "projections.json").exists())
        self.assertFalse(
            (self.cwd / "bpc.manage" / "on_demand" / "deep-review.md").exists()
        )

    def test_sync_unreadable_state_file_fails_before_on_demand_install(self):
        if os.geteuid() == 0:
            self.skipTest("permission preflight cannot be observed as root")
        policy_path = self.home / "outreach" / "group_policy.json"
        policy_path.parent.mkdir(parents=True)
        old_bytes = b'{"version": 1, "defaults": {"custom_default": "keep"}}\n'
        policy_path.write_bytes(old_bytes)
        state_path = self.home / "diy" / "projections.json"
        old_state = b'{"schema": "codync-diy/projections/v1", "previous": true}\n'
        state_path.write_bytes(old_state)
        os.chmod(state_path, 0o000)
        self.addCleanup(os.chmod, state_path, 0o600)
        proc = self.run_cli(self.sync_args())
        self.assertEqual(proc.returncode, 2, proc.stdout + proc.stderr)
        self.assertIn("codync-diy: error:", proc.stderr)
        self.assertIn("projection state", proc.stderr)
        self.assertNotIn("Traceback", proc.stdout + proc.stderr)
        self.assertNotIn("[ok]", proc.stdout)
        self.assertNotIn("installed_on_demand", proc.stdout)
        self.assertNotIn("codync-diy sync: ok", proc.stdout)
        self.assertEqual(policy_path.read_bytes(), old_bytes)
        self.assertEqual(list(policy_path.parent.glob("group_policy.json.bak.*")), [])
        self.assertFalse((self.home / "blackboard" / "team_bindings.json").exists())
        self.assertEqual(stat.S_IMODE(state_path.stat().st_mode), 0)
        os.chmod(state_path, 0o600)
        self.assertEqual(state_path.read_bytes(), old_state)
        self.assertFalse((self.cwd / "bpc.manage").exists())

    def test_check_classifies_missing_profile_and_corrupt_state_as_fail(self):
        mock = MockHostServer(self.db_path)
        self.addCleanup(mock.close)
        sync = self.run_cli(self.sync_args(), extra_env={"CODYNC_PORT": str(mock.port)})
        self.assertEqual(sync.returncode, 0, sync.stderr)
        state_path = self.home / "diy" / "projections.json"
        good_state = state_path.read_bytes()
        state_path.write_text("{corrupt", encoding="utf-8")
        corrupt = self.run_cli(
            self.check_args(), extra_env={"CODYNC_PORT": str(mock.port)}
        )
        self.assertEqual(corrupt.returncode, 1, corrupt.stdout + corrupt.stderr)
        self.assertIn("[FAIL] state:", corrupt.stdout)
        self.assertNotIn("Traceback", corrupt.stdout + corrupt.stderr)

        state_path.write_bytes(good_state)
        profile_bytes = self.profile_path.read_bytes()
        self.profile_path.unlink()
        missing_profile = self.run_cli(
            self.check_args(), extra_env={"CODYNC_PORT": str(mock.port)}
        )
        self.assertEqual(
            missing_profile.returncode, 1, missing_profile.stdout + missing_profile.stderr
        )
        self.assertIn("[FAIL] profile:", missing_profile.stdout)
        self.assertNotIn("Traceback", missing_profile.stdout + missing_profile.stderr)
        self.profile_path.write_bytes(profile_bytes)
