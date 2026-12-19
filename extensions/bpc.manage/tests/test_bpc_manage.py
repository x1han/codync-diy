#!/usr/bin/env python3
"""Offline tests for bpc.manage compiler (stdlib only, no live host).

Run with:
    python3 -m unittest discover -s extensions/bpc.manage/tests -v
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import shutil
import sqlite3
import stat
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
EXT_DIR = ROOT / "extensions" / "bpc.manage"
SCRIPT = EXT_DIR / "scripts" / "bpc_manage.py"
SCHEMA_DIR = EXT_DIR / "schema"
TEMPLATES_DIR = EXT_DIR / "templates" / "roles"
EXAMPLES_DIR = EXT_DIR / "examples"
MANIFEST_SCHEMA = SCHEMA_DIR / "manifest.schema.json"
PROFILE_SCHEMA = SCHEMA_DIR / "team_profile.schema.json"


def run_cli(args, env=None, cwd=None):
    full_env = os.environ.copy()
    for key in ("CODYNC_HOME", "CODYNC_PORT", "HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY"):
        full_env.pop(key, None)
    if env:
        full_env.update(env)
    return subprocess.run(
        [sys.executable, str(SCRIPT)] + list(args),
        capture_output=True,
        text=True,
        encoding="utf-8",
        env=full_env,
        cwd=str(cwd) if cwd else None,
    )


def base_profile():
    return {
        "schema": "bpc.manage/v1",
        "company": {"id": "example-org", "name": "Example Organization"},
        "admin": {
            "name": "Admin One",
            "title": "Team Administrator",
            "identity_anchor": "Maintain team configuration and deployment hygiene.",
        },
        "lead": {
            "name": "Lead One",
            "title": "Team Lead",
            "identity_anchor": "Coordinate bounded work and surface conflicts.",
        },
        "workers": {
            "worker-one": {
                "name": "Worker One",
                "title": "Implementation Worker",
                "identity_anchor": "Execute assigned work and report observed evidence.",
                "interaction_mode": {
                    "default": "x-as-a-service",
                    "mix": {
                        "x_as_a_service": 80,
                        "collaboration": 15,
                        "facilitating": 5,
                    },
                },
            }
        },
        "lenses": {
            "lens-one": {
                "name": "Lens One",
                "title": "Independent Reviewer",
                "identity_anchor": "Review claims independently against external criteria.",
                "interaction_mode": {"default": "x-as-a-service"},
            }
        },
    }


def base_manifest(role="worker", bot_id="worker-one", includes=None, **extra):
    data = {
        "schema": "bpc.manage/v1",
        "id": bot_id,
        "company": "example-org",
        "role": role,
        "includes": includes
        if includes is not None
        else ["builtin:templates/roles/worker.md"],
        "on_demand": [],
        "overrides": [],
        "budget": {"warn_chars": 2600, "max_chars": 3800},
        "deploy": {"target": bot_id, "via": "updateBot"},
    }
    data.update(extra)
    return data


class Workspace:
    def __init__(self, testcase):
        self.td = tempfile.TemporaryDirectory(prefix="bpc-manage-test-")
        testcase.addCleanup(self.td.cleanup)
        self.root = Path(self.td.name)
        self.profile_path = self.root / "team_profile.json"
        self.manifest_path = self.root / "manifest.json"
        self.deploy_dir = self.root / "deploy"
        self.deploy_dir.mkdir()
        self.state_dir = self.root / "state"
        self.install_root = self.root / "install"
        self.profile = base_profile()
        self.manifest = base_manifest()

    def write_profile(self, profile=None):
        data = profile if profile is not None else self.profile
        self.profile_path.write_text(
            json.dumps(data, indent=2) + "\n", encoding="utf-8"
        )
        return self.profile_path

    def write_manifest(self, manifest=None):
        data = manifest if manifest is not None else self.manifest
        self.manifest_path.write_text(
            json.dumps(data, indent=2) + "\n", encoding="utf-8"
        )
        return self.manifest_path

    def write_local(self, relative, text):
        path = self.deploy_dir / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
        return path

    def compile_args(self, command="validate"):
        return [
            command,
            "--profile",
            str(self.profile_path),
            "--manifest",
            str(self.manifest_path),
            "--local-root",
            str(self.deploy_dir),
            "--builtin-root",
            str(EXT_DIR),
            "--install-root",
            str(self.install_root),
        ]

    def setup_files(self):
        self.write_profile()
        self.write_manifest()


def write_fake_host(home: Path, bots: list[dict], token: str = "fake-local-token"):
    home.mkdir(parents=True, exist_ok=True)
    (home / "token").write_text(token + "\n", encoding="utf-8")
    db_path = home / "codync.db"
    conn = sqlite3.connect(str(db_path))
    try:
        conn.execute(
            "create table if not exists bots (id text primary key, deleted integer, config text)"
        )
        for bot in bots:
            conn.execute(
                "insert or replace into bots (id, deleted, config) values (?, ?, ?)",
                (bot["id"], int(bot.get("deleted", 0)), json.dumps(bot["config"])),
            )
        conn.commit()
    finally:
        conn.close()
    return db_path


def read_bot_description(db_path: Path, bot_id: str) -> str:
    conn = sqlite3.connect(str(db_path))
    try:
        row = conn.execute(
            "select config from bots where id = ?", (bot_id,)
        ).fetchone()
    finally:
        conn.close()
    config = json.loads(row[0])
    return config.get("description", "")


def parse_summary(stdout: str) -> dict:
    for line in stdout.splitlines():
        if line.startswith(("validate:", "build:")):
            result = {}
            for token in line.split():
                if "=" in token:
                    key, value = token.split("=", 1)
                    result[key] = value
            return result
    return {}


class ExampleAndTemplateTests(unittest.TestCase):
    def test_examples_validate_and_build(self):
        profile = EXAMPLES_DIR / "team_profile.example.json"
        manifest = EXAMPLES_DIR / "manifest.example.json"
        install_root = Path(tempfile.mkdtemp(prefix="bpc-manage-example-install-"))
        self.addCleanup(shutil.rmtree, install_root, True)
        install = run_cli(
            [
                "install-on-demand",
                "--profile",
                str(profile),
                "--manifest",
                str(manifest),
                "--local-root",
                str(EXAMPLES_DIR),
                "--install-root",
                str(install_root),
            ]
        )
        self.assertEqual(install.returncode, 0, install.stderr)
        self.assertIn("install-on-demand: installed", install.stdout)
        installed = install_root / "bpc.manage" / "on_demand" / "deep-review.md"
        self.assertTrue(installed.is_file())
        if os.name == "posix":
            self.assertEqual(stat.S_IMODE(installed.stat().st_mode), 0o444)

        validate = run_cli(
            [
                "validate",
                "--profile",
                str(profile),
                "--manifest",
                str(manifest),
                "--local-root",
                str(EXAMPLES_DIR),
                "--install-root",
                str(install_root),
            ]
        )
        self.assertEqual(validate.returncode, 0, validate.stderr)
        self.assertIn("validate: ok", validate.stdout)
        self.assertIn("chars=", validate.stdout)
        self.assertIn("on_demand=1", validate.stdout)

        out = Path(tempfile.mkdtemp(prefix="bpc-manage-build-")) / "out.md"
        self.addCleanup(shutil.rmtree, out.parent, True)
        build = run_cli(
            [
                "build",
                "--profile",
                str(profile),
                "--manifest",
                str(manifest),
                "--local-root",
                str(EXAMPLES_DIR),
                "--install-root",
                str(install_root),
                "--out",
                str(out),
            ]
        )
        self.assertEqual(build.returncode, 0, build.stderr)
        self.assertTrue(out.is_file())
        text = out.read_text(encoding="utf-8")
        self.assertIn("You are Example Worker Code", text)
        self.assertIn("Example Organization", text)
        self.assertIn("Governance role: member", text)
        self.assertIn("Capabilities: worker:code", text)
        self.assertIn("## 硬红线", text)
        self.assertNotIn("## Hard red lines", text)
        self.assertIn(str(installed), text)
        self.assertNotIn("local:", text)
        self.assertNotIn("builtin:", text)
        self.assertNotIn("{{", text)
        self.assertNotIn("bpc.manage:section", text)
        summary = parse_summary(build.stdout)
        self.assertEqual(int(summary["chars"]), len(text))
        self.assertEqual(
            int(summary["estimated_tokens"]), math.ceil(len(text) / 4)
        )
        self.assertEqual(
            summary["bundle_sha256"],
            hashlib.sha256(text.encode("utf-8")).hexdigest(),
        )
        self.assertEqual(summary["budget"], "ok")
        if os.name == "posix":
            self.assertEqual(stat.S_IMODE(out.stat().st_mode), 0o600)

    def test_admin_template_section_reference_and_policy_schema_pattern(self):
        admin_template = (TEMPLATES_DIR / "admin.md").read_text(encoding="utf-8")
        self.assertIn("SPEC.md §6.3", admin_template)
        self.assertNotIn("SPEC.md §6.2", admin_template)
        schema = json.loads(MANIFEST_SCHEMA.read_text(encoding="utf-8"))
        pattern = schema["properties"]["policy"]["pattern"]
        self.assertRegex("local:shared/policy.md", pattern)
        self.assertRegex("builtin:templates/roles/worker.md", pattern)
        self.assertNotRegex("local:shared/policy.md#section", pattern)
        self.assertNotRegex("local:../escape.md", pattern)
        self.assertNotRegex("local:a//b.md", pattern)

    def test_legacy_team_profile_example_still_validates(self):
        profile = EXAMPLES_DIR / "team_profile.legacy.example.json"
        manifest = Path(tempfile.mkdtemp(prefix="bpc-manage-legacy-")) / "manifest.json"
        self.addCleanup(shutil.rmtree, manifest.parent, True)
        manifest.write_text(
            json.dumps(
                {
                    "schema": "bpc.manage/v1",
                    "id": "example-worker-one",
                    "company": "example-org",
                    "role": "worker",
                    "includes": ["builtin:templates/roles/worker.md"],
                    "on_demand": [],
                    "overrides": [],
                    "budget": {"warn_chars": 2600, "max_chars": 3800},
                    "deploy": {"target": "example-worker-one", "via": "updateBot"},
                },
                indent=2,
            )
            + "\n",
            encoding="utf-8",
        )
        out = manifest.parent / "legacy.md"
        proc = run_cli(
            [
                "build",
                "--profile",
                str(profile),
                "--manifest",
                str(manifest),
                "--out",
                str(out),
            ]
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        text = out.read_text(encoding="utf-8")
        self.assertIn("You are Example Worker One", text)
        self.assertIn("Governance role: member", text)
        self.assertIn("Capabilities: (none)", text)

    def test_all_four_role_templates_under_warn_chars(self):
        cases = [
            ("admin", "admin-one", "admin.md", "Admin One"),
            ("lead", "lead-one", "lead.md", "Lead One"),
            ("worker", "worker-one", "worker.md", "Worker One"),
            ("lens", "lens-one", "lens.md", "Lens One"),
        ]
        for role, bot_id, template, expected_name in cases:
            with self.subTest(role=role):
                ws = Workspace(self)
                ws.profile = base_profile()
                ws.manifest = base_manifest(
                    role=role,
                    bot_id=bot_id,
                    includes=[f"builtin:templates/roles/{template}"],
                )
                ws.setup_files()
                out = ws.root / f"{role}.md"
                proc = run_cli(ws.compile_args("build") + ["--out", str(out)])
                self.assertEqual(proc.returncode, 0, proc.stderr)
                self.assertNotIn("WARNING", proc.stderr)
                text = out.read_text(encoding="utf-8")
                self.assertIn(expected_name, text)
                self.assertLessEqual(len(text), 2600)
                summary = parse_summary(proc.stdout)
                self.assertEqual(summary["budget"], "ok")

    def test_duplicated_schema_defs_stay_synchronized(self):
        def strip_description(value):
            if isinstance(value, dict):
                return {
                    key: strip_description(item)
                    for key, item in value.items()
                    if key != "description"
                }
            if isinstance(value, list):
                return [strip_description(item) for item in value]
            return value

        manifest_schema = json.loads(MANIFEST_SCHEMA.read_text(encoding="utf-8"))
        profile_schema = json.loads(PROFILE_SCHEMA.read_text(encoding="utf-8"))
        for key in ("slug", "interactionMode"):
            self.assertEqual(
                strip_description(manifest_schema["$defs"][key]),
                strip_description(profile_schema["$defs"][key]),
                f"$defs.{key} differs between the two schemas",
            )


class ValidateTests(unittest.TestCase):
    def test_validate_success_does_not_write(self):
        ws = Workspace(self)
        ws.setup_files()
        before = sorted(p.relative_to(ws.root).as_posix() for p in ws.root.rglob("*"))
        proc = run_cli(ws.compile_args("validate"))
        after = sorted(p.relative_to(ws.root).as_posix() for p in ws.root.rglob("*"))
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(before, after)
        self.assertIn("validate: ok", proc.stdout)
        self.assertNotIn("WARNING", proc.stderr)

    def test_unknown_variable_exit1_with_ref_line_and_name(self):
        ws = Workspace(self)
        ws.write_local(
            "frag.md",
            "---\nid: local-frag\n---\nline one\nHello {{ secret.value }}\n",
        )
        ws.manifest = base_manifest(includes=["local:frag.md"])
        ws.setup_files()
        proc = run_cli(ws.compile_args("validate"))
        self.assertEqual(proc.returncode, 1)
        self.assertIn("local:frag.md", proc.stderr)
        self.assertIn(":5:", proc.stderr)
        self.assertIn("secret.value", proc.stderr)
        out = ws.root / "out.md"
        build = run_cli(ws.compile_args("build") + ["--out", str(out)])
        self.assertEqual(build.returncode, 1)
        self.assertFalse(out.exists())

    def test_unpaired_braces_and_lead_variable_fail_closed(self):
        cases = [
            ("Hello {{company.name", "company.name"),
            ("Hello company.name}}", "}}"),
            ("Hello {{lead.name}}", "lead.name"),
        ]
        for body, needle in cases:
            with self.subTest(body=body):
                ws = Workspace(self)
                ws.write_local("frag.md", f"---\nid: local-frag\n---\n{body}\n")
                ws.manifest = base_manifest(includes=["local:frag.md"])
                ws.setup_files()
                proc = run_cli(ws.compile_args("validate"))
                self.assertEqual(proc.returncode, 1, proc.stderr)
                self.assertIn("local:frag.md", proc.stderr)
                self.assertIn(":4:", proc.stderr)
                self.assertIn(needle, proc.stderr)

    def test_source_value_with_braces_rejected(self):
        ws = Workspace(self)
        ws.profile["company"]["name"] = "Bad {{company.id}} Org"
        ws.setup_files()
        proc = run_cli(ws.compile_args("validate"))
        self.assertEqual(proc.returncode, 1)
        self.assertIn("company.name", proc.stderr)

        # An unselected role entry is still a source value in team_profile.
        ws = Workspace(self)
        ws.profile["workers"]["worker-one"]["name"] = "Bad {{x}} Worker"
        ws.manifest = base_manifest(
            role="admin",
            bot_id="admin-one",
            includes=["builtin:templates/roles/admin.md"],
        )
        ws.setup_files()
        proc_unused = run_cli(ws.compile_args("validate"))
        self.assertEqual(proc_unused.returncode, 1)
        self.assertIn("workers", proc_unused.stderr)

    def test_missing_optional_lead_fails_only_for_lead_manifest(self):
        ws = Workspace(self)
        profile = base_profile()
        del profile["lead"]
        ws.profile = profile
        ws.manifest = base_manifest(
            role="lead",
            bot_id="lead-one",
            includes=["builtin:templates/roles/lead.md"],
        )
        ws.setup_files()
        proc = run_cli(ws.compile_args("validate"))
        self.assertEqual(proc.returncode, 1)
        self.assertIn("lead", proc.stderr)

        ws.manifest = base_manifest()
        ws.write_manifest()
        worker = run_cli(ws.compile_args("validate"))
        self.assertEqual(worker.returncode, 0, worker.stderr)

    def test_role_bindings_and_company_mismatch(self):
        ws = Workspace(self)
        ws.manifest = base_manifest(role="worker", bot_id="missing-worker")
        ws.setup_files()
        worker = run_cli(ws.compile_args("validate"))
        self.assertEqual(worker.returncode, 1)
        self.assertIn("team_profile.workers", worker.stderr)

        ws.manifest = base_manifest(
            role="lens",
            bot_id="missing-lens",
            includes=["builtin:templates/roles/lens.md"],
        )
        ws.write_manifest()
        lens = run_cli(ws.compile_args("validate"))
        self.assertEqual(lens.returncode, 1)
        self.assertIn("team_profile.lenses", lens.stderr)

        ws.manifest = base_manifest(company="other-org")
        ws.write_manifest()
        proc = run_cli(ws.compile_args("validate"))
        self.assertEqual(proc.returncode, 1)
        self.assertIn("company", proc.stderr)

    def test_role_template_mismatch_exit1(self):
        ws = Workspace(self)
        ws.manifest = base_manifest(
            role="worker",
            includes=["builtin:templates/roles/lead.md"],
        )
        ws.setup_files()
        proc = run_cli(ws.compile_args("validate"))
        self.assertEqual(proc.returncode, 1)
        self.assertIn("does not match manifest role", proc.stderr)

    def test_interaction_mode_resolution_priority_and_mix(self):
        ws = Workspace(self)
        ws.profile["workers"]["worker-one"]["interaction_mode"] = {
            "default": "collaboration",
            "mix": {
                "x_as_a_service": 70,
                "collaboration": 20,
                "facilitating": 10,
            },
        }
        ws.manifest = base_manifest(
            interaction_mode={
                "default": "facilitating",
                "mix": {
                    "x_as_a_service": 60,
                    "collaboration": 30,
                    "facilitating": 10,
                },
            }
        )
        ws.setup_files()
        out = ws.root / "out.md"
        proc = run_cli(ws.compile_args("build") + ["--out", str(out)])
        self.assertEqual(proc.returncode, 0, proc.stderr)
        text = out.read_text(encoding="utf-8")
        self.assertIn("Default mode: facilitating", text)
        self.assertIn(
            "x-as-a-service 60% / collaboration 30% / facilitating 10%", text
        )

        ws.manifest = base_manifest(
            interaction_mode={"default": "facilitating"}
        )
        ws.write_manifest()
        out2 = ws.root / "out2.md"
        proc2 = run_cli(ws.compile_args("build") + ["--out", str(out2)])
        self.assertEqual(proc2.returncode, 0, proc2.stderr)
        text2 = out2.read_text(encoding="utf-8")
        self.assertIn("Default mode: facilitating", text2)
        self.assertIn(
            "x-as-a-service 70% / collaboration 20% / facilitating 10%", text2
        )

        # Partial manifest mix overrides only those percentage keys, keeping
        # the remaining values from the role entry.
        ws.manifest = base_manifest(
            interaction_mode={
                "mix": {"x_as_a_service": 65, "collaboration": 25}
            }
        )
        ws.write_manifest()
        out_partial = ws.root / "out-partial.md"
        proc_partial = run_cli(
            ws.compile_args("build") + ["--out", str(out_partial)]
        )
        self.assertEqual(proc_partial.returncode, 0, proc_partial.stderr)
        self.assertIn(
            "x-as-a-service 65% / collaboration 25% / facilitating 10%",
            out_partial.read_text(encoding="utf-8"),
        )

        ws.manifest = base_manifest(
            interaction_mode={
                "mix": {
                    "x_as_a_service": 50,
                    "collaboration": 30,
                    "facilitating": 10,
                }
            }
        )
        ws.write_manifest()
        self.assertEqual(run_cli(ws.compile_args("validate")).returncode, 1)

        ws.manifest = base_manifest(
            interaction_mode={"mix": {"x_as_a_service": 50}}
        )
        ws.write_manifest()
        self.assertEqual(run_cli(ws.compile_args("validate")).returncode, 1)

    def test_variable_injection_and_role_key_singletons(self):
        fragment = (
            "---\nid: vars-frag\n---\n"
            "{{ company.id }}|{{ company.name }}|{{bot.id}}|{{bot.name}}|"
            "{{role.kind}}|{{role.key}}|{{role.title}}|{{identity.anchor}}|"
            "{{interaction.mode}}|{{interaction.mix}}\n"
        )
        cases = [
            (
                "admin",
                "admin-one",
                "admin",
                "Admin One",
                "Team Administrator",
                "Maintain team configuration and deployment hygiene.",
            ),
            (
                "lead",
                "lead-one",
                "lead",
                "Lead One",
                "Team Lead",
                "Coordinate bounded work and surface conflicts.",
            ),
            (
                "worker",
                "worker-one",
                "worker-one",
                "Worker One",
                "Implementation Worker",
                "Execute assigned work and report observed evidence.",
            ),
            (
                "lens",
                "lens-one",
                "lens-one",
                "Lens One",
                "Independent Reviewer",
                "Review claims independently against external criteria.",
            ),
        ]
        for role, bot_id, expected_key, name, title, anchor in cases:
            with self.subTest(role=role):
                ws = Workspace(self)
                ws.write_local("frag.md", fragment)
                ws.manifest = base_manifest(
                    role=role,
                    bot_id=bot_id,
                    includes=["local:frag.md"],
                )
                ws.setup_files()
                out = ws.root / "out.md"
                proc = run_cli(ws.compile_args("build") + ["--out", str(out)])
                self.assertEqual(proc.returncode, 0, proc.stderr)
                text = out.read_text(encoding="utf-8").strip()
                parts = text.split("|")
                self.assertEqual(parts[0], "example-org")
                self.assertEqual(parts[1], "Example Organization")
                self.assertEqual(parts[2], bot_id)
                self.assertEqual(parts[3], name)
                self.assertEqual(parts[4], role)
                self.assertEqual(parts[5], expected_key)
                self.assertEqual(parts[6], title)
                self.assertEqual(parts[7], anchor)
                self.assertEqual(parts[8], "x-as-a-service")
                self.assertEqual(
                    parts[9],
                    "x-as-a-service 80% / collaboration 15% / facilitating 5%",
                )

    def test_budget_threshold_validation_and_rendered_budget(self):
        ws = Workspace(self)
        ws.manifest = base_manifest(
            budget={"warn_chars": 3000, "max_chars": 2000}
        )
        ws.setup_files()
        self.assertEqual(run_cli(ws.compile_args("validate")).returncode, 1)

        ws.manifest = base_manifest(
            budget={"warn_chars": 2200, "max_chars": 4000}
        )
        ws.write_manifest()
        self.assertEqual(run_cli(ws.compile_args("validate")).returncode, 1)

        ws.manifest = base_manifest(
            budget={"warn_chars": 100, "max_chars": 500}
        )
        ws.write_manifest()
        proc = run_cli(ws.compile_args("validate"))
        self.assertEqual(proc.returncode, 1)
        self.assertIn("max_chars", proc.stderr)

    def test_symlink_loop_paths_fail_controlled_no_traceback(self):
        # Fragment include pointing at a symlink loop.
        ws = Workspace(self)
        ws.manifest = base_manifest(includes=["local:loop.md"])
        ws.setup_files()
        os.symlink("loop.md", ws.deploy_dir / "loop.md")
        proc = run_cli(ws.compile_args("validate"))
        self.assertEqual(proc.returncode, 2)
        self.assertIn("bpc.manage: error:", proc.stderr)
        self.assertIn("local:loop.md", proc.stderr)
        self.assertNotIn("Traceback", proc.stderr)
        self.assertEqual(proc.stdout, "")

        # --local-root pointing at a symlink loop.
        ws_local = Workspace(self)
        ws_local.setup_files()
        loop_local = ws_local.root / "local-loop"
        os.symlink("local-loop", loop_local)
        proc_local = run_cli(
            [
                "validate",
                "--profile",
                str(ws_local.profile_path),
                "--manifest",
                str(ws_local.manifest_path),
                "--local-root",
                str(loop_local),
                "--builtin-root",
                str(EXT_DIR),
            ]
        )
        self.assertEqual(proc_local.returncode, 2)
        self.assertIn("bpc.manage: error:", proc_local.stderr)
        self.assertIn("--local-root", proc_local.stderr)
        self.assertNotIn("Traceback", proc_local.stderr)
        self.assertEqual(proc_local.stdout, "")

        # --builtin-root pointing at a symlink loop.
        ws_builtin = Workspace(self)
        ws_builtin.setup_files()
        loop_builtin = ws_builtin.root / "builtin-loop"
        os.symlink("builtin-loop", loop_builtin)
        proc_builtin = run_cli(
            [
                "validate",
                "--profile",
                str(ws_builtin.profile_path),
                "--manifest",
                str(ws_builtin.manifest_path),
                "--local-root",
                str(ws_builtin.deploy_dir),
                "--builtin-root",
                str(loop_builtin),
            ]
        )
        self.assertEqual(proc_builtin.returncode, 2)
        self.assertIn("bpc.manage: error:", proc_builtin.stderr)
        self.assertIn("--builtin-root", proc_builtin.stderr)
        self.assertNotIn("Traceback", proc_builtin.stderr)
        self.assertEqual(proc_builtin.stdout, "")

    def test_lone_surrogate_rejected_in_validate_and_build(self):
        ws = Workspace(self)
        ws.profile["company"]["name"] = "Example \ud800 Organization"
        ws.setup_files()

        validate = run_cli(ws.compile_args("validate"))
        self.assertEqual(validate.returncode, 1)
        self.assertIn("bpc.manage: error:", validate.stderr)
        self.assertIn("team_profile.company.name", validate.stderr)
        self.assertIn("unpaired surrogate", validate.stderr)
        self.assertNotIn("Traceback", validate.stderr)
        self.assertEqual(validate.stdout, "")

        out = ws.root / "out.md"
        build = run_cli(ws.compile_args("build") + ["--out", str(out)])
        self.assertEqual(build.returncode, 1)
        self.assertIn("bpc.manage: error:", build.stderr)
        self.assertIn("team_profile.company.name", build.stderr)
        self.assertNotIn("Traceback", build.stderr)
        self.assertEqual(build.stdout, "")
        self.assertFalse(out.exists())
        self.assertEqual(list(ws.root.glob(".*.tmp")), [])

        sentinel = ws.root / "sentinel.md"
        sentinel.write_text("sentinel\n", encoding="utf-8")
        build_existing = run_cli(ws.compile_args("build") + ["--out", str(sentinel)])
        self.assertEqual(build_existing.returncode, 1)
        self.assertNotIn("Traceback", build_existing.stderr)
        self.assertEqual(sentinel.read_text(encoding="utf-8"), "sentinel\n")

        manifest_cases = [
            (
                "deploy",
                {"target": "worker-\ud800", "via": "updateBot"},
                "manifest.deploy.target",
            ),
            (
                "on_demand",
                [
                    {
                        "id": "ptr-one",
                        "ref": "builtin:templates/roles/worker.md",
                        "triggers": ["go"],
                        "summary": "bad \ud800",
                    }
                ],
                "manifest.on_demand[0].summary",
            ),
        ]
        for field, value, where in manifest_cases:
            with self.subTest(field=field):
                ws_manifest = Workspace(self)
                ws_manifest.manifest = base_manifest(**{field: value})
                ws_manifest.setup_files()
                proc = run_cli(ws_manifest.compile_args("validate"))
                self.assertEqual(proc.returncode, 1)
                self.assertIn("bpc.manage: error:", proc.stderr)
                self.assertIn(where, proc.stderr)
                self.assertIn("unpaired surrogate", proc.stderr)
                self.assertNotIn("Traceback", proc.stderr)

    def test_input_missing_error_classification_and_option_support(self):
        ws = Workspace(self)
        ws.setup_files()
        missing_profile = run_cli(
            [
                "validate",
                "--profile",
                str(ws.root / "missing-profile.json"),
                "--manifest",
                str(ws.manifest_path),
                "--local-root",
                str(ws.deploy_dir),
                "--builtin-root",
                str(EXT_DIR),
                "--install-root",
                str(ws.install_root),
            ]
        )
        self.assertEqual(missing_profile.returncode, 1)
        self.assertIn("file not found", missing_profile.stderr)
        self.assertNotIn("Traceback", missing_profile.stderr)

        ws.write_profile()
        ws.manifest_path.unlink()
        missing_manifest = run_cli(ws.compile_args("validate"))
        self.assertEqual(missing_manifest.returncode, 1)
        self.assertIn("manifest file not found", missing_manifest.stderr)
        self.assertNotIn("Traceback", missing_manifest.stderr)

        ws.write_manifest()
        ws.manifest["includes"] = ["local:missing-fragment.md"]
        ws.write_manifest()
        missing_fragment = run_cli(ws.compile_args("validate"))
        self.assertEqual(missing_fragment.returncode, 1)
        self.assertIn("dangling fragment reference", missing_fragment.stderr)
        self.assertNotIn("Traceback", missing_fragment.stderr)

        bad_fragment = ws.deploy_dir / "bad-fragment.md"
        bad_fragment.write_bytes(
            b"---\nid: bad-fragment\n---\n\xff\xfe\n"
        )
        ws.manifest["includes"] = ["local:bad-fragment.md"]
        ws.write_manifest()
        bad_fragment_proc = run_cli(ws.compile_args("validate"))
        self.assertEqual(bad_fragment_proc.returncode, 2)
        self.assertIn("not valid UTF-8", bad_fragment_proc.stderr)
        self.assertNotIn("Traceback", bad_fragment_proc.stderr)

        missing_diff = run_cli(
            [
                "diff",
                "--left",
                str(ws.root / "missing-left"),
                "--right",
                str(ws.profile_path),
            ]
        )
        self.assertEqual(missing_diff.returncode, 2)
        self.assertNotIn("Traceback", missing_diff.stderr)

        ws2 = Workspace(self)
        ws2.setup_files()
        rejected = run_cli(
            [
                "validate-profile",
                "--profile",
                str(ws2.profile_path),
                "--codync-home",
                str(ws2.root),
            ]
        )
        self.assertEqual(rejected.returncode, 2)
        self.assertIn("unrecognized arguments", rejected.stderr)
        validate_profile_help = run_cli(["validate-profile", "--help"])
        self.assertEqual(validate_profile_help.returncode, 0)
        self.assertNotIn("--codync-home", validate_profile_help.stdout)
        for command in (
            "validate",
            "build",
            "install-on-demand",
            "diff",
            "check-live",
            "apply",
            "rollback",
        ):
            with self.subTest(command=command):
                help_proc = run_cli([command, "--help"])
                self.assertEqual(help_proc.returncode, 0, help_proc.stderr)
                self.assertIn("--codync-home", help_proc.stdout)


class LockAndOverrideTests(unittest.TestCase):
    def test_override_locked_section_exit1(self):
        ws = Workspace(self)
        ws.write_local(
            "patch.md",
            "---\nid: worker-format-patch\n---\n## Patched\n\nNew text.\n",
        )
        ws.manifest = base_manifest(
            includes=["builtin:templates/roles/worker.md"],
            overrides=[
                {
                    "target": "role-worker#hard-red-lines",
                    "with": "local:patch.md",
                    "reason": "try to replace locked red lines",
                }
            ],
        )
        ws.setup_files()
        proc = run_cli(ws.compile_args("validate"))
        self.assertEqual(proc.returncode, 1)
        self.assertIn("locked", proc.stderr)

    def test_override_reason_required_non_blank(self):
        ws = Workspace(self)
        ws.write_local(
            "patch.md",
            "---\nid: worker-format-patch\n---\n## Format\n\nNew.\n",
        )
        ws.manifest = base_manifest(
            overrides=[
                {
                    "target": "role-worker#format-and-aesthetic-ruler",
                    "with": "local:patch.md",
                    "reason": "   ",
                }
            ]
        )
        ws.setup_files()
        self.assertEqual(run_cli(ws.compile_args("validate")).returncode, 1)

    def test_undeclared_duplicate_conflict_and_override_resolution(self):
        ws = Workspace(self)
        ws.write_local(
            "a.md",
            "---\nid: local-frag\n---\nAlpha content.\n",
        )
        ws.write_local(
            "b.md",
            "---\nid: local-frag\n---\nBeta content.\n",
        )
        ws.manifest = base_manifest(includes=["local:a.md", "local:b.md"])
        ws.setup_files()
        proc = run_cli(ws.compile_args("validate"))
        self.assertEqual(proc.returncode, 1)
        self.assertIn("duplicate address", proc.stderr)
        self.assertIn("local-frag", proc.stderr)

        ws.write_local(
            "replacement.md",
            "---\nid: local-replacement\n---\nReplacement content.\n",
        )
        ws.manifest = base_manifest(
            includes=["local:a.md", "local:b.md"],
            overrides=[
                {
                    "target": "local-frag",
                    "with": "local:replacement.md",
                    "reason": "resolve duplicate with explicit replacement",
                }
            ],
        )
        ws.write_manifest()
        out = ws.root / "out.md"
        build = run_cli(ws.compile_args("build") + ["--out", str(out)])
        self.assertEqual(build.returncode, 0, build.stderr)
        text = out.read_text(encoding="utf-8")
        self.assertIn("Replacement content.", text)
        self.assertNotIn("Alpha content.", text)
        self.assertNotIn("Beta content.", text)
        self.assertEqual(text.count("Replacement content."), 1)

    def test_locked_duplicate_conflict_ignores_override(self):
        ws = Workspace(self)
        ws.write_local(
            "a.md",
            "---\nid: dup-frag\n---\n"
            "<!-- bpc.manage:section id=sec locked=true -->\n"
            "## Sec\n\nLocked body.\n",
        )
        ws.write_local(
            "b.md",
            "---\nid: dup-frag\n---\n"
            "<!-- bpc.manage:section id=sec locked=false -->\n"
            "## Sec\n\nUnlocked body.\n",
        )
        ws.write_local("patch.md", "---\nid: patch-frag\n---\nPatch.\n")
        ws.manifest = base_manifest(
            includes=["local:a.md", "local:b.md"],
            overrides=[
                {
                    "target": "dup-frag#sec",
                    "with": "local:patch.md",
                    "reason": "attempt to resolve locked collision",
                }
            ],
        )
        ws.setup_files()
        proc = run_cli(ws.compile_args("validate"))
        self.assertEqual(proc.returncode, 1)
        self.assertIn("locked", proc.stderr)

    def test_whole_fragment_override_cannot_drop_locked_sections(self):
        ws = Workspace(self)
        ws.write_local(
            "replacement.md",
            "---\nid: replacement-frag\n---\nReplacement without locks.\n",
        )
        ws.manifest = base_manifest(
            includes=["builtin:templates/roles/worker.md"],
            overrides=[
                {
                    "target": "role-worker",
                    "with": "local:replacement.md",
                    "reason": "try to replace whole template",
                }
            ],
        )
        ws.setup_files()
        proc = run_cli(ws.compile_args("validate"))
        self.assertEqual(proc.returncode, 1)
        self.assertIn("locked", proc.stderr)

    def test_locked_fragment_override_exit1(self):
        ws = Workspace(self)
        ws.write_local(
            "locked.md",
            "---\nid: locked-frag\nlocked: true\n---\nLocked fragment body.\n",
        )
        ws.write_local("patch.md", "---\nid: patch-frag\n---\nPatch.\n")
        ws.manifest = base_manifest(
            includes=["local:locked.md"],
            overrides=[
                {
                    "target": "locked-frag",
                    "with": "local:patch.md",
                    "reason": "attempt locked fragment override",
                }
            ],
        )
        ws.setup_files()
        proc = run_cli(ws.compile_args("validate"))
        self.assertEqual(proc.returncode, 1)
        self.assertIn("locked", proc.stderr)

    def test_dangling_override_target_exit1(self):
        ws = Workspace(self)
        ws.write_local("patch.md", "---\nid: patch-frag\n---\nPatch.\n")
        ws.manifest = base_manifest(
            overrides=[
                {
                    "target": "missing-frag#sec",
                    "with": "local:patch.md",
                    "reason": "dangling target",
                }
            ]
        )
        ws.setup_files()
        proc = run_cli(ws.compile_args("validate"))
        self.assertEqual(proc.returncode, 1)
        self.assertIn("dangling", proc.stderr)

    def test_override_replacement_locked_content_exit1(self):
        ws = Workspace(self)
        ws.write_local(
            "locked-patch.md",
            "---\nid: locked-patch\nlocked: true\n---\nLocked patch.\n",
        )
        ws.manifest = base_manifest(
            overrides=[
                {
                    "target": "role-worker#format-and-aesthetic-ruler",
                    "with": "local:locked-patch.md",
                    "reason": "locked replacement",
                }
            ]
        )
        ws.setup_files()
        proc = run_cli(ws.compile_args("validate"))
        self.assertEqual(proc.returncode, 1)
        self.assertIn("locked", proc.stderr)

    def test_override_replacement_redefining_locked_id_exit1(self):
        ws = Workspace(self)
        ws.write_local(
            "repl.md",
            "---\nid: role-worker\n---\n"
            "<!-- bpc.manage:section id=hard-red-lines locked=false -->\n"
            "## Hard red lines\n\nFake red lines.\n",
        )
        ws.manifest = base_manifest(
            overrides=[
                {
                    "target": "role-worker#format-and-aesthetic-ruler",
                    "with": "local:repl.md",
                    "reason": "replacement redefines locked id",
                }
            ]
        )
        ws.setup_files()
        proc = run_cli(ws.compile_args("validate"))
        self.assertEqual(proc.returncode, 1)
        self.assertIn("locked", proc.stderr)

    def test_override_replaces_non_locked_section(self):
        ws = Workspace(self)
        ws.write_local(
            "patch.md",
            "---\nid: worker-format-patch\n---\n"
            "## Format and aesthetic ruler\n\nPatched ruler.\n",
        )
        ws.manifest = base_manifest(
            overrides=[
                {
                    "target": "role-worker#format-and-aesthetic-ruler",
                    "with": "local:patch.md",
                    "reason": "shorter format ruler",
                }
            ]
        )
        ws.setup_files()
        out = ws.root / "out.md"
        proc = run_cli(ws.compile_args("build") + ["--out", str(out)])
        self.assertEqual(proc.returncode, 0, proc.stderr)
        text = out.read_text(encoding="utf-8")
        self.assertIn("Patched ruler.", text)
        self.assertNotIn("Lead with the outcome: done", text)
        self.assertNotIn("bpc.manage:section", text)
        self.assertNotIn("worker-format-patch", text)

    def test_section_selection_and_duplicate_section_override(self):
        ws = Workspace(self)
        ws.write_local(
            "a.md",
            "---\nid: shared-frag\n---\n"
            "Before section.\n\n"
            "<!-- bpc.manage:section id=part locked=false -->\n"
            "## Part\n\nOriginal part.\n"
            "<!-- /bpc.manage:section -->\n\n"
            "After section.\n",
        )
        ws.manifest = base_manifest(
            includes=["local:a.md", "local:a.md#part"]
        )
        ws.setup_files()
        proc = run_cli(ws.compile_args("validate"))
        self.assertEqual(proc.returncode, 1)
        self.assertIn("duplicate address", proc.stderr)

        ws.write_local(
            "patch.md",
            "---\nid: part-patch\n---\n## Part\n\nReplaced part.\n",
        )
        ws.manifest = base_manifest(
            includes=["local:a.md", "local:a.md#part"],
            overrides=[
                {
                    "target": "shared-frag#part",
                    "with": "local:patch.md",
                    "reason": "unify duplicated section",
                }
            ],
        )
        ws.write_manifest()
        out = ws.root / "out.md"
        build = run_cli(ws.compile_args("build") + ["--out", str(out)])
        self.assertEqual(build.returncode, 0, build.stderr)
        text = out.read_text(encoding="utf-8")
        self.assertEqual(text.count("Replaced part."), 1)
        self.assertNotIn("Original part.", text)
        self.assertIn("Before section.", text)
        self.assertIn("After section.", text)

    def test_override_replacement_colliding_address_exit1(self):
        ws = Workspace(self)
        ws.write_local("a.md", "---\nid: frag-a\n---\nAlpha.\n")
        ws.write_local("b.md", "---\nid: frag-b\n---\nBeta.\n")
        ws.write_local("repl.md", "---\nid: frag-b\n---\nReplacement.\n")
        ws.manifest = base_manifest(
            includes=["local:a.md", "local:b.md"],
            overrides=[
                {
                    "target": "frag-a",
                    "with": "local:repl.md",
                    "reason": "replacement reuses another included id",
                }
            ],
        )
        ws.setup_files()
        proc = run_cli(ws.compile_args("validate"))
        self.assertEqual(proc.returncode, 1)
        self.assertIn("redefines address", proc.stderr)

        # Two replacements reusing the same fresh address also collide.
        ws.write_local("repl-one.md", "---\nid: patch-shared\n---\nOne.\n")
        ws.write_local("repl-two.md", "---\nid: patch-shared\n---\nTwo.\n")
        ws.manifest = base_manifest(
            includes=["local:a.md", "local:b.md"],
            overrides=[
                {
                    "target": "frag-a",
                    "with": "local:repl-one.md",
                    "reason": "first replacement",
                },
                {
                    "target": "frag-b",
                    "with": "local:repl-two.md",
                    "reason": "second replacement",
                },
            ],
        )
        ws.write_manifest()
        proc2 = run_cli(ws.compile_args("validate"))
        self.assertEqual(proc2.returncode, 1)
        self.assertIn("duplicate replacement address", proc2.stderr)

    def test_conflicting_override_declarations_exit2(self):
        ws = Workspace(self)
        ws.write_local(
            "patch-a.md", "---\nid: patch-a\n---\n## Format\n\nA.\n"
        )
        ws.write_local(
            "patch-b.md", "---\nid: patch-b\n---\n## Format\n\nB.\n"
        )
        ws.manifest = base_manifest(
            overrides=[
                {
                    "target": "role-worker#format-and-aesthetic-ruler",
                    "with": "local:patch-a.md",
                    "reason": "first",
                },
                {
                    "target": "role-worker#format-and-aesthetic-ruler",
                    "with": "local:patch-b.md",
                    "reason": "second",
                },
            ]
        )
        ws.setup_files()
        proc = run_cli(ws.compile_args("validate"))
        self.assertEqual(proc.returncode, 2)
        self.assertIn("conflicting override", proc.stderr)

    def test_duplicate_section_id_and_malformed_metadata(self):
        cases = [
            (
                "---\nid: dup-sec\n---\n"
                "<!-- bpc.manage:section id=same locked=false -->\n## A\n\nA\n"
                "<!-- bpc.manage:section id=same locked=false -->\n## B\n\nB\n",
                2,
                "duplicate section id",
            ),
            (
                "---\nid: bad-meta\nunknown: yes\n---\nBody.\n",
                2,
                "unknown front matter key",
            ),
            (
                "---\nlocked: false\n---\nBody.\n",
                1,
                "missing required 'id'",
            ),
            (
                "---\nid: bad-lock\nlocked: maybe\n---\nBody.\n",
                2,
                "locked",
            ),
            (
                "---\nid: bad-marker\n---\n"
                "<!-- bpc.manage:section id=sec locked=maybe -->\n## Sec\n\nX\n",
                2,
                "locked",
            ),
            (
                "---\nid: no-heading\n---\n"
                "<!-- bpc.manage:section id=sec locked=false -->\n\n## Sec\n\nX\n",
                2,
                "heading",
            ),
            (
                "---\nid: stray-close\n---\n"
                "<!-- /bpc.manage:section -->\nBody.\n",
                2,
                "close marker",
            ),
            (
                "---\nid: lock-clash\nlocked: true\n---\n"
                "<!-- bpc.manage:section id=sec locked=false -->\n## Sec\n\nX\n",
                2,
                "contradictory lock metadata",
            ),
            (
                "---\nid: bad-close\n---\n"
                "<!-- bpc.manage:section id=sec locked=false -->\n## Sec\n\nX\n"
                "<!-- /bpc.manage:section extra -->\n",
                2,
                "malformed section marker",
            ),
        ]
        for text, expected_code, needle in cases:
            with self.subTest(needle=needle):
                ws = Workspace(self)
                ws.write_local("frag.md", text)
                ws.manifest = base_manifest(includes=["local:frag.md"])
                ws.setup_files()
                proc = run_cli(ws.compile_args("validate"))
                self.assertEqual(proc.returncode, expected_code, proc.stderr)
                self.assertIn(needle, proc.stderr)

    def test_fenced_code_is_not_parsed_as_metadata(self):
        ws = Workspace(self)
        ws.write_local(
            "fenced.md",
            "---\nid: fenced-frag\n---\n"
            "<!-- bpc.manage:section id=body locked=false -->\n"
            "## Body\n\n"
            "```md\n"
            "## Not a heading\n"
            "<!-- bpc.manage:section id=inside locked=true -->\n"
            "```\n"
            "still in body\n\n"
            "## Next\n\n"
            "Outside section.\n",
        )
        ws.write_local(
            "patch.md", "---\nid: body-patch\n---\n## Body\n\nPatched body.\n"
        )
        ws.manifest = base_manifest(
            includes=["local:fenced.md"],
            overrides=[
                {
                    "target": "fenced-frag#body",
                    "with": "local:patch.md",
                    "reason": "replace body section",
                }
            ],
        )
        ws.setup_files()
        out = ws.root / "out.md"
        proc = run_cli(ws.compile_args("build") + ["--out", str(out)])
        self.assertEqual(proc.returncode, 0, proc.stderr)
        text = out.read_text(encoding="utf-8")
        self.assertIn("Patched body.", text)
        self.assertNotIn("still in body", text)
        self.assertIn("Outside section.", text)


class BuildAndDiffTests(unittest.TestCase):
    def test_build_deterministic_bytes_and_summary(self):
        ws = Workspace(self)
        ws.setup_files()
        out1 = ws.root / "out1.md"
        out2 = ws.root / "out2.md"
        first = run_cli(ws.compile_args("build") + ["--out", str(out1)])
        second = run_cli(ws.compile_args("build") + ["--out", str(out2)])
        self.assertEqual(first.returncode, 0, first.stderr)
        self.assertEqual(second.returncode, 0, second.stderr)
        self.assertEqual(out1.read_bytes(), out2.read_bytes())
        summary1 = parse_summary(first.stdout)
        summary2 = parse_summary(second.stdout)
        self.assertEqual(summary1["bundle_sha256"], summary2["bundle_sha256"])
        self.assertEqual(
            summary1["bundle_sha256"],
            hashlib.sha256(out1.read_bytes()).hexdigest(),
        )
        self.assertEqual(int(summary1["chars"]), len(out1.read_text(encoding="utf-8")))
        self.assertEqual(
            int(summary1["estimated_tokens"]),
            math.ceil(int(summary1["chars"]) / 4),
        )
        self.assertEqual(list(ws.root.glob(".*.tmp")), [])
        data = out1.read_bytes()
        self.assertFalse(data.startswith(b"\xef\xbb\xbf"))
        self.assertNotIn(b"\r", data)

    def test_build_warn_only_and_exact_boundaries(self):
        ws = Workspace(self)
        ws.write_local(
            "body.md",
            "---\nid: body-frag\n---\n",
        )
        body = ws.deploy_dir / "body.md"
        # Compiled text is body + trailing newline, so N chars in body -> N+1 chars.
        body.write_text("---\nid: body-frag\n---\n" + "A" * 499 + "\n", encoding="utf-8")
        ws.manifest = base_manifest(
            includes=["local:body.md"],
            budget={"warn_chars": 500, "max_chars": 1000},
        )
        ws.setup_files()
        out = ws.root / "out.md"
        proc = run_cli(ws.compile_args("build") + ["--out", str(out)])
        self.assertEqual(proc.returncode, 0, proc.stderr)
        summary = parse_summary(proc.stdout)
        self.assertEqual(int(summary["chars"]), 500)
        self.assertEqual(summary["budget"], "ok")
        self.assertNotIn("WARNING", proc.stderr)

        body.write_text("---\nid: body-frag\n---\n" + "A" * 500 + "\n", encoding="utf-8")
        proc_warn = run_cli(ws.compile_args("build") + ["--out", str(out)])
        self.assertEqual(proc_warn.returncode, 0, proc_warn.stderr)
        summary_warn = parse_summary(proc_warn.stdout)
        self.assertEqual(int(summary_warn["chars"]), 501)
        self.assertEqual(summary_warn["budget"], "warn")
        self.assertIn("WARNING", proc_warn.stderr)

        # Default max_chars=3800 boundary: 3799 body chars -> 3800 compiled.
        body.write_text("---\nid: body-frag\n---\n" + "A" * 3799 + "\n", encoding="utf-8")
        ws.manifest = base_manifest(includes=["local:body.md"])
        ws.write_manifest()
        out_max = ws.root / "out-max.md"
        ok = run_cli(ws.compile_args("build") + ["--out", str(out_max)])
        self.assertEqual(ok.returncode, 0, ok.stderr)
        self.assertEqual(len(out_max.read_text(encoding="utf-8")), 3800)

        body.write_text("---\nid: body-frag\n---\n" + "A" * 3800 + "\n", encoding="utf-8")
        sentinel = ws.root / "out-max.md"
        sentinel.write_text("sentinel\n", encoding="utf-8")
        fail = run_cli(ws.compile_args("build") + ["--out", str(sentinel)])
        self.assertEqual(fail.returncode, 1)
        self.assertIn("max_chars", fail.stderr)
        self.assertEqual(sentinel.read_text(encoding="utf-8"), "sentinel\n")
        self.assertEqual(list(ws.root.glob(".*.tmp")), [])

    def test_build_refuses_output_inside_public_repo(self):
        ws = Workspace(self)
        ws.setup_files()
        target = ROOT / "extensions" / "bpc.manage" / "should-not-exist.md"
        try:
            proc = run_cli(ws.compile_args("build") + ["--out", str(target)])
            self.assertEqual(proc.returncode, 2)
            self.assertIn("public repository", proc.stderr)
            self.assertFalse(target.exists())
        finally:
            if target.exists():
                target.unlink()

    def test_build_out_symlink_loop_fails_controlled_no_artifact(self):
        ws = Workspace(self)
        ws.setup_files()

        loop_dir = ws.root / "out-loop"
        os.symlink("out-loop", loop_dir)
        out = loop_dir / "out.md"
        proc = run_cli(ws.compile_args("build") + ["--out", str(out)])
        self.assertEqual(proc.returncode, 2)
        self.assertIn("bpc.manage: error:", proc.stderr)
        self.assertNotIn("Traceback", proc.stderr)
        self.assertFalse(os.path.exists(out))
        self.assertEqual(list(ws.root.glob(".*.tmp")), [])

        loop_file = ws.root / "out-loop-file.md"
        os.symlink("out-loop-file.md", loop_file)
        proc_file = run_cli(ws.compile_args("build") + ["--out", str(loop_file)])
        self.assertEqual(proc_file.returncode, 2)
        self.assertIn("bpc.manage: error:", proc_file.stderr)
        self.assertNotIn("Traceback", proc_file.stderr)
        self.assertEqual(list(ws.root.glob(".*.tmp")), [])

    def test_build_lead_missing_fails_without_output(self):
        ws = Workspace(self)
        profile = base_profile()
        del profile["lead"]
        ws.profile = profile
        ws.manifest = base_manifest(
            role="lead",
            bot_id="lead-one",
            includes=["builtin:templates/roles/lead.md"],
        )
        ws.setup_files()
        out = ws.root / "lead.md"
        proc = run_cli(ws.compile_args("build") + ["--out", str(out)])
        self.assertEqual(proc.returncode, 1)
        self.assertFalse(out.exists())

    def test_diff_file_pair_and_compiled_snapshot(self):
        ws = Workspace(self)
        ws.setup_files()
        out = ws.root / "compiled.md"
        build = run_cli(ws.compile_args("build") + ["--out", str(out)])
        self.assertEqual(build.returncode, 0, build.stderr)

        same = run_cli(ws.compile_args("diff") + ["--against", str(out)])
        self.assertEqual(same.returncode, 0, same.stderr)
        self.assertIn("diff: identical", same.stdout)

        changed = ws.root / "changed.md"
        changed.write_text(
            out.read_text(encoding="utf-8") + "extra line\n", encoding="utf-8"
        )
        drift = run_cli(ws.compile_args("diff") + ["--against", str(changed)])
        self.assertEqual(drift.returncode, 1)
        self.assertIn("-extra line", drift.stdout)
        self.assertIn("diff: changed", drift.stdout)

        missing = run_cli(
            ws.compile_args("diff") + ["--against", str(ws.root / "nope.md")]
        )
        self.assertEqual(missing.returncode, 2)

        a = ws.root / "a.md"
        b = ws.root / "b.md"
        a.write_text("one\ntwo\n", encoding="utf-8")
        b.write_text("one\nthree\n", encoding="utf-8")
        pair_same = run_cli(
            ["diff", "--left", str(a), "--right", str(a)]
        )
        self.assertEqual(pair_same.returncode, 0)
        pair_changed = run_cli(
            ["diff", "--left", str(a), "--right", str(b)]
        )
        self.assertEqual(pair_changed.returncode, 1)
        self.assertIn("-two", pair_changed.stdout)
        self.assertIn("+three", pair_changed.stdout)
        pair_missing = run_cli(
            ["diff", "--left", str(a), "--right", str(ws.root / "missing")]
        )
        self.assertEqual(pair_missing.returncode, 2)

        # Content lines that look like diff headers must still be counted.
        c = ws.root / "c.md"
        d = ws.root / "d.md"
        c.write_text("--removed\n", encoding="utf-8")
        d.write_text("++added\n", encoding="utf-8")
        weird = run_cli(["diff", "--left", str(c), "--right", str(d)])
        self.assertEqual(weird.returncode, 1)
        self.assertIn("added=1 removed=1", weird.stdout)


class FakeHostServer:
    """Local fake Codync host implementing only the public updateBot API."""

    def __init__(self, db_path: Path, bot_id: str, token: str, mode: str = "ok"):
        self.db_path = db_path
        self.bot_id = bot_id
        self.token = token
        self.mode = mode
        self.requests = []
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                return

            def do_POST(self):
                length = int(self.headers.get("Content-Length", "0") or "0")
                raw = self.rfile.read(length)
                try:
                    body = json.loads(raw.decode("utf-8")) if raw else {}
                except Exception:
                    body = None
                outer.requests.append(
                    {
                        "path": self.path,
                        "authorization": self.headers.get("Authorization"),
                        "body": body,
                    }
                )
                if self.path != "/api/updateBot":
                    self.send_response(404)
                    self.end_headers()
                    self.wfile.write(b"not found")
                    return
                if outer.mode == "error":
                    self.send_response(500)
                    self.end_headers()
                    self.wfile.write(b"boom")
                    return
                if outer.mode == "token_echo":
                    self.send_response(500)
                    self.end_headers()
                    self.wfile.write(("failed for " + outer.token).encode("utf-8"))
                    return
                if outer.mode == "redirect":
                    self.send_response(302)
                    self.send_header("Location", "/api/other")
                    self.end_headers()
                    return
                if outer.mode == "truncated":
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", "100")
                    self.end_headers()
                    self.wfile.write(b"short")
                    return
                description = (body or {}).get("description", "")
                if not isinstance(description, str) or len(description) > 4000:
                    self.send_response(400)
                    self.end_headers()
                    self.wfile.write(b"too long")
                    return
                if outer.mode in ("delete_row", "corrupt_config"):
                    outer._mutate_db_after_write()
                elif outer.mode == "mismatch":
                    outer._update_db(description + " [different]")
                elif outer.mode != "no_store":
                    outer._update_db(description)
                answer = {"ok": True, "bot": {"description": description}}
                payload = json.dumps(answer).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.thread = threading.Thread(
            target=self.server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True
        )

    def _mutate_db_after_write(self):
        conn = sqlite3.connect(str(self.db_path))
        try:
            if self.mode == "delete_row":
                conn.execute("delete from bots where id = ?", (self.bot_id,))
            else:
                conn.execute(
                    "update bots set config = '{bad json' where id = ?",
                    (self.bot_id,),
                )
            conn.commit()
        finally:
            conn.close()

    def _update_db(self, description: str):
        conn = sqlite3.connect(str(self.db_path))
        try:
            row = conn.execute(
                "select config from bots where id = ?", (self.bot_id,)
            ).fetchone()
            config = json.loads(row[0]) if row and row[0] else {}
            config["description"] = description
            conn.execute(
                "update bots set config = ? where id = ?",
                (json.dumps(config), self.bot_id),
            )
            conn.commit()
        finally:
            conn.close()

    @property
    def port(self) -> int:
        return self.server.server_address[1]

    def start(self):
        self.thread.start()
        return self

    def stop(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=5)


def build_compiled(ws: Workspace) -> str:
    out = ws.root / "expected.md"
    proc = run_cli(ws.compile_args("build") + ["--out", str(out)])
    if proc.returncode != 0:
        raise AssertionError(proc.stderr)
    return out.read_text(encoding="utf-8")


def make_live_ws(testcase, target="bot-1"):
    ws = Workspace(testcase)
    ws.manifest = base_manifest(deploy={"target": target, "via": "updateBot"})
    ws.setup_files()
    return ws


class LiveTests(unittest.TestCase):
    def test_check_live_match_drift_and_no_token_output(self):
        ws = make_live_ws(self)
        expected = build_compiled(ws)
        token = "secret-live-token-123"
        home = ws.root / "codync-home"
        db_path = write_fake_host(
            home,
            [
                {
                    "id": "bot-1",
                    "config": {
                        "name": "Example Worker One",
                        "description": expected,
                    },
                }
            ],
            token=token,
        )
        env = {"CODYNC_HOME": str(home)}
        match = run_cli(ws.compile_args("check-live"), env=env)
        self.assertEqual(match.returncode, 0, match.stderr)
        self.assertIn("check-live: match", match.stdout)
        self.assertIn("bot_id=bot-1", match.stdout)
        self.assertNotIn(token, match.stdout + match.stderr)

        conn = sqlite3.connect(str(db_path))
        try:
            row = conn.execute(
                "select config from bots where id = 'bot-1'"
            ).fetchone()
            config = json.loads(row[0])
            config["description"] = "drifted live text"
            conn.execute(
                "update bots set config = ? where id = 'bot-1'",
                (json.dumps(config),),
            )
            conn.commit()
        finally:
            conn.close()
        drift = run_cli(ws.compile_args("check-live"), env=env)
        self.assertEqual(drift.returncode, 1)
        self.assertIn("check-live: drift", drift.stdout)
        self.assertIn("expected_sha256=", drift.stdout)
        self.assertIn("live_sha256=", drift.stdout)
        self.assertNotIn(token, drift.stdout + drift.stderr)

    def test_check_live_undecidable_cases_exit2(self):
        token = "secret-live-token-456"

        def run_case(ws, bots, include_token=True, include_db=True):
            home = ws.root / "codync-home"
            home.mkdir(exist_ok=True)
            if include_token:
                (home / "token").write_text(token + "\n", encoding="utf-8")
            if include_db:
                write_fake_host(home, bots, token=token)
            return run_cli(ws.compile_args("check-live"), env={"CODYNC_HOME": str(home)})

        ws = make_live_ws(self)
        proc = run_case(ws, [], include_token=False)
        self.assertEqual(proc.returncode, 2)
        self.assertNotIn(token, proc.stdout + proc.stderr)

        ws = make_live_ws(self)
        proc = run_case(ws, [], include_token=True, include_db=False)
        self.assertEqual(proc.returncode, 2)
        self.assertNotIn(token, proc.stdout + proc.stderr)

        ws = make_live_ws(self)
        proc = run_case(ws, [{"id": "other", "config": {"name": "Other"}}])
        self.assertEqual(proc.returncode, 2)
        self.assertIn("no live bot", proc.stderr)

        ws = make_live_ws(self, target="Dup Name")
        proc = run_case(
            ws,
            [
                {"id": "bot-a", "config": {"name": "Dup Name", "description": "a"}},
                {"id": "bot-b", "config": {"name": "Dup Name", "description": "b"}},
            ],
        )
        self.assertEqual(proc.returncode, 2)
        self.assertIn("ambiguous", proc.stderr)

        ws = make_live_ws(self)
        proc = run_case(
            ws,
            [
                {
                    "id": "bot-1",
                    "deleted": 1,
                    "config": {"name": "Example Worker One", "description": ""},
                }
            ],
        )
        self.assertEqual(proc.returncode, 2)
        self.assertIn("deleted", proc.stderr)

        ws = make_live_ws(self)
        proc = run_case(
            ws,
            [{"id": "bot-1", "config": {"kind": "group", "name": "Group"}}],
        )
        self.assertEqual(proc.returncode, 2)
        self.assertIn("group", proc.stderr)

        ws = make_live_ws(self)
        home = ws.root / "codync-home"
        db_path = write_fake_host(
            home,
            [{"id": "bot-1", "config": {"name": "Example Worker One"}}],
            token=token,
        )
        conn = sqlite3.connect(str(db_path))
        try:
            conn.execute(
                "update bots set config = '{bad json' where id = 'bot-1'"
            )
            conn.commit()
        finally:
            conn.close()
        proc = run_cli(
            ws.compile_args("check-live"), env={"CODYNC_HOME": str(home)}
        )
        self.assertEqual(proc.returncode, 2)
        self.assertIn("malformed", proc.stderr)
        self.assertNotIn(token, proc.stdout + proc.stderr)

    def test_check_live_invalid_utf8_token_exit2(self):
        ws = make_live_ws(self)
        home = ws.root / "codync-home"
        write_fake_host(
            home,
            [{"id": "bot-1", "config": {"name": "Example Worker One"}}],
            token="ignored",
        )
        (home / "token").write_bytes(b"\xff\xfe")
        proc = run_cli(ws.compile_args("check-live"), env={"CODYNC_HOME": str(home)})
        self.assertEqual(proc.returncode, 2)
        self.assertIn("token", proc.stderr)
        self.assertNotIn("Traceback", proc.stderr)

    def test_check_live_target_by_name(self):
        ws = make_live_ws(self, target="Example Worker One")
        expected = build_compiled(ws)
        home = ws.root / "codync-home"
        write_fake_host(
            home,
            [
                {
                    "id": "bot-1",
                    "config": {"name": "Example Worker One", "description": expected},
                }
            ],
            token="fake-name-token",
        )
        proc = run_cli(ws.compile_args("check-live"), env={"CODYNC_HOME": str(home)})
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("bot_id=bot-1", proc.stdout)

    def test_diff_live_mode(self):
        ws = make_live_ws(self)
        expected = build_compiled(ws)
        home = ws.root / "codync-home"
        db_path = write_fake_host(
            home,
            [
                {
                    "id": "bot-1",
                    "config": {"name": "Example Worker One", "description": expected},
                }
            ],
            token="fake-diff-token",
        )
        env = {"CODYNC_HOME": str(home)}
        same = run_cli(ws.compile_args("diff") + ["--live"], env=env)
        self.assertEqual(same.returncode, 0, same.stderr)
        self.assertIn("diff: identical", same.stdout)

        conn = sqlite3.connect(str(db_path))
        try:
            conn.execute(
                "update bots set config = ? where id = 'bot-1'",
                (
                    json.dumps(
                        {"name": "Example Worker One", "description": "live drift"}
                    ),
                ),
            )
            conn.commit()
        finally:
            conn.close()
        drift = run_cli(ws.compile_args("diff") + ["--live"], env=env)
        self.assertEqual(drift.returncode, 1)
        self.assertIn("diff: changed", drift.stdout)
        self.assertIn("+## Identity anchor", drift.stdout)


class ApplyTests(unittest.TestCase):
    def _pair(self, mode="ok"):
        ws = make_live_ws(self)
        token = "secret-apply-token-789"
        home = ws.root / "codync-home"
        db_path = write_fake_host(
            home,
            [
                {
                    "id": "bot-1",
                    "config": {
                        "name": "Example Worker One",
                        "description": "old standing instructions",
                    },
                }
            ],
            token=token,
        )
        server = FakeHostServer(db_path, "bot-1", token, mode=mode).start()
        self.addCleanup(server.stop)
        env = {
            "CODYNC_HOME": str(home),
            "CODYNC_PORT": str(server.port),
        }
        return ws, home, db_path, server, token, env

    def test_apply_success_snapshot_readback_and_only_updatebot(self):
        ws, _home, db_path, server, token, env = self._pair()
        expected = build_compiled(ws)
        env["HTTP_PROXY"] = "http://127.0.0.1:1"
        proc = run_cli(
            ws.compile_args("apply") + ["--state-dir", str(ws.state_dir)],
            env=env,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(len(server.requests), 1)
        request = server.requests[0]
        self.assertEqual(request["path"], "/api/updateBot")
        self.assertEqual(request["authorization"], "Bearer " + token)
        self.assertEqual(request["body"]["id"], "bot-1")
        self.assertEqual(request["body"]["description"], expected)
        self.assertEqual(read_bot_description(db_path, "bot-1"), expected)
        self.assertIn("apply: updated", proc.stdout)
        self.assertNotIn(token, proc.stdout + proc.stderr)

        snapshots = sorted(ws.state_dir.glob("snapshot-*.json"))
        self.assertEqual(len(snapshots), 1)
        snapshot = json.loads(snapshots[0].read_text(encoding="utf-8"))
        self.assertEqual(snapshot["schema"], "bpc.manage/rollback/v1")
        self.assertEqual(snapshot["bot_id"], "bot-1")
        self.assertEqual(snapshot["previous_description"], "old standing instructions")
        self.assertEqual(
            snapshot["previous_sha256"],
            hashlib.sha256(b"old standing instructions").hexdigest(),
        )
        self.assertEqual(
            snapshot["compiled_sha256"],
            hashlib.sha256(expected.encode("utf-8")).hexdigest(),
        )
        if os.name == "posix":
            self.assertEqual(stat.S_IMODE(snapshots[0].stat().st_mode), 0o600)
            self.assertEqual(stat.S_IMODE(ws.state_dir.stat().st_mode), 0o700)
        self.assertEqual(list(ws.state_dir.glob(".snapshot-*.tmp")), [])

    def test_apply_dry_run_no_request_no_snapshot(self):
        ws, _home, db_path, server, _token, env = self._pair()
        proc = run_cli(
            ws.compile_args("apply")
            + ["--dry-run", "--state-dir", str(ws.state_dir)],
            env=env,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("apply: dry-run", proc.stdout)
        self.assertEqual(server.requests, [])
        self.assertFalse(ws.state_dir.exists())
        self.assertEqual(
            read_bot_description(db_path, "bot-1"), "old standing instructions"
        )

    def test_apply_already_matches_no_request(self):
        ws = make_live_ws(self)
        expected = build_compiled(ws)
        token = "secret-already-token"
        home = ws.root / "codync-home"
        db_path = write_fake_host(
            home,
            [
                {
                    "id": "bot-1",
                    "config": {
                        "name": "Example Worker One",
                        "description": expected,
                    },
                }
            ],
            token=token,
        )
        server = FakeHostServer(db_path, "bot-1", token, mode="ok").start()
        self.addCleanup(server.stop)
        env = {"CODYNC_HOME": str(home), "CODYNC_PORT": str(server.port)}
        proc = run_cli(
            ws.compile_args("apply") + ["--state-dir", str(ws.state_dir)],
            env=env,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("already matches", proc.stdout)
        self.assertEqual(server.requests, [])
        self.assertFalse(ws.state_dir.exists())

    def test_apply_http_error_exit2_snapshot_written_no_change(self):
        ws, _home, db_path, server, token, env = self._pair(mode="error")
        proc = run_cli(
            ws.compile_args("apply") + ["--state-dir", str(ws.state_dir)],
            env=env,
        )
        self.assertEqual(proc.returncode, 2)
        self.assertEqual(len(server.requests), 1)
        self.assertEqual(server.requests[0]["path"], "/api/updateBot")
        self.assertEqual(
            read_bot_description(db_path, "bot-1"), "old standing instructions"
        )
        snapshots = list(ws.state_dir.glob("snapshot-*.json"))
        self.assertEqual(len(snapshots), 1)
        self.assertNotIn(token, proc.stdout + proc.stderr)

    def test_apply_token_echo_is_redacted(self):
        ws, _home, _db_path, server, token, env = self._pair(mode="token_echo")
        proc = run_cli(
            ws.compile_args("apply") + ["--state-dir", str(ws.state_dir)],
            env=env,
        )
        self.assertEqual(proc.returncode, 2)
        self.assertIn("[REDACTED]", proc.stderr)
        self.assertNotIn(token, proc.stdout + proc.stderr)
        self.assertEqual(len(server.requests), 1)

    def test_apply_redirect_not_followed(self):
        ws, _home, _db_path, server, _token, env = self._pair(mode="redirect")
        proc = run_cli(
            ws.compile_args("apply") + ["--state-dir", str(ws.state_dir)],
            env=env,
        )
        self.assertEqual(proc.returncode, 2)
        self.assertEqual(len(server.requests), 1)
        self.assertEqual(server.requests[0]["path"], "/api/updateBot")

    def test_apply_readback_mismatch_exit1(self):
        ws, _home, db_path, server, _token, env = self._pair(mode="mismatch")
        proc = run_cli(
            ws.compile_args("apply") + ["--state-dir", str(ws.state_dir)],
            env=env,
        )
        self.assertEqual(proc.returncode, 1)
        self.assertIn("readback mismatch", proc.stderr)
        self.assertIn("rollback snapshot", proc.stderr)
        self.assertNotEqual(
            read_bot_description(db_path, "bot-1"), "old standing instructions"
        )
        self.assertEqual(len(server.requests), 1)

    def test_apply_readback_db_failure_fails_closed_exit2(self):
        for mode, needle in (
            ("delete_row", "cannot read back"),
            ("corrupt_config", "malformed"),
        ):
            with self.subTest(mode=mode):
                ws, _home, _db_path, server, _token, env = self._pair(mode=mode)
                proc = run_cli(
                    ws.compile_args("apply") + ["--state-dir", str(ws.state_dir)],
                    env=env,
                )
                self.assertEqual(proc.returncode, 2, proc.stderr)
                self.assertIn(needle, proc.stderr)
                self.assertNotIn("Traceback", proc.stderr)
                self.assertEqual(len(server.requests), 1)

    def test_apply_no_store_readback_mismatch_exit1(self):
        ws, _home, db_path, server, _token, env = self._pair(mode="no_store")
        proc = run_cli(
            ws.compile_args("apply") + ["--state-dir", str(ws.state_dir)],
            env=env,
        )
        self.assertEqual(proc.returncode, 1)
        self.assertIn("readback mismatch", proc.stderr)
        self.assertEqual(
            read_bot_description(db_path, "bot-1"), "old standing instructions"
        )
        self.assertEqual(len(server.requests), 1)

    def test_apply_truncated_http_response_exit2(self):
        ws, _home, _db_path, server, _token, env = self._pair(mode="truncated")
        proc = run_cli(
            ws.compile_args("apply") + ["--state-dir", str(ws.state_dir)],
            env=env,
        )
        self.assertEqual(proc.returncode, 2)
        self.assertNotIn("Traceback", proc.stderr)
        self.assertEqual(len(server.requests), 1)

    def test_apply_validation_and_over_budget_no_request(self):
        ws = make_live_ws(self)
        ws.write_local(
            "body.md",
            "---\nid: body-frag\n---\n" + "A" * 3800 + "\n",
        )
        ws.manifest["includes"] = ["local:body.md"]
        ws.write_manifest()
        token = "secret-over-token"
        home = ws.root / "codync-home"
        db_path = write_fake_host(
            home,
            [{"id": "bot-1", "config": {"name": "Example Worker One"}}],
            token=token,
        )
        server = FakeHostServer(db_path, "bot-1", token, mode="ok").start()
        self.addCleanup(server.stop)
        env = {"CODYNC_HOME": str(home), "CODYNC_PORT": str(server.port)}
        proc = run_cli(
            ws.compile_args("apply") + ["--state-dir", str(ws.state_dir)],
            env=env,
        )
        self.assertEqual(proc.returncode, 1)
        self.assertEqual(server.requests, [])
        self.assertFalse(ws.state_dir.exists())

        ws.write_local("bad.md", "---\nid: bad-frag\n---\n{{unknown.var}}\n")
        ws.manifest["includes"] = ["local:bad.md"]
        ws.write_manifest()
        proc2 = run_cli(
            ws.compile_args("apply") + ["--state-dir", str(ws.state_dir)],
            env=env,
        )
        self.assertEqual(proc2.returncode, 1)
        self.assertEqual(server.requests, [])
        self.assertFalse(ws.state_dir.exists())

    def test_apply_missing_token_exit2_no_request(self):
        ws, home, _db_path, server, _token, env = self._pair()
        (home / "token").unlink()
        proc = run_cli(
            ws.compile_args("apply") + ["--state-dir", str(ws.state_dir)],
            env=env,
        )
        self.assertEqual(proc.returncode, 2)
        self.assertEqual(server.requests, [])
        self.assertFalse(ws.state_dir.exists())

    def test_apply_refuses_state_dir_inside_public_repo(self):
        ws, _home, _db_path, server, _token, env = self._pair()
        bad_dir = ROOT / "extensions" / "bpc.manage" / "state-should-not-exist"
        try:
            proc = run_cli(
                ws.compile_args("apply") + ["--state-dir", str(bad_dir)],
                env=env,
            )
            self.assertEqual(proc.returncode, 2)
            self.assertIn("public repository", proc.stderr)
            self.assertEqual(server.requests, [])
            self.assertFalse(bad_dir.exists())
        finally:
            if bad_dir.exists():
                shutil.rmtree(bad_dir, ignore_errors=True)

    def test_apply_state_dir_symlink_loop_exit2_no_request(self):
        ws, _home, db_path, server, _token, env = self._pair()
        loop_dir = ws.root / "state-loop"
        os.symlink("state-loop", loop_dir)
        proc = run_cli(
            ws.compile_args("apply") + ["--state-dir", str(loop_dir)],
            env=env,
        )
        self.assertEqual(proc.returncode, 2)
        self.assertIn("bpc.manage: error:", proc.stderr)
        self.assertNotIn("Traceback", proc.stderr)
        self.assertEqual(server.requests, [])
        self.assertEqual(
            read_bot_description(db_path, "bot-1"), "old standing instructions"
        )
        self.assertTrue(os.path.islink(loop_dir))
        self.assertEqual(list(ws.root.glob(".*.tmp")), [])



def on_demand_ws(testcase, install_root=None):
    ws = Workspace(testcase)
    if install_root is not None:
        ws.install_root = install_root
    ws.write_local("on_demand/deep-review.md", "# Deep review\n\nCheck evidence first.\n")
    ws.manifest = base_manifest(
        on_demand=[
            {
                "id": "deep-review",
                "ref": "local:on_demand/deep-review.md",
                "triggers": ["deep review", "verification plan"],
                "summary": "Deeper review checklist.",
            }
        ]
    )
    ws.setup_files()
    return ws


class OnDemandTests(unittest.TestCase):
    def test_compiled_output_has_no_dangling_pointers(self):
        ws = on_demand_ws(self)
        install = run_cli(ws.compile_args("install-on-demand"))
        self.assertEqual(install.returncode, 0, install.stderr)
        self.assertIn("installed id=deep-review", install.stdout)
        installed = ws.install_root / "bpc.manage" / "on_demand" / "deep-review.md"
        self.assertTrue(installed.is_file())
        self.assertEqual(
            installed.read_text(encoding="utf-8"),
            "# Deep review\n\nCheck evidence first.\n",
        )
        if os.name == "posix":
            self.assertEqual(stat.S_IMODE(installed.stat().st_mode), 0o444)

        out = ws.root / "out.md"
        build = run_cli(ws.compile_args("build") + ["--out", str(out)])
        self.assertEqual(build.returncode, 0, build.stderr)
        text = out.read_text(encoding="utf-8")
        self.assertIn(str(installed), text)
        self.assertIn("deep-review: triggers [deep review, verification plan]", text)
        self.assertNotIn("local:", text)
        self.assertNotIn("builtin:", text)
        self.assertIn("on_demand=1", run_cli(ws.compile_args("validate")).stdout)

    def test_install_on_demand_read_only_hash_drift(self):
        ws = on_demand_ws(self)
        dry = run_cli(ws.compile_args("install-on-demand") + ["--dry-run"])
        self.assertEqual(dry.returncode, 0, dry.stderr)
        self.assertIn("install-on-demand: dry-run", dry.stdout)
        self.assertFalse(ws.install_root.exists())
        self.assertEqual(run_cli(ws.compile_args("validate")).returncode, 1)

        install = run_cli(ws.compile_args("install-on-demand"))
        self.assertEqual(install.returncode, 0, install.stderr)
        self.assertIn("installed=", install.stdout)
        again = run_cli(ws.compile_args("install-on-demand"))
        self.assertEqual(again.returncode, 0, again.stderr)
        self.assertIn("unchanged id=deep-review", again.stdout)
        self.assertEqual(run_cli(ws.compile_args("validate")).returncode, 0)

        installed = ws.install_root / "bpc.manage" / "on_demand" / "deep-review.md"
        # Source drift is detected by validate and check-live.
        source = ws.deploy_dir / "on_demand" / "deep-review.md"
        original = source.read_text(encoding="utf-8")
        source.write_text(original + "changed source\n", encoding="utf-8")
        drift = run_cli(ws.compile_args("validate"))
        self.assertEqual(drift.returncode, 1)
        self.assertIn("hash mismatch", drift.stderr)
        home = ws.root / "codync-home"
        write_fake_host(
            home,
            [{"id": "worker-one", "config": {"name": "Example Worker One", "description": "x"}}],
            token="fake-od-token",
        )
        self.assertEqual(
            run_cli(ws.compile_args("check-live"), env={"CODYNC_HOME": str(home)}).returncode,
            1,
        )
        source.write_text(original, encoding="utf-8")
        self.assertEqual(run_cli(ws.compile_args("validate")).returncode, 0)

        # Tampering with installed target is detected (writable or hash drift).
        if os.name == "posix":
            os.chmod(installed, 0o644)
        installed.write_text("tampered\n", encoding="utf-8")
        tampered = run_cli(ws.compile_args("validate"))
        self.assertEqual(tampered.returncode, 1)
        if os.name == "posix":
            os.chmod(installed, 0o444)
        tampered_mode = run_cli(ws.compile_args("validate"))
        self.assertEqual(tampered_mode.returncode, 1)
        self.assertIn("hash mismatch", tampered_mode.stderr)
        self.assertIn("installed_sha256=", tampered_mode.stderr)

        installed.unlink()
        missing = run_cli(ws.compile_args("validate"))
        self.assertEqual(missing.returncode, 1)
        self.assertIn("not installed", missing.stderr)

    def test_install_on_demand_security_refusals(self):
        ws = on_demand_ws(self)
        bad_root = ROOT / "extensions" / "bpc.manage" / "bad-install-root"
        try:
            proc = run_cli(ws.compile_args("install-on-demand") + [])
            # compile_args uses ws.install_root; override with repo path
            proc = run_cli(
                [
                    "install-on-demand",
                    "--profile",
                    str(ws.profile_path),
                    "--manifest",
                    str(ws.manifest_path),
                    "--local-root",
                    str(ws.deploy_dir),
                    "--builtin-root",
                    str(EXT_DIR),
                    "--install-root",
                    str(bad_root),
                ]
            )
            self.assertEqual(proc.returncode, 2)
            self.assertIn("public repository", proc.stderr)
            self.assertFalse(bad_root.exists())
        finally:
            if bad_root.exists():
                shutil.rmtree(bad_root, ignore_errors=True)

        empty_root = ws.root / "empty-install"
        outside = ws.root / "outside-write"
        empty_root.mkdir()
        os.symlink(outside, empty_root / "bpc.manage")
        link = run_cli(
            [
                "install-on-demand",
                "--profile",
                str(ws.profile_path),
                "--manifest",
                str(ws.manifest_path),
                "--local-root",
                str(ws.deploy_dir),
                "--builtin-root",
                str(EXT_DIR),
                "--install-root",
                str(empty_root),
            ]
        )
        self.assertEqual(link.returncode, 2)
        self.assertIn("symlink", link.stderr)
        self.assertNotIn("Traceback", link.stderr)
        self.assertFalse(outside.exists())

        target_root = ws.root / "target-install"
        target_dir = target_root / "bpc.manage" / "on_demand"
        target_dir.mkdir(parents=True)
        victim = ws.root / "victim.md"
        victim.write_text("keep\n", encoding="utf-8")
        os.symlink(victim, target_dir / "deep-review.md")
        link_target = run_cli(
            [
                "install-on-demand",
                "--profile",
                str(ws.profile_path),
                "--manifest",
                str(ws.manifest_path),
                "--local-root",
                str(ws.deploy_dir),
                "--builtin-root",
                str(EXT_DIR),
                "--install-root",
                str(target_root),
            ]
        )
        self.assertEqual(link_target.returncode, 2)
        self.assertIn("symlink", link_target.stderr)
        self.assertEqual(victim.read_text(encoding="utf-8"), "keep\n")

        loop = ws.root / "install-loop"
        os.symlink("install-loop", loop)
        loop_proc = run_cli(
            [
                "install-on-demand",
                "--profile",
                str(ws.profile_path),
                "--manifest",
                str(ws.manifest_path),
                "--local-root",
                str(ws.deploy_dir),
                "--builtin-root",
                str(EXT_DIR),
                "--install-root",
                str(loop),
            ]
        )
        self.assertEqual(loop_proc.returncode, 2)
        self.assertIn("bpc.manage: error:", loop_proc.stderr)
        self.assertNotIn("Traceback", loop_proc.stderr)
        self.assertTrue(os.path.islink(loop))

    def test_on_demand_install_root_resolution(self):
        # Manifest-relative install root.
        ws = on_demand_ws(self)
        ws.manifest["on_demand_install_root"] = "manifest-install"
        ws.write_manifest()
        base_args = [
            "install-on-demand",
            "--profile",
            str(ws.profile_path),
            "--manifest",
            str(ws.manifest_path),
            "--local-root",
            str(ws.deploy_dir),
            "--builtin-root",
            str(EXT_DIR),
        ]
        no_root = run_cli(base_args)
        self.assertEqual(no_root.returncode, 0, no_root.stderr)
        manifest_target = (
            ws.deploy_dir / "manifest-install" / "bpc.manage" / "on_demand" / "deep-review.md"
        )
        self.assertTrue(manifest_target.is_file())

        # Host bot cwd fallback from the read-only DB.
        ws2 = on_demand_ws(self)
        ws2.manifest["deploy"] = {"target": "bot-1", "via": "updateBot"}
        ws2.write_manifest()
        home = ws2.root / "codync-home"
        bot_ws = ws2.root / "bot-workspace"
        bot_ws.mkdir()
        write_fake_host(
            home,
            [{"id": "bot-1", "config": {"name": "Example Worker One", "cwd": str(bot_ws)}}],
            token="fake-od-home",
        )
        from_host = run_cli(
            [
                "install-on-demand",
                "--profile",
                str(ws2.profile_path),
                "--manifest",
                str(ws2.manifest_path),
                "--local-root",
                str(ws2.deploy_dir),
                "--builtin-root",
                str(EXT_DIR),
                "--codync-home",
                str(home),
            ]
        )
        self.assertEqual(from_host.returncode, 0, from_host.stderr)
        self.assertTrue(
            (bot_ws / "bpc.manage" / "on_demand" / "deep-review.md").is_file()
        )

        # No explicit root, no manifest root, no codync home -> exit 2.
        ws3 = on_demand_ws(self)
        missing_root = run_cli(
            [
                "install-on-demand",
                "--profile",
                str(ws3.profile_path),
                "--manifest",
                str(ws3.manifest_path),
                "--local-root",
                str(ws3.deploy_dir),
                "--builtin-root",
                str(EXT_DIR),
            ]
        )
        self.assertEqual(missing_root.returncode, 2)
        self.assertIn("install root", missing_root.stderr)

    def test_on_demand_source_error_classification(self):
        ws = on_demand_ws(self)
        source = ws.deploy_dir / "on_demand" / "deep-review.md"
        source.unlink()
        missing = run_cli(ws.compile_args("install-on-demand"))
        self.assertEqual(missing.returncode, 2)
        self.assertIn("bpc.manage: error:", missing.stderr)
        self.assertIn("dangling fragment reference", missing.stderr)
        self.assertNotIn("Traceback", missing.stderr)
        self.assertFalse(ws.install_root.exists())
        missing_validate = run_cli(ws.compile_args("validate"))
        self.assertEqual(missing_validate.returncode, 2)
        self.assertIn("bpc.manage: error:", missing_validate.stderr)
        self.assertNotIn("Traceback", missing_validate.stderr)
        self.assertFalse(ws.install_root.exists())

        source.mkdir(parents=True)
        directory = run_cli(ws.compile_args("install-on-demand"))
        self.assertEqual(directory.returncode, 2)
        self.assertIn("bpc.manage: error:", directory.stderr)
        self.assertIn("not a file", directory.stderr)
        self.assertNotIn("Traceback", directory.stderr)
        self.assertFalse(ws.install_root.exists())
        source.rmdir()

        source.write_bytes(b"# T\n\n\xff\xfe bad\n")
        bad_unicode = run_cli(ws.compile_args("install-on-demand"))
        self.assertEqual(bad_unicode.returncode, 1)
        self.assertIn("bpc.manage: error:", bad_unicode.stderr)
        self.assertIn("on_demand source is not valid UTF-8", bad_unicode.stderr)
        self.assertNotIn("Traceback", bad_unicode.stderr)
        self.assertFalse(ws.install_root.exists())
        bad_validate = run_cli(ws.compile_args("validate"))
        self.assertEqual(bad_validate.returncode, 1)
        self.assertIn("bpc.manage: error:", bad_validate.stderr)
        self.assertNotIn("Traceback", bad_validate.stderr)
        self.assertFalse(ws.install_root.exists())


class RollbackTests(unittest.TestCase):
    def _pair(self, mode="ok"):
        ws = make_live_ws(self)
        token = "secret-rollback-token-123"
        home = ws.root / "codync-home"
        db_path = write_fake_host(
            home,
            [
                {
                    "id": "bot-1",
                    "config": {
                        "name": "Example Worker One",
                        "description": "original description",
                    },
                }
            ],
            token=token,
        )
        server = FakeHostServer(db_path, "bot-1", token, mode=mode).start()
        self.addCleanup(server.stop)
        env = {"CODYNC_HOME": str(home), "CODYNC_PORT": str(server.port)}
        expected = build_compiled(ws)
        apply = run_cli(
            ws.compile_args("apply") + ["--state-dir", str(ws.state_dir)],
            env=env,
        )
        self.assertEqual(apply.returncode, 0, apply.stderr)
        snapshots = sorted(ws.state_dir.glob("snapshot-*.json"))
        self.assertEqual(len(snapshots), 1)
        return ws, home, db_path, server, token, env, snapshots[0], expected

    def test_rollback_success_and_new_snapshot(self):
        ws, _home, db_path, server, token, env, snap1, expected = self._pair()
        self.assertEqual(read_bot_description(db_path, "bot-1"), expected)
        before_requests = len(server.requests)
        proc = run_cli(
            ["rollback", "--snapshot", str(snap1), "--state-dir", str(ws.state_dir)],
            env=env,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("rollback: restored", proc.stdout)
        self.assertNotIn(token, proc.stdout + proc.stderr)
        self.assertEqual(
            read_bot_description(db_path, "bot-1"), "original description"
        )
        self.assertEqual(len(server.requests), before_requests + 1)
        request = server.requests[-1]
        self.assertEqual(request["path"], "/api/updateBot")
        self.assertEqual(request["authorization"], "Bearer " + token)
        self.assertEqual(request["body"]["id"], "bot-1")
        self.assertEqual(request["body"]["description"], "original description")

        snapshots = sorted(ws.state_dir.glob("snapshot-*.json"))
        self.assertEqual(len(snapshots), 2)
        new_snapshot_path = [path for path in snapshots if path != snap1][0]
        new_snapshot = json.loads(new_snapshot_path.read_text(encoding="utf-8"))
        self.assertEqual(new_snapshot["schema"], "bpc.manage/rollback/v1")
        self.assertEqual(new_snapshot["bot_id"], "bot-1")
        self.assertEqual(new_snapshot["previous_description"], expected)
        self.assertEqual(
            new_snapshot["previous_sha256"],
            hashlib.sha256(expected.encode("utf-8")).hexdigest(),
        )
        self.assertEqual(new_snapshot["compiled_chars"], len("original description"))
        self.assertEqual(
            new_snapshot["compiled_sha256"],
            hashlib.sha256(b"original description").hexdigest(),
        )
        if os.name == "posix":
            self.assertEqual(stat.S_IMODE(new_snapshot_path.stat().st_mode), 0o600)

    def test_rollback_dry_run_no_request_no_snapshot(self):
        ws, _home, db_path, server, _token, env, snap1, expected = self._pair()
        before_requests = len(server.requests)
        before_snapshots = sorted(ws.state_dir.glob("snapshot-*.json"))
        dry = run_cli(
            [
                "rollback",
                "--snapshot",
                str(snap1),
                "--state-dir",
                str(ws.state_dir),
                "--dry-run",
            ],
            env=env,
        )
        self.assertEqual(dry.returncode, 0, dry.stderr)
        self.assertIn("rollback: dry-run", dry.stdout)
        self.assertEqual(len(server.requests), before_requests)
        self.assertEqual(sorted(ws.state_dir.glob("snapshot-*.json")), before_snapshots)
        self.assertEqual(read_bot_description(db_path, "bot-1"), expected)

        restored = run_cli(
            ["rollback", "--snapshot", str(snap1), "--state-dir", str(ws.state_dir)],
            env=env,
        )
        self.assertEqual(restored.returncode, 0, restored.stderr)
        requests_after = len(server.requests)
        snapshots_after = sorted(ws.state_dir.glob("snapshot-*.json"))
        already = run_cli(
            ["rollback", "--snapshot", str(snap1), "--state-dir", str(ws.state_dir)],
            env=env,
        )
        self.assertEqual(already.returncode, 0, already.stderr)
        self.assertIn("rollback: already matches", already.stdout)
        self.assertEqual(len(server.requests), requests_after)
        self.assertEqual(sorted(ws.state_dir.glob("snapshot-*.json")), snapshots_after)

    def test_rollback_rejects_invalid_snapshot(self):
        ws, _home, db_path, server, _token, env, snap1, expected = self._pair()
        before_requests = len(server.requests)
        before_snapshots = sorted(ws.state_dir.glob("snapshot-*.json"))
        good = json.loads(snap1.read_text(encoding="utf-8"))
        cases = []
        bad_json = ws.root / "bad.json"
        bad_json.write_text("{not json", encoding="utf-8")
        cases.append((bad_json, 1, "not valid JSON"))
        wrong_schema = ws.root / "wrong-schema.json"
        data = dict(good)
        data["schema"] = "bpc.manage/rollback/v0"
        wrong_schema.write_text(json.dumps(data), encoding="utf-8")
        cases.append((wrong_schema, 1, "schema"))
        missing = ws.root / "missing-field.json"
        data = dict(good)
        del data["previous_description"]
        missing.write_text(json.dumps(data), encoding="utf-8")
        cases.append((missing, 1, "previous_description"))
        tampered = ws.root / "tampered.json"
        data = dict(good)
        data["previous_sha256"] = "0" * 64
        tampered.write_text(json.dumps(data), encoding="utf-8")
        cases.append((tampered, 1, "previous_sha256 mismatch"))
        chars = ws.root / "bad-chars.json"
        data = dict(good)
        data["previous_chars"] = 1
        chars.write_text(json.dumps(data), encoding="utf-8")
        cases.append((chars, 1, "previous_chars mismatch"))
        cases.append((ws.root / "does-not-exist.json", 2, "not found"))
        for path, code, needle in cases:
            with self.subTest(file=path.name):
                proc = run_cli(
                    [
                        "rollback",
                        "--snapshot",
                        str(path),
                        "--state-dir",
                        str(ws.state_dir),
                    ],
                    env=env,
                )
                self.assertEqual(proc.returncode, code, proc.stderr)
                self.assertIn(needle, proc.stderr)
                self.assertNotIn("Traceback", proc.stderr)
        self.assertEqual(len(server.requests), before_requests)
        self.assertEqual(sorted(ws.state_dir.glob("snapshot-*.json")), before_snapshots)
        self.assertEqual(read_bot_description(db_path, "bot-1"), expected)

    def test_rollback_http_error_exit2_new_snapshot(self):
        ws, _home, db_path, _server, token, _env, snap1, expected = self._pair()
        error_server = FakeHostServer(db_path, "bot-1", token, mode="error").start()
        self.addCleanup(error_server.stop)
        env = {"CODYNC_HOME": str(ws.root / "codync-home"), "CODYNC_PORT": str(error_server.port)}
        proc = run_cli(
            ["rollback", "--snapshot", str(snap1), "--state-dir", str(ws.state_dir)],
            env=env,
        )
        self.assertEqual(proc.returncode, 2)
        self.assertIn("new rollback snapshot", proc.stderr)
        self.assertNotIn(token, proc.stdout + proc.stderr)
        self.assertEqual(len(error_server.requests), 1)
        self.assertEqual(error_server.requests[0]["path"], "/api/updateBot")
        self.assertEqual(read_bot_description(db_path, "bot-1"), expected)
        self.assertEqual(len(list(ws.state_dir.glob("snapshot-*.json"))), 2)

    def test_rollback_readback_mismatch_exit1(self):
        ws, _home, _db_path, _server, token, _env, snap1, _expected = self._pair()
        mismatch_server = FakeHostServer(
            _db_path, "bot-1", token, mode="mismatch"
        ).start()
        self.addCleanup(mismatch_server.stop)
        env = {
            "CODYNC_HOME": str(ws.root / "codync-home"),
            "CODYNC_PORT": str(mismatch_server.port),
        }
        proc = run_cli(
            ["rollback", "--snapshot", str(snap1), "--state-dir", str(ws.state_dir)],
            env=env,
        )
        self.assertEqual(proc.returncode, 1)
        self.assertIn("readback mismatch", proc.stderr)
        self.assertIn("new rollback snapshot", proc.stderr)
        self.assertNotIn(token, proc.stdout + proc.stderr)
        self.assertEqual(len(mismatch_server.requests), 1)

    def test_rollback_token_echo_is_redacted(self):
        ws, _home, db_path, _server, token, _env, snap1, _expected = self._pair()
        echo_server = FakeHostServer(db_path, "bot-1", token, mode="token_echo").start()
        self.addCleanup(echo_server.stop)
        env = {
            "CODYNC_HOME": str(ws.root / "codync-home"),
            "CODYNC_PORT": str(echo_server.port),
        }
        proc = run_cli(
            ["rollback", "--snapshot", str(snap1), "--state-dir", str(ws.state_dir)],
            env=env,
        )
        self.assertEqual(proc.returncode, 2)
        self.assertIn("[REDACTED]", proc.stderr)
        self.assertNotIn(token, proc.stdout + proc.stderr)

    def test_rollback_state_dir_safety(self):
        ws, _home, db_path, server, _token, env, snap1, expected = self._pair()
        before_requests = len(server.requests)
        bad_dir = ROOT / "extensions" / "bpc.manage" / "rollback-should-not-exist"
        try:
            proc = run_cli(
                ["rollback", "--snapshot", str(snap1), "--state-dir", str(bad_dir)],
                env=env,
            )
            self.assertEqual(proc.returncode, 2)
            self.assertIn("public repository", proc.stderr)
            self.assertFalse(bad_dir.exists())
        finally:
            if bad_dir.exists():
                shutil.rmtree(bad_dir, ignore_errors=True)
        loop_dir = ws.root / "rollback-loop"
        os.symlink("rollback-loop", loop_dir)
        loop = run_cli(
            ["rollback", "--snapshot", str(snap1), "--state-dir", str(loop_dir)],
            env=env,
        )
        self.assertEqual(loop.returncode, 2)
        self.assertIn("bpc.manage: error:", loop.stderr)
        self.assertNotIn("Traceback", loop.stderr)
        self.assertEqual(len(server.requests), before_requests)
        self.assertEqual(read_bot_description(db_path, "bot-1"), expected)

    def test_rollback_snapshot_target_lone_surrogate_controlled_exit1(self):
        ws, home, db_path, server, token, env, snap1, expected = self._pair()
        before_requests = len(server.requests)
        before_snapshots = sorted(ws.state_dir.glob("snapshot-*.json"))
        good = json.loads(snap1.read_text(encoding="utf-8"))
        bad = dict(good)
        bad["target"] = "\ud800"
        snap_bad = ws.root / "target-surrogate.json"
        snap_bad.write_text(json.dumps(bad), encoding="utf-8")
        fresh_state = ws.root / "state-not-created"
        proc = run_cli(
            [
                "rollback",
                "--snapshot",
                str(snap_bad),
                "--state-dir",
                str(fresh_state),
            ],
            env=env,
        )
        self.assertEqual(proc.returncode, 1)
        self.assertIn("bpc.manage: error:", proc.stderr)
        self.assertIn("unpaired surrogate", proc.stderr)
        self.assertNotIn("Traceback", proc.stderr)
        self.assertFalse(fresh_state.exists())
        self.assertEqual(len(server.requests), before_requests)
        self.assertEqual(sorted(ws.state_dir.glob("snapshot-*.json")), before_snapshots)
        self.assertEqual(read_bot_description(db_path, "bot-1"), expected)
        self.assertNotIn(token, proc.stdout + proc.stderr)

    def test_rollback_target_bot_id_cross_check_and_unknown_target(self):
        ws = make_live_ws(self)
        token = "secret-crosscheck-token"
        home = ws.root / "codync-home"
        db_path = write_fake_host(
            home,
            [
                {
                    "id": "bot-1",
                    "config": {
                        "name": "Example Worker One",
                        "description": "current",
                    },
                },
                {
                    "id": "bot-2",
                    "config": {
                        "name": "Other Worker",
                        "description": "other current",
                    },
                },
            ],
            token=token,
        )
        server = FakeHostServer(db_path, "bot-1", token).start()
        self.addCleanup(server.stop)
        env = {"CODYNC_HOME": str(home), "CODYNC_PORT": str(server.port)}
        prev = "original description"
        snap_data = {
            "schema": "bpc.manage/rollback/v1",
            "target": "bot-2",
            "bot_id": "bot-1",
            "previous_description": prev,
            "previous_sha256": hashlib.sha256(prev.encode("utf-8")).hexdigest(),
            "previous_chars": len(prev),
            "compiled_chars": len("current"),
            "compiled_sha256": hashlib.sha256(b"current").hexdigest(),
        }
        conflict = ws.root / "conflict.json"
        conflict.write_text(json.dumps(snap_data), encoding="utf-8")
        proc = run_cli(
            [
                "rollback",
                "--snapshot",
                str(conflict),
                "--state-dir",
                str(ws.state_dir),
            ],
            env=env,
        )
        self.assertEqual(proc.returncode, 1)
        self.assertIn("bpc.manage: error:", proc.stderr)
        self.assertIn("bot_id", proc.stderr)
        self.assertNotIn("Traceback", proc.stderr)
        self.assertEqual(len(server.requests), 0)

        snap_data["target"] = "some-other-target"
        unknown = ws.root / "unknown-target.json"
        unknown.write_text(json.dumps(snap_data), encoding="utf-8")
        dry = run_cli(
            [
                "rollback",
                "--snapshot",
                str(unknown),
                "--state-dir",
                str(ws.state_dir),
                "--dry-run",
            ],
            env=env,
        )
        self.assertEqual(dry.returncode, 0, dry.stderr)
        self.assertIn("rollback: dry-run", dry.stdout)
        self.assertEqual(len(server.requests), 0)


def new_shape_profile():
    return {
        "schema": "bpc.manage/v1",
        "organization": {"id": "example-org", "name": "Example Organization"},
        "company": {"id": "example-org", "name": "Example Organization"},
        "companies": [
            {"id": "example-org", "name": "Example Organization"},
            {"id": "example-org-labs", "name": "Example Organization Labs"},
        ],
        "members": {
            "admin-one": {
                "name": "Admin One",
                "title": "Team Administrator",
                "governance_role": "admin",
                "capabilities": [],
                "identity_anchor": "Maintain team configuration.",
            },
            "lead-one": {
                "name": "Lead One",
                "title": "Team Lead",
                "governance_role": "lead",
                "capabilities": [],
                "identity_anchor": "Coordinate bounded work.",
            },
            "worker-code": {
                "name": "Worker Code",
                "title": "Implementation Worker",
                "governance_role": "member",
                "capabilities": ["worker:code"],
                "identity_anchor": "Execute assigned work and report evidence.",
            },
            "lens-verdict": {
                "name": "Lens Verdict",
                "title": "Independent Reviewer",
                "governance_role": "member",
                "capabilities": ["lens:verdict_only"],
                "identity_anchor": "Review independent of the proposer.",
            },
            "worker-design": {
                "name": "Worker Design",
                "title": "Design Worker",
                "governance_role": "member",
                "capabilities": ["worker:design", "lens:direct_patch"],
                "identity_anchor": "Design small verifiable changes.",
            },
        },
        "outreach": {
            "briefing_mode": "dri",
            "allow_cross_group_reach": False,
            "brief_quota_without_boss": 3,
            "strict_workorder": False,
        },
    }


class SchemaUpgradeTests(unittest.TestCase):
    def test_member_profile_compiles_and_selects_templates(self):
        cases = [
            ("admin-one", [], "Own team profile", "admin", "(none)"),
            ("lead-one", [], "Turn goals into bounded tasks", "lead", "(none)"),
            ("worker-code", [], "Execute assigned work directly", "member", "worker:code"),
            ("lens-verdict", [], "Review independently against external criteria", "member", "lens:verdict_only"),
            ("worker-design", [], "Execute assigned work directly", "member", "worker:design, lens:direct_patch"),
            ("worker-design", ["builtin:templates/roles/lens.md"], "Review independently against external criteria", "member", "worker:design, lens:direct_patch"),
        ]
        for bot_id, includes, expected_text, governance, caps in cases:
            with self.subTest(bot_id=bot_id, includes=includes):
                ws = Workspace(self)
                ws.profile = new_shape_profile()
                ws.manifest = base_manifest(
                    role="member",
                    bot_id=bot_id,
                    includes=includes,
                    deploy={"target": bot_id, "via": "updateBot"},
                )
                ws.setup_files()
                out = ws.root / "out.md"
                proc = run_cli(ws.compile_args("build") + ["--out", str(out)])
                self.assertEqual(proc.returncode, 0, proc.stderr)
                text = out.read_text(encoding="utf-8")
                self.assertIn(expected_text, text)
                self.assertIn(f"Governance role: {governance}", text)
                self.assertIn(f"Capabilities: {caps}", text)

        # Legacy role kind binding can resolve a member with the matching capability.
        ws = Workspace(self)
        ws.profile = new_shape_profile()
        ws.manifest = base_manifest(
            role="worker",
            bot_id="worker-code",
            includes=["builtin:templates/roles/worker.md"],
            deploy={"target": "worker-code", "via": "updateBot"},
        )
        ws.setup_files()
        out = ws.root / "legacy-worker.md"
        proc = run_cli(ws.compile_args("build") + ["--out", str(out)])
        self.assertEqual(proc.returncode, 0, proc.stderr)
        text = out.read_text(encoding="utf-8")
        self.assertIn("Governance role: member", text)
        self.assertIn("Capabilities: worker:code", text)

    def test_organization_and_new_variable_injection(self):
        ws = Workspace(self)
        ws.profile = new_shape_profile()
        ws.write_local(
            "vars.md",
            "---\nid: vars-frag\n---\n"
            "{{organization.id}}|{{organization.name}}|{{company.id}}|"
            "{{bot.governance_role}}|{{bot.capabilities}}\n",
        )
        ws.manifest = base_manifest(
            role="member",
            bot_id="worker-design",
            includes=["builtin:templates/roles/worker.md", "local:vars.md"],
            deploy={"target": "worker-design", "via": "updateBot"},
        )
        ws.setup_files()
        out = ws.root / "out.md"
        proc = run_cli(ws.compile_args("build") + ["--out", str(out)])
        self.assertEqual(proc.returncode, 0, proc.stderr)
        text = out.read_text(encoding="utf-8")
        self.assertIn(
            "example-org|Example Organization|example-org|member|worker:design, lens:direct_patch",
            text,
        )
        # Without organization, organization.* falls back to the active company.
        ws2 = Workspace(self)
        ws2.write_local(
            "vars.md",
            "---\nid: vars-frag\n---\n{{organization.id}}|{{organization.name}}\n",
        )
        ws2.manifest = base_manifest(includes=["local:vars.md"])
        ws2.setup_files()
        out2 = ws2.root / "out2.md"
        proc2 = run_cli(ws2.compile_args("build") + ["--out", str(out2)])
        self.assertEqual(proc2.returncode, 0, proc2.stderr)
        self.assertIn("example-org|Example Organization", out2.read_text(encoding="utf-8"))

    def test_profile_and_capability_validation(self):
        cases = []
        p = new_shape_profile()
        del p["members"]["admin-one"]["governance_role"]
        cases.append(("missing governance_role", p, "governance_role"))
        p = new_shape_profile()
        p["members"]["admin-one"]["governance_role"] = "owner"
        cases.append(("bad governance_role", p, "governance_role"))
        p = new_shape_profile()
        p["members"]["worker-code"]["capabilities"] = ["Worker:code"]
        cases.append(("bad capability", p, "capabilities"))
        p = new_shape_profile()
        p["members"]["worker-code"]["capabilities"] = ["worker:code", "worker:code"]
        cases.append(("duplicate capability", p, "duplicate tag"))
        p = new_shape_profile()
        p["companies"] = [{"id": "other-org", "name": "Other Org"}]
        cases.append(("companies missing active", p, "active company"))
        p = new_shape_profile()
        p["companies"].append({"id": "example-org", "name": "Duplicate"})
        cases.append(("duplicate company", p, "duplicate company id"))
        p = new_shape_profile()
        p["members"]["worker-code"]["company"] = "missing-company"
        cases.append(("unknown company", p, "unknown company id"))
        p = base_profile()
        p["workers"]["worker-one"]["governance_role"] = "admin"
        cases.append(("legacy slot governance mismatch", p, "must be 'member'"))
        for label, profile, needle in cases:
            with self.subTest(label=label):
                ws = Workspace(self)
                ws.profile = profile
                ws.setup_files()
                proc = run_cli(["validate-profile", "--profile", str(ws.profile_path)])
                self.assertEqual(proc.returncode, 1, proc.stderr)
                self.assertIn(needle, proc.stderr)

        # Valid new profile passes validate-profile.
        ws = Workspace(self)
        ws.profile = new_shape_profile()
        ws.setup_files()
        ok = run_cli(["validate-profile", "--profile", str(ws.profile_path)])
        self.assertEqual(ok.returncode, 0, ok.stderr)
        self.assertIn("validate-profile: ok", ok.stdout)

        # Member without worker:/lens: capability cannot select a template.
        p = new_shape_profile()
        p["members"]["empty-member"] = {
            "name": "Empty Member",
            "title": "Member",
            "governance_role": "member",
            "capabilities": [],
            "identity_anchor": "Nothing to select.",
        }
        ws = Workspace(self)
        ws.profile = p
        ws.manifest = base_manifest(
            role="member",
            bot_id="empty-member",
            includes=[],
            deploy={"target": "empty-member", "via": "updateBot"},
        )
        ws.setup_files()
        proc = run_cli(ws.compile_args("validate"))
        self.assertEqual(proc.returncode, 1)
        self.assertIn("capability", proc.stderr)

        # Role entry company must match manifest.company.
        p = new_shape_profile()
        p["members"]["worker-code"]["company"] = "example-org-labs"
        ws = Workspace(self)
        ws.profile = p
        ws.manifest = base_manifest(
            role="member",
            bot_id="worker-code",
            includes=[],
            deploy={"target": "worker-code", "via": "updateBot"},
        )
        ws.setup_files()
        proc = run_cli(ws.compile_args("validate"))
        self.assertEqual(proc.returncode, 1)
        self.assertIn("does not match manifest.company", proc.stderr)

    def test_policy_replacement_requires_locked_fragment(self):
        ws = Workspace(self)
        ws.write_local(
            "shared/policy.md",
            "---\nid: shared-policy\nlocked: true\n---\n"
            "<!-- bpc.manage:section id=hard-red-lines locked=true -->\n"
            "## 硬红线\n\n- 只经宿主公开 updateBot 下发。\n"
            "<!-- /bpc.manage:section -->\n",
        )
        ws.manifest = base_manifest(policy="local:shared/policy.md")
        ws.setup_files()
        out = ws.root / "out.md"
        proc = run_cli(ws.compile_args("build") + ["--out", str(out)])
        self.assertEqual(proc.returncode, 0, proc.stderr)
        text = out.read_text(encoding="utf-8")
        self.assertIn("## 硬红线", text)
        self.assertNotIn("## Hard red lines", text)
        self.assertNotIn("Never put private names", text)

        ws.write_local(
            "shared/policy.md",
            "---\nid: shared-policy\nlocked: false\n---\n## Policy\n\nX\n",
        )
        unlocked = run_cli(ws.compile_args("validate"))
        self.assertEqual(unlocked.returncode, 1)
        self.assertIn("must be locked", unlocked.stderr)

        ws.write_local(
            "shared/policy.md",
            "---\nid: shared-policy\nlocked: true\n---\n"
            "<!-- bpc.manage:section id=hard-red-lines locked=true -->\n"
            "## 硬红线\n\nX\n<!-- /bpc.manage:section -->\n",
        )
        ws.manifest = base_manifest(policy="local:shared/policy.md#hard-red-lines")
        ws.write_manifest()
        section_ref = run_cli(ws.compile_args("validate"))
        self.assertEqual(section_ref.returncode, 1)
        self.assertIn("whole fragment", section_ref.stderr)

        ws.manifest = base_manifest()
        ws.write_manifest()
        default_out = ws.root / "default.md"
        default = run_cli(ws.compile_args("build") + ["--out", str(default_out)])
        self.assertEqual(default.returncode, 0, default.stderr)
        self.assertIn("## Hard red lines", default_out.read_text(encoding="utf-8"))

    def test_warn_chars_default_2600_and_max_3800(self):
        ws = Workspace(self)
        ws.write_local("body.md", "---\nid: body-frag\n---\n")
        body = ws.deploy_dir / "body.md"
        body.write_text("---\nid: body-frag\n---\n" + "A" * 2599 + "\n", encoding="utf-8")
        ws.manifest = base_manifest(includes=["local:body.md"])
        del ws.manifest["budget"]
        ws.setup_files()
        out = ws.root / "out.md"
        ok = run_cli(ws.compile_args("build") + ["--out", str(out)])
        self.assertEqual(ok.returncode, 0, ok.stderr)
        summary = parse_summary(ok.stdout)
        self.assertEqual(int(summary["chars"]), 2600)
        self.assertEqual(summary["budget"], "ok")
        self.assertNotIn("WARNING", ok.stderr)

        body.write_text("---\nid: body-frag\n---\n" + "A" * 2600 + "\n", encoding="utf-8")
        warn = run_cli(ws.compile_args("build") + ["--out", str(out)])
        self.assertEqual(warn.returncode, 0, warn.stderr)
        self.assertEqual(parse_summary(warn.stdout)["budget"], "warn")
        self.assertIn("WARNING", warn.stderr)
        self.assertIn("warn_chars 2600", warn.stderr)

        body.write_text("---\nid: body-frag\n---\n" + "A" * 3800 + "\n", encoding="utf-8")
        fail = run_cli(ws.compile_args("build") + ["--out", str(out)])
        self.assertEqual(fail.returncode, 1)
        self.assertIn("max_chars 3800", fail.stderr)


if __name__ == "__main__":
    unittest.main()
