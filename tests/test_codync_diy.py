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
        self.assertEqual(blackboard["version"], "0.1.0")
        self.assertEqual(blackboard["layer"], "L7 collaboration protocol")
        self.assertEqual(blackboard["entry"], "extensions/blackboard/core")
        self.assertIs(blackboard["frozen"], False)
        self.assertEqual(blackboard["tested_hosts"], ["codync-host 2.64.3"])
        self.assertIsInstance(blackboard["verify"], list)
        self.assertTrue(blackboard["verify"])

        bpc_manage = data["modules"][2]
        self.assertEqual(bpc_manage["path"], "extensions/bpc.manage")
        self.assertEqual(bpc_manage["version"], "0.1.0")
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
        self.assertEqual(blackboard["version"], "0.1.0")
        self.assertEqual(blackboard["path"], "extensions/blackboard")
        self.assertNotIn("pinned_tag", blackboard)
        self.assertNotIn("pinned_commit", blackboard)
        self.assertIsInstance(blackboard["requirements"], list)
        self.assertTrue(blackboard["requirements"])
        bpc_manage = data["modules"]["bpc.manage"]
        self.assertEqual(bpc_manage["version"], "0.1.0")
        self.assertEqual(bpc_manage["path"], "extensions/bpc.manage")
        self.assertNotIn("pinned_tag", bpc_manage)
        self.assertNotIn("pinned_commit", bpc_manage)
        self.assertIsInstance(bpc_manage["requirements"], list)
        self.assertTrue(bpc_manage["requirements"])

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
