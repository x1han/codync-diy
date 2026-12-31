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
PROFILE_EXAMPLES_DIR = ROOT / "schemas" / "examples"
PROFILE_SCHEMA = ROOT / "schemas" / "team-profile.schema.json"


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
        "budget": {"warn_chars": 2000, "max_chars": 3800},
        "deploy": {"target": bot_id, "via": "updateBot"},
    }
    data.update(extra)
    return data


def compact_profile():
    return {
        "schema": "bpc.manage/v1",
        "organization": {"id": "acme-corp", "name": "Acme Labs"},
        "company": {"id": "acme-corp", "name": "Acme Labs"},
        "members": {
            "admin-one": {
                "name": "Avery",
                "title": "Admin",
                "governance_role": "admin",
                "capabilities": [],
                "identity_anchor": "Maintain.",
            },
            "lead-one": {
                "name": "Briar",
                "title": "Lead",
                "governance_role": "lead",
                "capabilities": [],
                "identity_anchor": "Coordinate.",
            },
            "worker-one": {
                "name": "Casey",
                "title": "Worker",
                "governance_role": "member",
                "capabilities": ["worker:code"],
                "identity_anchor": "Execute.",
            },
            "lens-one": {
                "name": "Drew",
                "title": "Lens",
                "governance_role": "member",
                "capabilities": ["lens:verdict_only"],
                "identity_anchor": "Review.",
            },
        },
    }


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
        profile = PROFILE_EXAMPLES_DIR / "team_profile.example.json"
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
        self.assertIn("# Identity", text)
        self.assertIn("# Core Reflexes (WHEN -> DO)", text)
        self.assertIn("# Hard Prohibitions (NEVER)", text)
        self.assertIn("# On-Demand Pointers", text)
        self.assertNotIn("## 硬红线", text)
        self.assertNotIn("## Hard red lines", text)
        self.assertNotIn("identity-anchor", text)
        self.assertNotIn("format-and-aesthetic-ruler", text)
        self.assertIn(str(installed), text)
        self.assertIn(
            "- deep-review: WHEN deep review, verification plan -> Read ",
            text,
        )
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

    def test_legacy_team_profile_example_still_validates(self):
        profile = PROFILE_EXAMPLES_DIR / "team_profile.legacy.example.json"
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
                    "budget": {"warn_chars": 2000, "max_chars": 3800},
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

    def test_all_four_role_templates_four_headings_within_budget(self):
        expected_headings = [
            "# Identity",
            "# Core Reflexes (WHEN -> DO)",
            "# Hard Prohibitions (NEVER)",
            "# On-Demand Pointers",
        ]
        cases = [
            ("admin", "admin-one", "admin.md", "Avery"),
            ("lead", "lead-one", "lead.md", "Briar"),
            ("worker", "worker-one", "worker.md", "Casey"),
            ("lens", "lens-one", "lens.md", "Drew"),
        ]
        for role, bot_id, template, expected_name in cases:
            with self.subTest(role=role):
                ws = Workspace(self)
                ws.profile = compact_profile()
                ws.write_local("orgs/index.md", "# Org index\n")
                ws.manifest = base_manifest(
                    role=role,
                    bot_id=bot_id,
                    includes=[f"builtin:templates/roles/{template}"],
                    company="acme-corp",
                    on_demand=[
                        {
                            "id": "org-index",
                            "ref": "local:orgs/index.md",
                            "triggers": ["org index"],
                        }
                    ],
                    deploy={"target": bot_id, "via": "updateBot"},
                )
                ws.setup_files()
                install = run_cli(ws.compile_args("install-on-demand"))
                self.assertEqual(install.returncode, 0, install.stderr)
                out = ws.root / f"{role}.md"
                proc = run_cli(ws.compile_args("build") + ["--out", str(out)])
                self.assertEqual(proc.returncode, 0, proc.stderr)
                self.assertNotIn("WARNING", proc.stderr)
                text = out.read_text(encoding="utf-8")
                self.assertIn(expected_name, text)
                self.assertIn(
                    "WHEN task -> DO x-as-a-service; mix "
                    "x-as-a-service 80% / collaboration 15% / facilitating 5%; "
                    "else collaboration.",
                    text,
                )
                self.assertNotIn("WHEN mode ->", text)
                self.assertNotIn("bpc.manage:rule", text)
                self.assertIn(
                    "Group msg >500 chars/>1600 UTF-8 bytes: save to file; "
                    "post <=400-char summary + absolute path + sha256.",
                    text,
                )
                self.assertIn(
                    "WHEN requesting or delegating to another bot -> DO call native send_message with concise structured payload (<=500 chars: task_id, goal, worktree path/SHA); NEVER rely on @-mention in text (wakes nobody; counts as stray_mention).",
                    text,
                )
                self.assertIn(
                    "WHEN executing multi-role coding/review work -> DO run codync-diy wt open + collab run inside native add_task thread; report concise result with artifact path/SHA (or native publish_artifact).",
                    text,
                )
                self.assertIn(
                    "WHEN acting as the last-tagged member in a multi-tagged group round -> DO synthesize prior members' answers into one concise conclusion.",
                    text,
                )
                if role == "lead":
                    self.assertIn(
                        "WHEN human review >500 chars or >1600 UTF-8 bytes -> DO read shared/inbox/LATEST.json; post <=400-char summary + absolute path + sha256.",
                        text,
                    )
                if role == "lens":
                    self.assertIn(
                        "Read-only review: --mode verify --ref <sha>.",
                        text,
                    )
                else:
                    self.assertNotIn(
                        "Read-only review: --mode verify --ref <sha>.",
                        text,
                    )
                self.assertIn(
                    "WHEN coding -> DO codync-diy wt open/close --project P --bot B --task T; NEVER use main checkout, /tmp, or am worktree create.",
                    text,
                )
                self.assertLessEqual(len(text), 2000)
                self.assertLessEqual(len(text.encode("utf-8")), 2000)
                headings = [
                    line for line in text.splitlines() if line.startswith("# ")
                ]
                self.assertEqual(headings, expected_headings)
                for forbidden in (
                    "identity-anchor",
                    "hard-red-lines",
                    "format-and-aesthetic-ruler",
                    "codync_outreach",
                    "speak_in_group",
                    "post_room_line",
                    "outreach",
                    "message_bot",
                    "mentioned_reply",
                ):
                    self.assertNotIn(forbidden, text)
                summary = parse_summary(proc.stdout)
                self.assertEqual(summary["budget"], "ok")

    def test_governance_mode_variables_and_role_templates(self):
        contracts = [
            "WHEN closing a group-origin task -> DO origin-group closeout; NEVER use private chat.",
            "WHEN requesting or delegating to another bot -> DO call native send_message with concise structured payload (<=500 chars: task_id, goal, worktree path/SHA); NEVER rely on @-mention in text (wakes nobody; counts as stray_mention).",
            "WHEN executing multi-role coding/review work -> DO run codync-diy wt open + collab run inside native add_task thread; report concise result with artifact path/SHA (or native publish_artifact).",
            "WHEN acting as the last-tagged member in a multi-tagged group round -> DO synthesize prior members' answers into one concise conclusion.",
            "WHEN heavy builds/tests/code edits -> DO background add_task; NEVER mutate code or run >15s in main chat; read-only facts ok.",
            "WHEN coding -> DO codync-diy wt open/close --project P --bot B --task T; NEVER use main checkout, /tmp, or am worktree create.",
        ]
        forbidden = (
            "outreach",
            "codync_outreach",
            "speak_in_group",
            "post_room_line",
            "NEVER run commands in main group chat",
            "NEVER use main group chat",
            "message_bot",
            "mentioned_reply",
        )

        def compile_role(profile, role, bot_id, testcase):
            ws = Workspace(testcase)
            ws.profile = profile
            ws.write_local("orgs/index.md", "# Org index\n")
            ws.manifest = base_manifest(
                role=role,
                bot_id=bot_id,
                includes=[f"builtin:templates/roles/{role}.md"],
                company="acme-corp",
                on_demand=[
                    {
                        "id": "org-index",
                        "ref": "local:orgs/index.md",
                        "triggers": ["org index"],
                    }
                ],
                deploy={"target": bot_id, "via": "updateBot"},
            )
            ws.setup_files()
            install = run_cli(ws.compile_args("install-on-demand"))
            self.assertEqual(install.returncode, 0, install.stderr)
            out = ws.root / f"{role}-governance.md"
            proc = run_cli(ws.compile_args("build") + ["--out", str(out)])
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertNotIn("WARNING", proc.stderr)
            text = out.read_text(encoding="utf-8")
            self.assertLessEqual(len(text), 2000)
            self.assertLessEqual(len(text.encode("utf-8")), 2000)
            for sentence in contracts:
                self.assertIn(sentence, text)
            self.assertIn(
                "Group msg >500 chars/>1600 UTF-8 bytes: save to file; "
                "post <=400-char summary + absolute path + sha256.",
                text,
            )
            if role == "lead":
                self.assertIn(
                    "WHEN human review >500 chars or >1600 UTF-8 bytes -> DO read shared/inbox/LATEST.json; post <=400-char summary + absolute path + sha256.",
                    text,
                )
            for term in forbidden:
                self.assertNotIn(term, text)
            summary = parse_summary(proc.stdout)
            self.assertEqual(summary["budget"], "ok")
            return text

        lead_profile = compact_profile()
        lead_scopes = {
            "admin": (
                "4 exceptions",
                "cross-company/group boundary conflict",
                "exit 2 undecidable",
                "irreversible high-risk",
                "final escalation",
                "boss offline explicit handoff_commander takeover",
            ),
            "lead": (
                "lead owns daily dispatch",
                "independent verification coordination",
                "origin-group routine closeout",
                "no admin routing",
            ),
            "worker": (
                "report routine results and closeout to lead in origin group",
                "NEVER send private-chat ledger receipts to admin",
            ),
            "lens": (
                "report routine results and closeout to lead in origin group",
                "NEVER send private-chat ledger receipts to admin",
            ),
        }
        for role, bot_id in (
            ("admin", "admin-one"),
            ("lead", "lead-one"),
            ("worker", "worker-one"),
            ("lens", "lens-one"),
        ):
            with self.subTest(mode="mbe_with_lead", role=role):
                text = compile_role(lead_profile, role, bot_id, self)
                self.assertIn("WHEN mode=mbe_with_lead -> DO ", text)
                for needle in lead_scopes[role]:
                    self.assertIn(needle, text)

        no_lead_profile = compact_profile()
        del no_lead_profile["members"]["lead-one"]
        for role, bot_id in (
            ("admin", "admin-one"),
            ("worker", "worker-one"),
            ("lens", "lens-one"),
        ):
            with self.subTest(mode="single_admin", role=role):
                text = compile_role(no_lead_profile, role, bot_id, self)
                self.assertIn("WHEN mode=single_admin -> DO ", text)
                self.assertNotIn("mbe_with_lead", text)
                if role == "admin":
                    self.assertIn("admin is default commander for daily work", text)
                    self.assertIn(
                        "routine dispatch, verification coordination, and public origin-group closeout",
                        text,
                    )
                else:
                    self.assertIn(
                        "report routine results and closeout to admin commander in origin group",
                        text,
                    )
                    self.assertIn(
                        "NEVER send private-chat ledger receipts", text
                    )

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
        self.assertIn("DO facilitating; mix", text)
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
        self.assertIn("DO facilitating; mix", text2)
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


class LockAndOverrideTests(unittest.TestCase):
    def test_override_locked_section_exit1(self):
        ws = Workspace(self)
        ws.write_local(
            "legacy.md",
            "---\nid: legacy-role\nrole: worker\nlocked: false\n---\n"
            "<!-- bpc.manage:section id=locked-sec locked=true -->\n"
            "## Locked sec\n\nLocked body.\n"
            "<!-- /bpc.manage:section -->\n",
        )
        ws.write_local(
            "patch.md",
            "---\nid: worker-format-patch\n---\n## Patched\n\nNew text.\n",
        )
        ws.manifest = base_manifest(
            includes=["local:legacy.md"],
            overrides=[
                {
                    "target": "legacy-role#locked-sec",
                    "with": "local:patch.md",
                    "reason": "try to replace locked legacy section",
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
            "legacy.md",
            "---\nid: legacy-role\nrole: worker\nlocked: false\n---\n"
            "<!-- bpc.manage:section id=format locked=false -->\n"
            "## Format\n\nLegacy format.\n"
            "<!-- /bpc.manage:section -->\n",
        )
        ws.write_local(
            "patch.md",
            "---\nid: worker-format-patch\n---\n## Format\n\nNew.\n",
        )
        ws.manifest = base_manifest(
            includes=["local:legacy.md"],
            overrides=[
                {
                    "target": "legacy-role#format",
                    "with": "local:patch.md",
                    "reason": "   ",
                }
            ],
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
            "legacy.md",
            "---\nid: legacy-role\nrole: worker\nlocked: false\n---\n"
            "<!-- bpc.manage:section id=locked-sec locked=true -->\n"
            "## Locked\n\nKeep this.\n"
            "<!-- /bpc.manage:section -->\n",
        )
        ws.write_local(
            "replacement.md",
            "---\nid: replacement-frag\n---\nReplacement without locks.\n",
        )
        ws.manifest = base_manifest(
            includes=["local:legacy.md"],
            overrides=[
                {
                    "target": "legacy-role",
                    "with": "local:replacement.md",
                    "reason": "try to replace whole legacy fragment",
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
            "legacy.md",
            "---\nid: legacy-role\nrole: worker\nlocked: false\n---\n"
            "<!-- bpc.manage:section id=format locked=false -->\n"
            "## Format\n\nLegacy format.\n"
            "<!-- /bpc.manage:section -->\n",
        )
        ws.write_local(
            "locked-patch.md",
            "---\nid: locked-patch\nlocked: true\n---\nLocked patch.\n",
        )
        ws.manifest = base_manifest(
            includes=["local:legacy.md"],
            overrides=[
                {
                    "target": "legacy-role#format",
                    "with": "local:locked-patch.md",
                    "reason": "locked replacement",
                }
            ],
        )
        ws.setup_files()
        proc = run_cli(ws.compile_args("validate"))
        self.assertEqual(proc.returncode, 1)
        self.assertIn("locked", proc.stderr)

    def test_override_replacement_redefining_locked_id_exit1(self):
        ws = Workspace(self)
        ws.write_local(
            "legacy.md",
            "---\nid: legacy-role\nrole: worker\nlocked: false\n---\n"
            "<!-- bpc.manage:section id=format locked=false -->\n"
            "## Format\n\nLegacy format.\n"
            "<!-- /bpc.manage:section -->\n"
            "<!-- bpc.manage:section id=guard locked=true -->\n"
            "## Guard\n\nLocked guard.\n"
            "<!-- /bpc.manage:section -->\n",
        )
        ws.write_local(
            "repl.md",
            "---\nid: legacy-role\n---\n"
            "<!-- bpc.manage:section id=guard locked=false -->\n"
            "## Guard\n\nFake guard.\n",
        )
        ws.manifest = base_manifest(
            includes=["local:legacy.md"],
            overrides=[
                {
                    "target": "legacy-role#format",
                    "with": "local:repl.md",
                    "reason": "replacement redefines locked id",
                }
            ],
        )
        ws.setup_files()
        proc = run_cli(ws.compile_args("validate"))
        self.assertEqual(proc.returncode, 1)
        self.assertIn("locked", proc.stderr)

    def test_override_replaces_non_locked_section(self):
        ws = Workspace(self)
        ws.write_local(
            "legacy.md",
            "---\nid: legacy-role\nrole: worker\nlocked: false\n---\n"
            "<!-- bpc.manage:section id=format locked=false -->\n"
            "## Format\n\nLegacy ruler text.\n"
            "<!-- /bpc.manage:section -->\n",
        )
        ws.write_local(
            "patch.md",
            "---\nid: worker-format-patch\n---\n"
            "## Format\n\nPatched ruler.\n",
        )
        ws.manifest = base_manifest(
            includes=["local:legacy.md"],
            overrides=[
                {
                    "target": "legacy-role#format",
                    "with": "local:patch.md",
                    "reason": "shorter format ruler",
                }
            ],
        )
        ws.setup_files()
        out = ws.root / "out.md"
        proc = run_cli(ws.compile_args("build") + ["--out", str(out)])
        self.assertEqual(proc.returncode, 0, proc.stderr)
        text = out.read_text(encoding="utf-8")
        self.assertIn("Patched ruler.", text)
        self.assertNotIn("Legacy ruler text.", text)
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
            "legacy.md",
            "---\nid: legacy-role\nrole: worker\nlocked: false\n---\n"
            "<!-- bpc.manage:section id=format locked=false -->\n"
            "## Format\n\nLegacy format.\n"
            "<!-- /bpc.manage:section -->\n",
        )
        ws.write_local(
            "patch-a.md", "---\nid: patch-a\n---\n## Format\n\nA.\n"
        )
        ws.write_local(
            "patch-b.md", "---\nid: patch-b\n---\n## Format\n\nB.\n"
        )
        ws.manifest = base_manifest(
            includes=["local:legacy.md"],
            overrides=[
                {
                    "target": "legacy-role#format",
                    "with": "local:patch-a.md",
                    "reason": "first",
                },
                {
                    "target": "legacy-role#format",
                    "with": "local:patch-b.md",
                    "reason": "second",
                },
            ],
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
                requested_id = (body or {}).get("id") if isinstance(body, dict) else None
                if not isinstance(requested_id, str) or not requested_id:
                    requested_id = outer.bot_id
                if not isinstance(description, str) or len(description) > 4000:
                    self.send_response(400)
                    self.end_headers()
                    self.wfile.write(b"too long")
                    return
                if outer.mode in ("delete_row", "corrupt_config"):
                    outer._mutate_db_after_write()
                elif outer.mode == "mismatch":
                    outer._update_db(description + " [different]", requested_id)
                elif outer.mode != "no_store":
                    outer._update_db(description, requested_id)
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

    def _update_db(self, description: str, bot_id: str | None = None):
        target_bot = bot_id or self.bot_id
        conn = sqlite3.connect(str(self.db_path))
        try:
            rows = conn.execute("select id, config from bots").fetchall()
            target_ids = [target_bot]
            if target_bot == self.bot_id:
                for row_id, raw in rows:
                    if row_id == self.bot_id:
                        continue
                    try:
                        mirrored = json.loads(raw) if raw else {}
                    except (TypeError, ValueError):
                        continue
                    if not isinstance(mirrored, dict):
                        continue
                    is_group_mirror = (
                        row_id.startswith("groupchat-")
                        and row_id.endswith("." + self.bot_id)
                    ) or mirrored.get("threadOf") == self.bot_id
                    if is_group_mirror and self.mode != "no_mirror_sync":
                        target_ids.append(row_id)
            for row_id in target_ids:
                row = conn.execute(
                    "select config from bots where id = ?", (row_id,)
                ).fetchone()
                if row is None:
                    continue
                config = json.loads(row[0]) if row[0] else {}
                config["description"] = description
                conn.execute(
                    "update bots set config = ? where id = ?",
                    (json.dumps(config), row_id),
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

    def test_check_live_validates_active_group_mirrors(self):
        ws = make_live_ws(self)
        expected = build_compiled(ws)
        token = "secret-mirror-token-123"
        home = ws.root / "codync-home"
        main_config = {
            "name": "Example Worker One",
            "description": expected,
            "cwd": "/workspace/bot-1",
        }
        db_path = write_fake_host(
            home,
            [
                {"id": "bot-1", "config": dict(main_config)},
                {
                    "id": "groupchat-group-1.bot-1",
                    "config": {
                        **main_config,
                        "threadOf": "bot-1",
                        "pinned": True,
                    },
                },
                {
                    "id": "groupchat-old.bot-1",
                    "deleted": 1,
                    "config": {
                        **main_config,
                        "description": "old deleted mirror",
                        "threadOf": "bot-1",
                    },
                },
            ],
            token=token,
        )
        env = {"CODYNC_HOME": str(home)}
        ok = run_cli(ws.compile_args("check-live"), env=env)
        self.assertEqual(ok.returncode, 0, ok.stderr)
        self.assertIn("mirrors=1", ok.stdout)

        conn = sqlite3.connect(str(db_path))
        try:
            row = conn.execute(
                "select config from bots where id = 'groupchat-group-1.bot-1'"
            ).fetchone()
            mirror = json.loads(row[0])
            mirror["description"] = "stale mirror instructions"
            conn.execute(
                "update bots set config = ? where id = 'groupchat-group-1.bot-1'",
                (json.dumps(mirror),),
            )
            conn.commit()
        finally:
            conn.close()
        drift = run_cli(ws.compile_args("check-live"), env=env)
        self.assertEqual(drift.returncode, 1)
        self.assertIn("active group mirror drift", drift.stderr)
        self.assertIn("groupchat-group-1.bot-1", drift.stderr)
        self.assertIn("description", drift.stderr)
        self.assertNotIn(token, drift.stdout + drift.stderr)

        # An active malformed mirror config is undecidable (exit 2).
        conn = sqlite3.connect(str(db_path))
        try:
            conn.execute(
                "update bots set config = '{bad json' where id = 'groupchat-group-1.bot-1'"
            )
            conn.commit()
        finally:
            conn.close()
        malformed = run_cli(ws.compile_args("check-live"), env=env)
        self.assertEqual(malformed.returncode, 2)
        self.assertIn("malformed", malformed.stderr)

    def test_check_live_ignores_host_2661_lag_fields_only(self):
        ws = make_live_ws(self)
        expected = build_compiled(ws)
        token = "secret-mirror-2661-token"
        home = ws.root / "codync-home"
        main_config = {
            "name": "Example Worker One",
            "description": expected,
            "cwd": "/workspace/bot-1",
            "backend": "claude",
            "model": "model-main",
            "agentMessaging": False,
            "cacheWarming": False,
            "idleCompaction": True,
            "limits": {"conversationRounds": 8},
        }
        mirror_config = {
            **main_config,
            "threadOf": "bot-1",
            "agentMessaging": True,
            "cacheWarming": True,
            "idleCompaction": False,
            "limits": {"botRounds": 4},
        }
        db_path = write_fake_host(
            home,
            [
                {"id": "bot-1", "config": dict(main_config)},
                {
                    "id": "groupchat-dormant.bot-1",
                    "config": dict(mirror_config),
                },
            ],
            token=token,
        )
        env = {"CODYNC_HOME": str(home)}
        ok = run_cli(ws.compile_args("check-live"), env=env)
        self.assertEqual(ok.returncode, 0, ok.stderr)
        self.assertIn("mirrors=1", ok.stdout)

        conn = sqlite3.connect(str(db_path))
        try:
            row = conn.execute(
                "select config from bots where id = 'groupchat-dormant.bot-1'"
            ).fetchone()
            leftover = json.loads(row[0])
            leftover["backend"] = "other-backend"
            leftover["model"] = "other-model"
            conn.execute(
                "update bots set config = ? where id = 'groupchat-dormant.bot-1'",
                (json.dumps(leftover),),
            )
            conn.commit()
        finally:
            conn.close()
        drift = run_cli(ws.compile_args("check-live"), env=env)
        self.assertEqual(drift.returncode, 1)
        self.assertIn("active group mirror drift", drift.stderr)
        self.assertIn("backend", drift.stderr)
        self.assertIn("model", drift.stderr)
        self.assertNotIn("agentMessaging", drift.stderr)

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
        self.assertIn("+# Identity", drift.stdout)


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

    def test_apply_validates_active_group_mirrors(self):
        ws = make_live_ws(self)
        expected = build_compiled(ws)
        token = "secret-apply-mirror-token"
        home = ws.root / "codync-home"
        old_config = {
            "name": "Example Worker One",
            "description": "old standing instructions",
        }
        db_path = write_fake_host(
            home,
            [
                {"id": "bot-1", "config": dict(old_config)},
                {
                    "id": "groupchat-group-1.bot-1",
                    "config": {
                        **old_config,
                        "threadOf": "bot-1",
                        "pinned": True,
                    },
                },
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
        self.assertIn("mirrors=1", proc.stdout)
        self.assertEqual(
            read_bot_description(db_path, "groupchat-group-1.bot-1"), expected
        )

        # Dirty active mirror blocks apply before any host request is sent.
        ws2 = make_live_ws(self)
        token2 = "secret-apply-mirror-dirty"
        home2 = ws2.root / "codync-home"
        db2 = write_fake_host(
            home2,
            [
                {
                    "id": "bot-1",
                    "config": dict(old_config),
                },
                {
                    "id": "groupchat-group-1.bot-1",
                    "config": {
                        "name": "Example Worker One",
                        "description": "stale mirror",
                        "threadOf": "bot-1",
                    },
                },
            ],
            token=token2,
        )
        server2 = FakeHostServer(db2, "bot-1", token2, mode="ok").start()
        self.addCleanup(server2.stop)
        env2 = {"CODYNC_HOME": str(home2), "CODYNC_PORT": str(server2.port)}
        dirty = run_cli(
            ws2.compile_args("apply") + ["--state-dir", str(ws2.state_dir)],
            env=env2,
        )
        self.assertEqual(dirty.returncode, 1)
        self.assertIn("active group mirror drift", dirty.stderr)
        self.assertEqual(server2.requests, [])
        self.assertFalse(ws2.state_dir.exists())
        self.assertEqual(
            read_bot_description(db2, "bot-1"), "old standing instructions"
        )

        # If the host fails to propagate the update to a mirror, apply fails
        # after readback and points to the rollback snapshot.
        ws3 = make_live_ws(self)
        token3 = "secret-apply-mirror-nosync"
        home3 = ws3.root / "codync-home"
        db3 = write_fake_host(
            home3,
            [
                {"id": "bot-1", "config": dict(old_config)},
                {
                    "id": "groupchat-group-1.bot-1",
                    "config": {
                        **old_config,
                        "threadOf": "bot-1",
                    },
                },
            ],
            token=token3,
        )
        server3 = FakeHostServer(
            db3, "bot-1", token3, mode="no_mirror_sync"
        ).start()
        self.addCleanup(server3.stop)
        env3 = {"CODYNC_HOME": str(home3), "CODYNC_PORT": str(server3.port)}
        nosync = run_cli(
            ws3.compile_args("apply") + ["--state-dir", str(ws3.state_dir)],
            env=env3,
        )
        self.assertEqual(nosync.returncode, 1)
        self.assertIn("active group mirror drift", nosync.stderr)
        self.assertIn("rollback snapshot", nosync.stderr)
        self.assertIn("main record already written", nosync.stderr)
        self.assertIn("mirror-only drift remains", nosync.stderr)
        self.assertIn("repair-mirrors", nosync.stderr)
        self.assertIn("rollback", nosync.stderr)
        self.assertEqual(len(server3.requests), 1)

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


class RepairMirrorsTests(unittest.TestCase):
    TOKEN = "secret-repair-token-555"

    def _setup(
        self,
        *,
        mirrors=None,
        main_description=None,
        mode="ok",
        extra_bots=None,
        main_extra=None,
        ws=None,
    ):
        if ws is None:
            ws = make_live_ws(self)
        expected = build_compiled(ws)
        home = ws.root / "codync-home"
        main_config = {
            "name": "Example Worker One",
            "cwd": "/workspace/bot-1",
            "kind": "agent",
            "description": expected if main_description is None else main_description,
        }
        if main_extra:
            main_config.update(main_extra)
        if mirrors is None:
            mirrors = [
                {
                    "id": "groupchat-group-1.bot-1",
                    "config": {
                        **main_config,
                        "kind": "agent",
                        "threadOf": "bot-1",
                        "description": "stale mirror description",
                    },
                }
            ]
        bots = [{"id": "bot-1", "config": dict(main_config)}] + list(mirrors)
        if extra_bots:
            bots.extend(extra_bots)
        db_path = write_fake_host(home, bots, token=self.TOKEN)
        server = FakeHostServer(db_path, "bot-1", self.TOKEN, mode=mode).start()
        self.addCleanup(server.stop)
        env = {
            "CODYNC_HOME": str(home),
            "CODYNC_PORT": str(server.port),
        }
        return ws, home, db_path, server, env, expected, main_config

    def test_repair_dry_run_and_already_clean(self):
        ws, _home, db_path, server, env, expected, main_config = self._setup()
        dry = run_cli(
            ws.compile_args("repair-mirrors") + ["--state-dir", str(ws.state_dir)],
            env=env,
        )
        self.assertEqual(dry.returncode, 0, dry.stderr)
        self.assertIn("repair-mirrors: dry-run", dry.stdout)
        self.assertIn("groupchat-group-1.bot-1", dry.stdout)
        self.assertIn("would_apply=1", dry.stdout)
        self.assertEqual(server.requests, [])
        self.assertFalse(ws.state_dir.exists())
        self.assertEqual(
            read_bot_description(db_path, "groupchat-group-1.bot-1"),
            "stale mirror description",
        )
        self.assertEqual(read_bot_description(db_path, "bot-1"), expected)

        clean_ws, _home2, clean_db, clean_server, clean_env, clean_expected, _ = self._setup(
            mirrors=[
                {
                    "id": "groupchat-group-1.bot-1",
                    "config": {
                        **main_config,
                        "kind": "agent",
                        "threadOf": "bot-1",
                    },
                }
            ]
        )
        clean = run_cli(clean_ws.compile_args("repair-mirrors"), env=clean_env)
        self.assertEqual(clean.returncode, 0, clean.stderr)
        self.assertIn("already clean", clean.stdout)
        self.assertEqual(clean_server.requests, [])
        self.assertEqual(
            read_bot_description(clean_db, "groupchat-group-1.bot-1"),
            clean_expected,
        )

    def test_repair_description_drift_applies_with_snapshot(self):
        base_mirror = {
            "name": "Example Worker One",
            "cwd": "/workspace/bot-1",
            "kind": "agent",
        }
        ws, _home, db_path, server, env, expected, main_config = self._setup(
            mirrors=[
                {
                    "id": "groupchat-group-1.bot-1",
                    "config": {
                        **base_mirror,
                        "threadOf": "bot-1",
                        "description": "stale mirror description",
                    },
                },
                {
                    "id": "groupchat-deleted.bot-1",
                    "deleted": 1,
                    "config": {
                        **base_mirror,
                        "threadOf": "bot-1",
                        "description": "deleted mirror old",
                    },
                },
                {
                    "id": "groupchat-group-2.other-bot",
                    "config": {
                        **base_mirror,
                        "threadOf": "other-bot",
                        "description": "other bot mirror old",
                    },
                },
            ]
        )
        proc = run_cli(
            ws.compile_args("repair-mirrors")
            + ["--apply", "--state-dir", str(ws.state_dir)],
            env=env,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("repair-mirrors: repaired", proc.stdout)
        self.assertIn("repaired=1", proc.stdout)
        self.assertEqual(len(server.requests), 1)
        request = server.requests[0]
        self.assertEqual(request["path"], "/api/updateBot")
        self.assertEqual(request["body"]["id"], "groupchat-group-1.bot-1")
        self.assertEqual(request["body"]["description"], expected)
        self.assertEqual(
            read_bot_description(db_path, "groupchat-group-1.bot-1"), expected
        )
        self.assertEqual(read_bot_description(db_path, "bot-1"), expected)
        self.assertEqual(
            read_bot_description(db_path, "groupchat-deleted.bot-1"),
            "deleted mirror old",
        )
        self.assertEqual(
            read_bot_description(db_path, "groupchat-group-2.other-bot"),
            "other bot mirror old",
        )
        snapshots = sorted(ws.state_dir.glob("snapshot-*.json"))
        self.assertEqual(len(snapshots), 1)
        snapshot = json.loads(snapshots[0].read_text(encoding="utf-8"))
        self.assertEqual(snapshot["schema"], "bpc.manage/rollback/v1")
        self.assertEqual(snapshot["target"], "bot-1")
        self.assertEqual(snapshot["bot_id"], "groupchat-group-1.bot-1")
        self.assertEqual(snapshot["previous_description"], "stale mirror description")
        self.assertEqual(
            snapshot["compiled_sha256"],
            hashlib.sha256(expected.encode("utf-8")).hexdigest(),
        )
        if os.name == "posix":
            self.assertEqual(stat.S_IMODE(snapshots[0].stat().st_mode), 0o600)
            self.assertEqual(stat.S_IMODE(ws.state_dir.stat().st_mode), 0o700)

    def test_repair_name_resolution_ignores_group_mirrors(self):
        ws = make_live_ws(self, target="Example Worker One")
        ws, _home, _db, server, env, expected, _main_config = self._setup(ws=ws)
        proc = run_cli(ws.compile_args("repair-mirrors"), env=env)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("bot_id=bot-1", proc.stdout)
        self.assertIn("would_apply=1", proc.stdout)
        self.assertEqual(server.requests, [])

    def test_repair_non_description_drift_and_main_drift_fail_closed(self):
        ws, _home, db_path, server, env, expected, main_config = self._setup(
            mirrors=[
                {
                    "id": "groupchat-group-1.bot-1",
                    "config": {
                        "name": "Example Worker One",
                        "cwd": "/workspace/bot-1",
                        "kind": "agent",
                        "threadOf": "bot-1",
                        "description": "stale mirror description",
                        "backend": "other-backend",
                    },
                }
            ]
        )
        non_desc = run_cli(
            ws.compile_args("repair-mirrors")
            + ["--apply", "--state-dir", str(ws.state_dir)],
            env=env,
        )
        self.assertEqual(non_desc.returncode, 1, non_desc.stderr)
        self.assertIn("non-description drift", non_desc.stderr)
        self.assertIn("backend", non_desc.stderr)
        self.assertEqual(server.requests, [])
        self.assertFalse(ws.state_dir.exists())
        self.assertEqual(
            read_bot_description(db_path, "groupchat-group-1.bot-1"),
            "stale mirror description",
        )

        ws2, _home2, db2, server2, env2, _expected2, _ = self._setup(
            main_description="drifted main description"
        )
        main_drift = run_cli(
            ws2.compile_args("repair-mirrors")
            + ["--apply", "--state-dir", str(ws2.state_dir)],
            env=env2,
        )
        self.assertEqual(main_drift.returncode, 1, main_drift.stderr)
        self.assertIn("apply or rollback first", main_drift.stderr)
        self.assertEqual(server2.requests, [])
        self.assertFalse(ws2.state_dir.exists())
        self.assertEqual(
            read_bot_description(db2, "bot-1"), "drifted main description"
        )

    def test_repair_malformed_mirror_and_http_failure(self):
        ws, home, db_path, server, env, expected, main_config = self._setup()
        conn = sqlite3.connect(str(db_path))
        try:
            conn.execute(
                "update bots set config = '{bad json' where id = 'groupchat-group-1.bot-1'"
            )
            conn.commit()
        finally:
            conn.close()
        malformed = run_cli(
            ws.compile_args("repair-mirrors")
            + ["--apply", "--state-dir", str(ws.state_dir)],
            env=env,
        )
        self.assertEqual(malformed.returncode, 2, malformed.stderr)
        self.assertIn("malformed", malformed.stderr)
        self.assertEqual(server.requests, [])
        self.assertFalse(ws.state_dir.exists())

        ws_fail, home_fail, db_fail, server_fail, env_fail, expected_fail, _ = self._setup(
            mode="error"
        )
        failed = run_cli(
            ws_fail.compile_args("repair-mirrors")
            + ["--apply", "--state-dir", str(ws_fail.state_dir)],
            env=env_fail,
        )
        self.assertEqual(failed.returncode, 2, failed.stderr)
        self.assertIn("rollback snapshot", failed.stderr)
        self.assertEqual(len(server_fail.requests), 1)
        self.assertEqual(
            read_bot_description(db_fail, "groupchat-group-1.bot-1"),
            "stale mirror description",
        )
        self.assertEqual(read_bot_description(db_fail, "bot-1"), expected_fail)
        self.assertEqual(len(list(ws_fail.state_dir.glob("snapshot-*.json"))), 1)

    def test_repair_post_readback_mismatch_and_mirror_rollback(self):
        # Host API accepts but does not persist -> readback mismatch exit 1
        # with snapshot path.
        ws_no, _home_no, db_no, server_no, env_no, expected_no, _ = self._setup(
            mode="no_store"
        )
        mismatch = run_cli(
            ws_no.compile_args("repair-mirrors")
            + ["--apply", "--state-dir", str(ws_no.state_dir)],
            env=env_no,
        )
        self.assertEqual(mismatch.returncode, 1, mismatch.stderr)
        self.assertIn("readback mismatch", mismatch.stderr)
        self.assertIn("rollback snapshot", mismatch.stderr)
        self.assertEqual(len(server_no.requests), 1)
        self.assertEqual(
            read_bot_description(db_no, "groupchat-group-1.bot-1"),
            "stale mirror description",
        )

        # Realistic groupchat mirror row (kind=agent, threadOf main) can be
        # restored from its rollback/v1 snapshot.
        ws, _home, db_path, server, env, expected, _ = self._setup()
        repair = run_cli(
            ws.compile_args("repair-mirrors")
            + ["--apply", "--state-dir", str(ws.state_dir)],
            env=env,
        )
        self.assertEqual(repair.returncode, 0, repair.stderr)
        snapshot_path = sorted(ws.state_dir.glob("snapshot-*.json"))[0]
        before_requests = len(server.requests)
        rollback = run_cli(
            [
                "rollback",
                "--snapshot",
                str(snapshot_path),
                "--state-dir",
                str(ws.state_dir),
            ],
            env=env,
        )
        self.assertEqual(rollback.returncode, 0, rollback.stderr)
        self.assertIn("rollback: restored", rollback.stdout)
        self.assertEqual(len(server.requests), before_requests + 1)
        self.assertEqual(
            server.requests[-1]["body"]["id"], "groupchat-group-1.bot-1"
        )
        self.assertEqual(
            read_bot_description(db_path, "groupchat-group-1.bot-1"),
            "stale mirror description",
        )
        self.assertEqual(read_bot_description(db_path, "bot-1"), expected)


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
        self.assertIn("deep-review: WHEN deep review, verification plan -> Read ", text)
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


class OnDemandPruneTests(unittest.TestCase):
    def _entry(self, entry_id):
        return {
            "id": entry_id,
            "ref": f"local:on_demand/{entry_id}.md",
            "triggers": [entry_id],
        }

    def _make_ws(
        self,
        entries=(),
        *,
        deploy_target="bot-a",
        install_root=None,
        manifest_id="worker-one",
    ):
        ws = Workspace(self)
        if install_root is not None:
            ws.install_root = install_root
        if manifest_id != "worker-one":
            ws.profile["workers"][manifest_id] = dict(
                ws.profile["workers"]["worker-one"], name="Worker Two"
            )
        for entry_id in entries:
            ws.write_local(
                f"on_demand/{entry_id}.md", f"# {entry_id}\n\nbody {entry_id}\n"
            )
        ws.manifest = base_manifest(
            role="worker",
            bot_id=manifest_id,
            includes=["builtin:templates/roles/worker.md"],
            on_demand=[self._entry(entry_id) for entry_id in entries],
            deploy={"target": deploy_target, "via": "updateBot"},
        )
        ws.setup_files()
        return ws

    def _install(self, ws, state_dir=None, *extra, env=None):
        args = ws.compile_args("install-on-demand")
        if state_dir is not None:
            args += ["--state-dir", str(state_dir)]
        args += list(extra)
        return run_cli(args, env=env)

    def _registry_path(self, state_dir):
        return Path(state_dir) / "on_demand-registry.json"

    def _load_registry(self, state_dir):
        return json.loads(self._registry_path(state_dir).read_text(encoding="utf-8"))

    def _on_demand_dir(self, ws):
        return ws.install_root / "bpc.manage" / "on_demand"

    def test_prune_dry_run_writes_nothing(self):
        ws = self._make_ws(["alpha"])
        state = ws.state_dir
        install = self._install(ws, state)
        self.assertEqual(install.returncode, 0, install.stderr)
        alpha = self._on_demand_dir(ws) / "alpha.md"
        self.assertTrue(alpha.is_file())
        registry_before = self._registry_path(state).read_bytes()

        ws.write_local("on_demand/beta.md", "# beta\n\nbody beta\n")
        ws.manifest["on_demand"] = [self._entry("beta")]
        ws.write_manifest()
        dry = self._install(ws, state, "--prune", "--dry-run")
        self.assertEqual(dry.returncode, 0, dry.stderr)
        self.assertIn("would_install=1", dry.stdout)
        self.assertIn("would_prune=1", dry.stdout)
        self.assertIn("status=would_prune", dry.stdout)
        self.assertTrue(alpha.is_file())
        self.assertFalse((self._on_demand_dir(ws) / "beta.md").exists())
        self.assertEqual(self._registry_path(state).read_bytes(), registry_before)

    def test_prune_orphans_after_rename_and_removal(self):
        ws = self._make_ws(["alpha", "beta"])
        state = ws.state_dir
        install = self._install(ws, state)
        self.assertEqual(install.returncode, 0, install.stderr)
        on_demand = self._on_demand_dir(ws)
        self.assertTrue((on_demand / "alpha.md").is_file())
        self.assertTrue((on_demand / "beta.md").is_file())

        ws.write_local("on_demand/gamma.md", "# gamma\n\nbody gamma\n")
        ws.manifest["on_demand"] = [self._entry("gamma")]
        ws.write_manifest()
        prune = self._install(ws, state, "--prune")
        self.assertEqual(prune.returncode, 0, prune.stderr)
        self.assertIn("removed=2", prune.stdout)
        self.assertFalse((on_demand / "alpha.md").exists())
        self.assertFalse((on_demand / "beta.md").exists())
        self.assertTrue((on_demand / "gamma.md").is_file())
        doc = self._load_registry(state)
        roots = doc["roots"]
        root_key = next(iter(roots))
        bucket = roots[root_key]["bot-a"]
        self.assertEqual(bucket["last_manifest_id"], "worker-one")
        self.assertEqual(set(bucket["targets"]), {"gamma"})

    def test_prune_preserves_unowned_and_modified_files(self):
        ws = self._make_ws(["alpha"])
        state = ws.state_dir
        self.assertEqual(self._install(ws, state).returncode, 0)
        on_demand = self._on_demand_dir(ws)
        manual = on_demand / "manual.md"
        manual.write_text("manual unowned\n", encoding="utf-8")

        ws.write_local("on_demand/beta.md", "# beta\n\nbody beta\n")
        ws.manifest["on_demand"] = [self._entry("beta")]
        ws.write_manifest()
        prune = self._install(ws, state, "--prune")
        self.assertEqual(prune.returncode, 0, prune.stderr)
        self.assertIn("removed=1", prune.stdout)
        self.assertIn("skipped_unowned=1", prune.stdout)
        self.assertFalse((on_demand / "alpha.md").exists())
        self.assertTrue((on_demand / "beta.md").is_file())
        self.assertEqual(manual.read_text(encoding="utf-8"), "manual unowned\n")

        # Modified recorded file is preserved and reported skipped_modified.
        ws2 = self._make_ws(["alpha"])
        state2 = ws2.state_dir
        self.assertEqual(self._install(ws2, state2).returncode, 0)
        installed = self._on_demand_dir(ws2) / "alpha.md"
        if os.name == "posix":
            os.chmod(installed, 0o644)
        installed.write_text("modified by owner\n", encoding="utf-8")
        ws2.manifest["on_demand"] = []
        ws2.write_manifest()
        modified = self._install(ws2, state2, "--prune")
        self.assertEqual(modified.returncode, 0, modified.stderr)
        self.assertIn("skipped_modified=1", modified.stdout)
        self.assertIn("removed=0", modified.stdout)
        self.assertEqual(installed.read_text(encoding="utf-8"), "modified by owner\n")
        doc2 = self._load_registry(state2)
        root_key2 = next(iter(doc2["roots"]))
        self.assertEqual(doc2["roots"][root_key2]["bot-a"]["targets"], {})

    def test_prune_shared_root_and_root_isolation(self):
        ws_a = self._make_ws(["alpha"], deploy_target="bot-a")
        state = ws_a.state_dir
        self.assertEqual(self._install(ws_a, state).returncode, 0)
        ws_b = self._make_ws(
            ["alpha"],
            deploy_target="bot-b",
            install_root=ws_a.install_root,
        )
        self.assertEqual(self._install(ws_b, state).returncode, 0)
        on_demand = self._on_demand_dir(ws_a)
        doc = self._load_registry(state)
        root_key = next(iter(doc["roots"]))
        self.assertEqual(
            set(doc["roots"][root_key]),
            {"bot-a", "bot-b"},
        )

        ws_a.manifest["on_demand"] = []
        ws_a.write_manifest()
        shared = self._install(ws_a, state, "--prune")
        self.assertEqual(shared.returncode, 0, shared.stderr)
        self.assertIn("skipped_shared=1", shared.stdout)
        self.assertIn("removed=0", shared.stdout)
        self.assertTrue((on_demand / "alpha.md").is_file())
        doc = self._load_registry(state)
        self.assertIn("bot-b", doc["roots"][root_key])
        self.assertEqual(set(doc["roots"][root_key]["bot-b"]["targets"]), {"alpha"})

        ws_b.manifest["on_demand"] = []
        ws_b.write_manifest()
        removed = self._install(ws_b, state, "--prune")
        self.assertEqual(removed.returncode, 0, removed.stderr)
        self.assertIn("removed=1", removed.stdout)
        self.assertFalse((on_demand / "alpha.md").exists())

        # Same deploy.target under two different install roots is isolated.
        root_one = Workspace(self)
        ws1 = self._make_ws(["alpha"], install_root=root_one.root / "root1")
        shared_state = ws1.state_dir
        self.assertEqual(self._install(ws1, shared_state).returncode, 0)
        ws2 = self._make_ws(["alpha"], install_root=root_one.root / "root2")
        self.assertEqual(self._install(ws2, shared_state).returncode, 0)
        doc = self._load_registry(shared_state)
        self.assertEqual(len(doc["roots"]), 2)
        ws1.manifest["on_demand"] = []
        ws1.write_manifest()
        isolated = self._install(ws1, shared_state, "--prune")
        self.assertEqual(isolated.returncode, 0, isolated.stderr)
        self.assertFalse((self._on_demand_dir(ws1) / "alpha.md").exists())
        self.assertTrue((self._on_demand_dir(ws2) / "alpha.md").is_file())
        doc = self._load_registry(shared_state)
        ws2_bucket = doc["roots"][str(ws2.install_root)]["bot-a"]
        self.assertEqual(set(ws2_bucket["targets"]), {"alpha"})

    def test_prune_refuses_symlink_and_escape(self):
        ws = self._make_ws(["alpha"])
        state = ws.state_dir
        self.assertEqual(self._install(ws, state).returncode, 0)
        on_demand = self._on_demand_dir(ws)
        outside = ws.root / "outside.md"
        outside.write_text("outside content\n", encoding="utf-8")
        admin_symlink = on_demand / "evil.md"
        os.symlink(outside, admin_symlink)
        registry_path = self._registry_path(state)
        doc = self._load_registry(state)
        root_key = next(iter(doc["roots"]))
        doc["roots"][root_key]["bot-a"]["targets"]["alpha"]["path"] = str(admin_symlink)
        registry_path.write_text(json.dumps(doc), encoding="utf-8")
        ws.manifest["on_demand"] = []
        ws.write_manifest()
        before = registry_path.read_bytes()
        refused = self._install(ws, state, "--prune")
        self.assertEqual(refused.returncode, 2, refused.stderr)
        self.assertIn("symlink", refused.stderr)
        self.assertNotIn("Traceback", refused.stderr)
        self.assertTrue(outside.is_file())
        self.assertTrue(os.path.islink(admin_symlink))
        self.assertEqual(registry_path.read_bytes(), before)

        doc["roots"][root_key]["bot-a"]["targets"]["alpha"]["path"] = str(outside)
        registry_path.write_text(json.dumps(doc), encoding="utf-8")
        escape = self._install(ws, state, "--prune")
        self.assertEqual(escape.returncode, 2, escape.stderr)
        self.assertIn("escape", escape.stderr)
        self.assertTrue(outside.is_file())

    def test_prune_failed_install_and_corrupt_registry_fail_closed(self):
        ws = self._make_ws(["alpha"])
        state = ws.state_dir
        self.assertEqual(self._install(ws, state).returncode, 0)
        on_demand = self._on_demand_dir(ws)
        registry_before = self._registry_path(state).read_bytes()

        ws.write_local("on_demand/beta.md", "# beta\n\nbody beta\n")
        (on_demand / "beta.md").mkdir()
        ws.manifest["on_demand"] = [self._entry("beta")]
        ws.write_manifest()
        failed = self._install(ws, state, "--prune")
        self.assertEqual(failed.returncode, 1, failed.stderr)
        self.assertTrue((on_demand / "alpha.md").is_file())
        self.assertEqual(self._registry_path(state).read_bytes(), registry_before)

        # Corrupt registry fails closed before any install or prune.
        for label, payload in (
            ("bad json", "{not json"),
            ("wrong schema", json.dumps({"schema": "wrong", "roots": {}})),
        ):
            with self.subTest(label=label):
                ws_c = self._make_ws(["alpha"])
                state_c = ws_c.state_dir
                state_c.mkdir(parents=True)
                registry_c = self._registry_path(state_c)
                registry_c.write_text(payload, encoding="utf-8")
                proc = self._install(ws_c, state_c, "--prune")
                self.assertEqual(proc.returncode, 1, proc.stderr)
                self.assertIn("registry", proc.stderr)
                self.assertFalse(
                    (self._on_demand_dir(ws_c) / "alpha.md").exists()
                )
                self.assertEqual(registry_c.read_text(encoding="utf-8"), payload)

        # Symlink registry file fails closed exit 2.
        ws_s = self._make_ws(["alpha"])
        state_s = ws_s.state_dir
        state_s.mkdir(parents=True)
        target = ws_s.root / "target-registry.json"
        target.write_text("{}", encoding="utf-8")
        os.symlink(target, self._registry_path(state_s))
        symlink_reg = self._install(ws_s, state_s)
        self.assertEqual(symlink_reg.returncode, 2, symlink_reg.stderr)
        self.assertIn("symlink", symlink_reg.stderr)
        self.assertFalse((self._on_demand_dir(ws_s) / "alpha.md").exists())

    def test_prune_zero_entry_and_manifest_id_rename(self):
        ws = self._make_ws(["alpha"])
        state = ws.state_dir
        self.assertEqual(self._install(ws, state).returncode, 0)
        on_demand = self._on_demand_dir(ws)
        self.assertTrue((on_demand / "alpha.md").is_file())
        ws.manifest["on_demand"] = []
        ws.write_manifest()
        zero = self._install(ws, state, "--prune")
        self.assertEqual(zero.returncode, 0, zero.stderr)
        self.assertIn("nothing to install", zero.stdout)
        self.assertIn("removed=1", zero.stdout)
        self.assertFalse((on_demand / "alpha.md").exists())
        doc = self._load_registry(state)
        root_key = next(iter(doc["roots"]))
        self.assertEqual(doc["roots"][root_key]["bot-a"]["targets"], {})

        # Same deploy.target with a renamed manifest id keeps one bucket and
        # updates last_manifest_id.
        ws2 = self._make_ws(["alpha"])
        state2 = ws2.state_dir
        self.assertEqual(self._install(ws2, state2).returncode, 0)
        ws2.manifest = base_manifest(
            role="worker",
            bot_id="worker-two",
            includes=["builtin:templates/roles/worker.md"],
            on_demand=[self._entry("alpha")],
            deploy={"target": "bot-a", "via": "updateBot"},
        )
        ws2.profile["workers"]["worker-two"] = dict(
            ws2.profile["workers"]["worker-one"], name="Worker Two"
        )
        ws2.write_profile()
        ws2.write_manifest()
        renamed = self._install(ws2, state2)
        self.assertEqual(renamed.returncode, 0, renamed.stderr)
        doc2 = self._load_registry(state2)
        root_key2 = next(iter(doc2["roots"]))
        bucket = doc2["roots"][root_key2]["bot-a"]
        self.assertEqual(bucket["last_manifest_id"], "worker-two")
        self.assertEqual(set(bucket["targets"]), {"alpha"})

    def test_state_dir_precedence_and_prune_requirement(self):
        # Only --install-root: no real home state is created.
        ws = self._make_ws(["alpha"])
        fake_home = ws.root / "fake-home"
        fake_home.mkdir()
        only_root = self._install(ws, None, env={"HOME": str(fake_home)})
        self.assertEqual(only_root.returncode, 0, only_root.stderr)
        self.assertTrue((self._on_demand_dir(ws) / "alpha.md").is_file())
        self.assertFalse((fake_home / ".codync").exists())

        # --prune without any resolvable state dir is exit 2 and writes nothing.
        ws_prune = self._make_ws(["alpha"])
        missing = self._install(ws_prune, None, "--prune")
        self.assertEqual(missing.returncode, 2, missing.stderr)
        self.assertIn("--state-dir", missing.stderr)
        self.assertIn("--codync-home", missing.stderr)
        self.assertFalse((self._on_demand_dir(ws_prune) / "alpha.md").exists())

        # Explicit --codync-home enables the default registry path.
        ws_home = self._make_ws(["alpha"])
        home = ws_home.root / "codync-home"
        args = ws_home.compile_args("install-on-demand") + [
            "--codync-home",
            str(home),
        ]
        proc = run_cli(args)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        registry = home / "bpc.manage" / "state" / "on_demand-registry.json"
        self.assertTrue(registry.is_file())
        if os.name == "posix":
            self.assertEqual(stat.S_IMODE(registry.stat().st_mode), 0o600)
            self.assertEqual(
                stat.S_IMODE(registry.parent.stat().st_mode), 0o700
            )

        # Non-empty CODYNC_HOME enables registry; empty is treated as unset.
        ws_env = self._make_ws(["alpha"])
        env_home = ws_env.root / "env-home"
        env_proc = self._install(ws_env, None, env={"CODYNC_HOME": str(env_home)})
        self.assertEqual(env_proc.returncode, 0, env_proc.stderr)
        self.assertTrue(
            (env_home / "bpc.manage" / "state" / "on_demand-registry.json").is_file()
        )
        ws_empty = self._make_ws(["alpha"])
        fake_home2 = ws_empty.root / "fake-home"
        fake_home2.mkdir()
        empty_env = self._install(
            ws_empty,
            None,
            env={"HOME": str(fake_home2), "CODYNC_HOME": ""},
        )
        self.assertEqual(empty_env.returncode, 0, empty_env.stderr)
        self.assertFalse((fake_home2 / ".codync").exists())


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
            ("admin-one", [], "profile/locks/budgets.", "admin", "(none)"),
            ("lead-one", [], "bounds+acceptance", "lead", "(none)"),
            ("worker-code", [], "report outcome", "member", "worker:code"),
            ("lens-verdict", [], "external criteria, not proposer framing", "member", "lens:verdict_only"),
            ("worker-design", [], "report outcome", "member", "worker:design, lens:direct_patch"),
            ("worker-design", ["builtin:templates/roles/lens.md"], "external criteria, not proposer framing", "member", "worker:design, lens:direct_patch"),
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

    def test_multi_company_selection_and_organization_variables(self):
        ws = Workspace(self)
        ws.profile = new_shape_profile()
        ws.write_local(
            "vars.md",
            "---\nid: vars-frag\n---\n"
            "{{organization.id}}|{{organization.name}}|{{company.id}}|{{company.name}}\n",
        )
        ws.manifest = base_manifest(
            role="member",
            bot_id="worker-code",
            company="example-org-labs",
            includes=["builtin:templates/roles/worker.md", "local:vars.md"],
            deploy={"target": "worker-code", "via": "updateBot"},
        )
        ws.setup_files()
        out = ws.root / "labs.md"
        proc = run_cli(ws.compile_args("build") + ["--out", str(out)])
        self.assertEqual(proc.returncode, 0, proc.stderr)
        text = out.read_text(encoding="utf-8")
        self.assertIn("in Example Organization Labs.", text)
        self.assertIn(
            "example-org|Example Organization|example-org-labs|Example Organization Labs",
            text,
        )

        # Unknown company is deterministic exit 1.
        ws_unknown = Workspace(self)
        ws_unknown.profile = new_shape_profile()
        ws_unknown.manifest = base_manifest(
            role="member",
            bot_id="worker-code",
            company="missing-company",
            includes=["builtin:templates/roles/worker.md"],
            deploy={"target": "worker-code", "via": "updateBot"},
        )
        ws_unknown.setup_files()
        unknown = run_cli(ws_unknown.compile_args("validate"))
        self.assertEqual(unknown.returncode, 1, unknown.stderr)
        self.assertIn("missing-company", unknown.stderr)
        self.assertIn("not declared", unknown.stderr)

        # Member company must equal manifest.company even when both are declared.
        ws_mismatch = Workspace(self)
        profile = new_shape_profile()
        profile["members"]["worker-code"]["company"] = "example-org"
        ws_mismatch.profile = profile
        ws_mismatch.manifest = base_manifest(
            role="member",
            bot_id="worker-code",
            company="example-org-labs",
            includes=["builtin:templates/roles/worker.md"],
            deploy={"target": "worker-code", "via": "updateBot"},
        )
        ws_mismatch.setup_files()
        mismatch = run_cli(ws_mismatch.compile_args("validate"))
        self.assertEqual(mismatch.returncode, 1, mismatch.stderr)
        self.assertIn("does not match manifest.company", mismatch.stderr)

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
            "legacy.md",
            "---\nid: legacy-role\nrole: worker\nlocked: false\n---\n"
            "<!-- bpc.manage:section id=hard-red-lines locked=true -->\n"
            "## Hard red lines\n\nLegacy locked red lines.\n"
            "<!-- /bpc.manage:section -->\n",
        )
        ws.write_local(
            "shared/policy.md",
            "---\nid: shared-policy\nlocked: true\n---\n"
            "<!-- bpc.manage:section id=hard-red-lines locked=true -->\n"
            "## 硬红线\n\n- 只经宿主公开 updateBot 下发。\n"
            "<!-- /bpc.manage:section -->\n",
        )
        ws.manifest = base_manifest(
            includes=["local:legacy.md"], policy="local:shared/policy.md"
        )
        ws.setup_files()
        out = ws.root / "out.md"
        proc = run_cli(ws.compile_args("build") + ["--out", str(out)])
        self.assertEqual(proc.returncode, 0, proc.stderr)
        text = out.read_text(encoding="utf-8")
        self.assertIn("## 硬红线", text)
        self.assertNotIn("## Hard red lines", text)
        self.assertNotIn("Legacy locked red lines", text)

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
        ws.manifest = base_manifest(
            includes=["local:legacy.md"],
            policy="local:shared/policy.md#hard-red-lines",
        )
        ws.write_manifest()
        section_ref = run_cli(ws.compile_args("validate"))
        self.assertEqual(section_ref.returncode, 1)
        self.assertIn("whole fragment", section_ref.stderr)

        ws.manifest = base_manifest(includes=["local:legacy.md"])
        ws.write_manifest()
        default_out = ws.root / "default.md"
        default = run_cli(ws.compile_args("build") + ["--out", str(default_out)])
        self.assertEqual(default.returncode, 0, default.stderr)
        default_text = default_out.read_text(encoding="utf-8")
        self.assertIn("## Hard red lines", default_text)
        self.assertIn("Legacy locked red lines.", default_text)

    def test_warn_chars_default_2000_and_max_3800(self):
        ws = Workspace(self)
        ws.write_local("body.md", "---\nid: body-frag\n---\n")
        body = ws.deploy_dir / "body.md"
        body.write_text("---\nid: body-frag\n---\n" + "A" * 1999 + "\n", encoding="utf-8")
        ws.manifest = base_manifest(includes=["local:body.md"])
        del ws.manifest["budget"]
        ws.setup_files()
        out = ws.root / "out.md"
        ok = run_cli(ws.compile_args("build") + ["--out", str(out)])
        self.assertEqual(ok.returncode, 0, ok.stderr)
        summary = parse_summary(ok.stdout)
        self.assertEqual(int(summary["chars"]), 2000)
        self.assertEqual(summary["budget"], "ok")
        self.assertNotIn("WARNING", ok.stderr)

        body.write_text("---\nid: body-frag\n---\n" + "A" * 2000 + "\n", encoding="utf-8")
        warn = run_cli(ws.compile_args("build") + ["--out", str(out)])
        self.assertEqual(warn.returncode, 0, warn.stderr)
        self.assertEqual(parse_summary(warn.stdout)["budget"], "warn")
        self.assertIn("WARNING", warn.stderr)
        self.assertIn("warn_chars 2000", warn.stderr)

        body.write_text("---\nid: body-frag\n---\n" + "A" * 3800 + "\n", encoding="utf-8")
        fail = run_cli(ws.compile_args("build") + ["--out", str(out)])
        self.assertEqual(fail.returncode, 1)
        self.assertIn("max_chars 3800", fail.stderr)


class ReservedSectionTests(unittest.TestCase):
    def test_reserved_sections_merge_order_multiple_contributors(self):
        ws = Workspace(self)
        ws.write_local(
            "id.md",
            "---\nid: frag-id\n---\n"
            "<!-- bpc.manage:section id=identity locked=true -->\n"
            "# Identity\n\nYou are {{bot.name}}.\n"
            "<!-- /bpc.manage:section -->\n",
        )
        ws.write_local(
            "a.md",
            "---\nid: frag-a\n---\n"
            "<!-- bpc.manage:section id=core-reflexes locked=false -->\n"
            "# Core Reflexes (WHEN -> DO)\n\n"
            "- WHEN alpha -> DO first.\n"
            "<!-- /bpc.manage:section -->\n"
            "<!-- bpc.manage:section id=hard-prohibitions locked=true -->\n"
            "# Hard Prohibitions (NEVER)\n\n"
            "- NEVER alpha ban.\n"
            "<!-- /bpc.manage:section -->\n",
        )
        ws.write_local(
            "b.md",
            "---\nid: frag-b\n---\n"
            "<!-- bpc.manage:section id=core-reflexes locked=false -->\n"
            "# Core Reflexes (WHEN -> DO)\n\n"
            "- WHEN beta -> DO second.\n"
            "<!-- /bpc.manage:section -->\n"
            "<!-- bpc.manage:section id=hard-prohibitions locked=true -->\n"
            "# Hard Prohibitions (NEVER)\n\n"
            "- NEVER beta ban.\n"
            "<!-- /bpc.manage:section -->\n",
        )
        ws.manifest = base_manifest(
            includes=["local:id.md", "local:a.md", "local:b.md"]
        )
        ws.setup_files()
        out = ws.root / "out.md"
        proc = run_cli(ws.compile_args("build") + ["--out", str(out)])
        self.assertEqual(proc.returncode, 0, proc.stderr)
        text = out.read_text(encoding="utf-8")
        self.assertEqual(text.count("# Identity"), 1)
        self.assertEqual(text.count("# Core Reflexes (WHEN -> DO)"), 1)
        self.assertEqual(text.count("# Hard Prohibitions (NEVER)"), 1)
        order = [
            "You are Worker One.",
            "- WHEN alpha -> DO first.",
            "- WHEN beta -> DO second.",
            "- NEVER alpha ban.",
            "- NEVER beta ban.",
        ]
        positions = [text.index(item) for item in order]
        self.assertEqual(positions, sorted(positions))
        self.assertLess(
            text.index("# Identity"), text.index("# Core Reflexes (WHEN -> DO)")
        )
        self.assertLess(
            text.index("# Core Reflexes (WHEN -> DO)"),
            text.index("# Hard Prohibitions (NEVER)"),
        )

    def test_reserved_override_and_template_whole_override_rejected(self):
        targets = [
            "role-worker#identity",
            "role-worker#core-reflexes",
            "role-worker#hard-prohibitions",
            "role-worker",
        ]
        for target in targets:
            with self.subTest(target=target):
                ws = Workspace(self)
                ws.write_local(
                    "patch.md", "---\nid: patch-frag\n---\nPatch body.\n"
                )
                ws.manifest = base_manifest(
                    includes=["builtin:templates/roles/worker.md"],
                    overrides=[
                        {
                            "target": target,
                            "with": "local:patch.md",
                            "reason": "try to override reserved template content",
                        }
                    ],
                )
                ws.setup_files()
                proc = run_cli(ws.compile_args("validate"))
                self.assertEqual(proc.returncode, 1, proc.stderr)
                self.assertIn("reserved", proc.stderr)
                self.assertNotIn("Traceback", proc.stderr)

    def test_identity_duplicate_unlocked_and_empty_body_errors(self):
        # Two distinct fragments contributing identity -> exit 1.
        ws = Workspace(self)
        for name in ("id-a.md", "id-b.md"):
            ws.write_local(
                name,
                f"---\nid: {name[:-3]}\n---\n"
                "<!-- bpc.manage:section id=identity locked=true -->\n"
                "# Identity\n\nIdentity body.\n"
                "<!-- /bpc.manage:section -->\n",
            )
        ws.manifest = base_manifest(includes=["local:id-a.md", "local:id-b.md"])
        ws.setup_files()
        duplicate = run_cli(ws.compile_args("validate"))
        self.assertEqual(duplicate.returncode, 1, duplicate.stderr)
        self.assertIn("identity", duplicate.stderr)
        self.assertIn("exactly one contributor", duplicate.stderr)
        self.assertNotIn("Traceback", duplicate.stderr)

        # Unlocked identity -> exit 1.
        ws = Workspace(self)
        ws.write_local(
            "id.md",
            "---\nid: frag-id\n---\n"
            "<!-- bpc.manage:section id=identity locked=false -->\n"
            "# Identity\n\nIdentity body.\n"
            "<!-- /bpc.manage:section -->\n",
        )
        ws.manifest = base_manifest(includes=["local:id.md"])
        ws.setup_files()
        unlocked = run_cli(ws.compile_args("validate"))
        self.assertEqual(unlocked.returncode, 1, unlocked.stderr)
        self.assertIn("identity", unlocked.stderr)
        self.assertIn("locked", unlocked.stderr)

        # Same fragment address included twice -> duplicate address exit 1.
        ws = Workspace(self)
        ws.write_local(
            "id.md",
            "---\nid: frag-id\n---\n"
            "<!-- bpc.manage:section id=identity locked=true -->\n"
            "# Identity\n\nIdentity body.\n"
            "<!-- /bpc.manage:section -->\n",
        )
        ws.manifest = base_manifest(
            includes=["local:id.md", "local:id.md#identity"]
        )
        ws.setup_files()
        duplicate_address = run_cli(ws.compile_args("validate"))
        self.assertEqual(duplicate_address.returncode, 1, duplicate_address.stderr)
        self.assertIn("duplicate address", duplicate_address.stderr)

        # Empty reserved section body -> exit 1.
        ws = Workspace(self)
        ws.write_local(
            "empty.md",
            "---\nid: empty-frag\n---\n"
            "<!-- bpc.manage:section id=core-reflexes locked=false -->\n"
            "# Core Reflexes (WHEN -> DO)\n\n"
            "<!-- /bpc.manage:section -->\n",
        )
        ws.manifest = base_manifest(includes=["local:empty.md"])
        ws.setup_files()
        empty = run_cli(ws.compile_args("validate"))
        self.assertEqual(empty.returncode, 1, empty.stderr)
        self.assertIn("empty body", empty.stderr)
        self.assertNotIn("Traceback", empty.stderr)

    def test_compiler_owned_on_demand_pointers_section_rejected(self):
        ws = Workspace(self)
        ws.write_local(
            "owned.md",
            "---\nid: owned-frag\n---\n"
            "<!-- bpc.manage:section id=on-demand-pointers locked=false -->\n"
            "## Pointers\n\nFake pointers.\n"
            "<!-- /bpc.manage:section -->\n",
        )
        ws.manifest = base_manifest(includes=["local:owned.md"])
        ws.setup_files()
        proc = run_cli(ws.compile_args("validate"))
        self.assertEqual(proc.returncode, 1, proc.stderr)
        self.assertIn("compiler-owned", proc.stderr)
        self.assertNotIn("Traceback", proc.stderr)

    def test_policy_with_reserved_template_rejected(self):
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
        proc = run_cli(ws.compile_args("validate"))
        self.assertEqual(proc.returncode, 1, proc.stderr)
        self.assertIn("policy", proc.stderr)
        self.assertIn("reserved", proc.stderr)
        self.assertIn("local org layer", proc.stderr)
        self.assertNotIn("Traceback", proc.stderr)


class RuleMarkerTests(unittest.TestCase):
    IDENTITY = (
        "---\nid: id-frag\n---\n"
        "<!-- bpc.manage:section id=identity locked=true -->\n"
        "# Identity\n\nI am {{bot.name}}.\n"
        "<!-- /bpc.manage:section -->\n"
    )

    def _core(self, fragment_id, rules, *, locked=False):
        body = "\n".join(rules)
        return (
            f"---\nid: {fragment_id}\n---\n"
            f"<!-- bpc.manage:section id=core-reflexes locked={str(locked).lower()} -->\n"
            f"# Core Reflexes (WHEN -> DO)\n\n{body}\n"
            "<!-- /bpc.manage:section -->\n"
        )

    def _hard(self, fragment_id, rules):
        body = "\n".join(rules)
        return (
            f"---\nid: {fragment_id}\n---\n"
            "<!-- bpc.manage:section id=hard-prohibitions locked=true -->\n"
            "# Hard Prohibitions (NEVER)\n\n"
            f"{body}\n"
            "<!-- /bpc.manage:section -->\n"
        )

    def _builtin_args(self, ws, builtin_dir, command="validate", extra=None):
        args = ws.compile_args(command)
        index = args.index("--builtin-root")
        args[index + 1] = str(builtin_dir)
        return run_cli(args + (extra or []))

    def test_local_replaces_builtin_regardless_of_include_order(self):
        for order in (
            ["builtin:templates/roles/worker.md", "local:override.md"],
            ["local:override.md", "builtin:templates/roles/worker.md"],
        ):
            with self.subTest(order=order[0]):
                ws = Workspace(self)
                ws.write_local(
                    "override.md",
                    self._core(
                        "local-override",
                        [
                            "- WHEN local task -> DO local winner. "
                            "<!-- bpc.manage:rule id=worker.task -->"
                        ],
                    ),
                )
                ws.manifest = base_manifest(includes=order)
                ws.setup_files()
                out = ws.root / "out.md"
                proc = run_cli(ws.compile_args("build") + ["--out", str(out)])
                self.assertEqual(proc.returncode, 0, proc.stderr)
                text = out.read_text(encoding="utf-8")
                self.assertIn("WHEN local task -> DO local winner.", text)
                self.assertNotIn("WHEN tasked -> DO execute; report outcome.", text)
                self.assertNotIn("bpc.manage:rule", text)
                self.assertEqual(text.count("local task"), 1)

    def test_same_id_identical_bodies_dedupe(self):
        ws = Workspace(self)
        ws.write_local(
            "dup-identical.md",
            self._core(
                "dup-identical",
                [
                    "- WHEN tasked -> DO execute; report outcome. "
                    "<!-- bpc.manage:rule id=worker.task -->"
                ],
            ),
        )
        ws.manifest = base_manifest(
            includes=["builtin:templates/roles/worker.md", "local:dup-identical.md"]
        )
        ws.setup_files()
        out = ws.root / "out.md"
        proc = run_cli(ws.compile_args("build") + ["--out", str(out)])
        self.assertEqual(proc.returncode, 0, proc.stderr)
        text = out.read_text(encoding="utf-8")
        self.assertEqual(text.count("WHEN tasked -> DO execute; report outcome."), 1)
        self.assertNotIn("bpc.manage:rule", text)

        # Identical rule id/body across two local contributors also dedupes.
        ws2 = Workspace(self)
        ws2.write_local("id.md", self.IDENTITY)
        ws2.write_local("hard.md", self._hard("hard-frag", ["- NEVER skip checks."]))
        ws2.write_local(
            "a.md",
            self._core(
                "frag-a",
                ["- WHEN shared -> DO same body. <!-- bpc.manage:rule id=shared.rule -->"],
            ),
        )
        ws2.write_local(
            "b.md",
            self._core(
                "frag-b",
                ["- when   shared -> do same body。 <!-- bpc.manage:rule id=shared.rule -->"],
            ),
        )
        ws2.manifest = base_manifest(
            includes=["local:id.md", "local:hard.md", "local:a.md", "local:b.md"]
        )
        ws2.setup_files()
        out2 = ws2.root / "out2.md"
        proc2 = run_cli(ws2.compile_args("build") + ["--out", str(out2)])
        self.assertEqual(proc2.returncode, 0, proc2.stderr)
        text2 = out2.read_text(encoding="utf-8")
        self.assertEqual(text2.lower().count("when shared -> do same body"), 1)
        self.assertNotIn("bpc.manage:rule", text2)

    def test_builtin_and_local_conflicts(self):
        # Two builtin contributors with the same id and different bodies.
        ws = Workspace(self)
        builtin = ws.root / "builtin"
        builtin.mkdir()
        (builtin / "id.md").write_text(self.IDENTITY, encoding="utf-8")
        (builtin / "b1.md").write_text(
            self._core(
                "builtin-one",
                ["- WHEN builtin -> DO first. <!-- bpc.manage:rule id=shared.rule -->"],
            ),
            encoding="utf-8",
        )
        (builtin / "b2.md").write_text(
            self._core(
                "builtin-two",
                ["- WHEN builtin -> DO second. <!-- bpc.manage:rule id=shared.rule -->"],
            ),
            encoding="utf-8",
        )
        ws.manifest = base_manifest(
            includes=["builtin:id.md", "builtin:b1.md", "builtin:b2.md"]
        )
        ws.setup_files()
        proc = self._builtin_args(ws, builtin)
        self.assertEqual(proc.returncode, 1, proc.stderr)
        self.assertIn("shared.rule", proc.stderr)
        self.assertIn("conflict", proc.stderr)

        # Two local contributors with the same id and different bodies.
        ws2 = Workspace(self)
        ws2.write_local("id.md", self.IDENTITY)
        ws2.write_local(
            "l1.md",
            self._core(
                "local-one",
                ["- WHEN local -> DO first. <!-- bpc.manage:rule id=local.rule -->"],
            ),
        )
        ws2.write_local(
            "l2.md",
            self._core(
                "local-two",
                ["- WHEN local -> DO second. <!-- bpc.manage:rule id=local.rule -->"],
            ),
        )
        ws2.manifest = base_manifest(
            includes=["local:id.md", "local:l1.md", "local:l2.md"]
        )
        ws2.setup_files()
        proc2 = run_cli(ws2.compile_args("validate"))
        self.assertEqual(proc2.returncode, 1, proc2.stderr)
        self.assertIn("local.rule", proc2.stderr)
        self.assertIn("conflict", proc2.stderr)

    def test_locked_prohibition_replacement_rejected(self):
        ws = Workspace(self)
        ws.write_local(
            "override.md",
            self._hard(
                "local-hard",
                [
                    "- NEVER bypass locks or conflicts; local replacement. "
                    "<!-- bpc.manage:rule id=prohibition.locks -->"
                ],
            ),
        )
        ws.manifest = base_manifest(
            includes=["builtin:templates/roles/worker.md", "local:override.md"]
        )
        ws.setup_files()
        proc = run_cli(ws.compile_args("validate"))
        self.assertEqual(proc.returncode, 1, proc.stderr)
        self.assertIn("locked conflict", proc.stderr)
        self.assertIn("prohibition.locks", proc.stderr)

        # Identical locked body dedupes.
        ws2 = Workspace(self)
        ws2.write_local(
            "same.md",
            self._hard(
                "local-hard-same",
                [
                    "- NEVER bypass locks or conflicts; fail closed. "
                    "<!-- bpc.manage:rule id=prohibition.locks -->"
                ],
            ),
        )
        ws2.manifest = base_manifest(
            includes=["builtin:templates/roles/worker.md", "local:same.md"]
        )
        ws2.setup_files()
        out = ws2.root / "out.md"
        ok = run_cli(ws2.compile_args("build") + ["--out", str(out)])
        self.assertEqual(ok.returncode, 0, ok.stderr)
        text = out.read_text(encoding="utf-8")
        self.assertEqual(text.count("NEVER bypass locks or conflicts; fail closed."), 1)

    def test_malformed_unsupported_and_duplicate_markers(self):
        bad_cases = [
            (
                "malformed missing id",
                "override.md",
                self._core(
                    "malformed",
                    ["- WHEN x -> DO y. <!-- bpc.manage:rule -->"],
                ),
                "malformed",
            ),
            (
                "malformed bad id",
                "override.md",
                self._core(
                    "malformed",
                    ["- WHEN x -> DO y. <!-- bpc.manage:rule id=Bad_ID -->"],
                ),
                "malformed",
            ),
            (
                "marker not trailing",
                "override.md",
                self._core(
                    "malformed",
                    [
                        "- WHEN x -> DO y. <!-- bpc.manage:rule id=worker.x --> extra"
                    ],
                ),
                "malformed",
            ),
            (
                "marker non-bullet",
                "override.md",
                self._core(
                    "malformed",
                    ["WHEN x -> DO y. <!-- bpc.manage:rule id=worker.x -->"],
                ),
                "malformed",
            ),
            (
                "duplicate id in one contribution",
                "override.md",
                self._core(
                    "malformed",
                    [
                        "- WHEN x -> DO y. <!-- bpc.manage:rule id=worker.x -->",
                        "- WHEN z -> DO w. <!-- bpc.manage:rule id=worker.x -->",
                    ],
                ),
                "duplicate rule id",
            ),
            (
                "marker in identity",
                "identity.md",
                "---\nid: identity-bad\n---\n"
                "<!-- bpc.manage:section id=identity locked=true -->\n"
                "# Identity\n\n- WHO x -> DO y. <!-- bpc.manage:rule id=identity.x -->\n"
                "<!-- /bpc.manage:section -->\n",
                "not allowed",
            ),
            (
                "marker in non-reserved section",
                "nonreserved.md",
                "---\nid: nonreserved\n---\n"
                "<!-- bpc.manage:section id=rules locked=false -->\n"
                "## Rules\n\n- WHEN x -> DO y. <!-- bpc.manage:rule id=rules.x -->\n"
                "<!-- /bpc.manage:section -->\n",
                "not allowed",
            ),
            (
                "marker in legacy fragment",
                "legacy-marker.md",
                "---\nid: legacy-marker\n---\n"
                "- WHEN x -> DO y. <!-- bpc.manage:rule id=legacy.x -->\n",
                "not allowed",
            ),
        ]
        for label, filename, text, needle in bad_cases:
            with self.subTest(label=label):
                ws = Workspace(self)
                ws.write_local(filename, text)
                if filename == "identity.md":
                    includes = ["local:identity.md"]
                elif filename == "nonreserved.md" or filename == "legacy-marker.md":
                    includes = ["local:" + filename]
                else:
                    includes = [
                        "builtin:templates/roles/worker.md",
                        "local:override.md",
                    ]
                ws.manifest = base_manifest(includes=includes)
                ws.setup_files()
                proc = run_cli(ws.compile_args("validate"))
                self.assertEqual(proc.returncode, 1, proc.stderr)
                self.assertIn(needle, proc.stderr)
                self.assertNotIn("Traceback", proc.stderr)

    def test_legacy_fragments_unchanged_and_duplicate_detection_interaction(self):
        ws = Workspace(self)
        ws.write_local(
            "legacy.md",
            "---\nid: legacy-frag\n---\n"
            "- WHEN legacy -> DO keep original bullets.\n"
            "- WHEN other -> DO unchanged.\n",
        )
        ws.manifest = base_manifest(includes=["local:legacy.md"])
        ws.setup_files()
        out = ws.root / "out.md"
        proc = run_cli(ws.compile_args("build") + ["--out", str(out)])
        self.assertEqual(proc.returncode, 0, proc.stderr)
        text = out.read_text(encoding="utf-8")
        self.assertIn("- WHEN legacy -> DO keep original bullets.", text)
        self.assertIn("- WHEN other -> DO unchanged.", text)
        self.assertNotIn("bpc.manage:rule", text)

        # Distinct rule ids whose bodies normalize to the same line still fail
        # check_duplicate_lines after reserved merge.
        ws2 = Workspace(self)
        ws2.write_local("id.md", self.IDENTITY)
        ws2.write_local(
            "dup.md",
            self._core(
                "dup-bodies",
                [
                    "- WHEN same -> DO same. <!-- bpc.manage:rule id=dup.one -->",
                    "- when   same -> do same。 <!-- bpc.manage:rule id=dup.two -->",
                ],
            ),
        )
        ws2.manifest = base_manifest(includes=["local:id.md", "local:dup.md"])
        ws2.setup_files()
        dup = run_cli(ws2.compile_args("validate"))
        self.assertEqual(dup.returncode, 1, dup.stderr)
        self.assertIn("duplicate instruction line", dup.stderr)


class DuplicateLineTests(unittest.TestCase):
    def test_duplicate_rule_detection_and_normalization(self):
        # Same section: list marker, case, whitespace, trailing punctuation.
        ws = Workspace(self)
        ws.write_local(
            "dup.md",
            "---\nid: dup-frag\n---\n"
            "<!-- bpc.manage:section id=rules locked=false -->\n"
            "## Rules\n\n"
            "- WHEN Check -> DO Verify.\n"
            "* when   check  ->  do verify。\n"
            "<!-- /bpc.manage:section -->\n",
        )
        ws.manifest = base_manifest(includes=["local:dup.md"])
        ws.setup_files()
        same = run_cli(ws.compile_args("validate"))
        self.assertEqual(same.returncode, 1, same.stderr)
        self.assertIn("duplicate instruction line", same.stderr)
        self.assertIn("when check -> do verify", same.stderr)
        self.assertIn("Rules", same.stderr)
        self.assertNotIn("Traceback", same.stderr)

        # Cross-section duplicate with numbered list marker.
        ws = Workspace(self)
        ws.write_local(
            "one.md",
            "---\nid: frag-one\n---\n"
            "<!-- bpc.manage:section id=one locked=false -->\n"
            "## One\n\n- Rule X.\n"
            "<!-- /bpc.manage:section -->\n",
        )
        ws.write_local(
            "two.md",
            "---\nid: frag-two\n---\n"
            "<!-- bpc.manage:section id=two locked=false -->\n"
            "## Two\n\n1) rule x\n"
            "<!-- /bpc.manage:section -->\n",
        )
        ws.manifest = base_manifest(includes=["local:one.md", "local:two.md"])
        ws.setup_files()
        cross = run_cli(ws.compile_args("validate"))
        self.assertEqual(cross.returncode, 1, cross.stderr)
        self.assertIn("duplicate instruction line", cross.stderr)
        self.assertIn("rule x", cross.stderr)
        self.assertIn("One", cross.stderr)
        self.assertIn("Two", cross.stderr)

    def test_duplicate_generated_pointer_and_code_fences_ignored(self):
        # Generated pointer bullet duplicates a fragment line.
        ws = Workspace(self)
        target = str(
            ws.install_root / "bpc.manage" / "on_demand" / "org-index.md"
        )
        ws.write_local("on_demand/index.md", "# Org index\n")
        ws.write_local(
            "ptr.md",
            "---\nid: ptr-frag\n---\n"
            f"- org-index: WHEN org index -> Read {target}\n",
        )
        ws.manifest = base_manifest(
            includes=["local:ptr.md"],
            on_demand=[
                {
                    "id": "org-index",
                    "ref": "local:on_demand/index.md",
                    "triggers": ["org index"],
                }
            ],
        )
        ws.setup_files()
        generated = run_cli(ws.compile_args("install-on-demand"))
        self.assertEqual(generated.returncode, 1, generated.stderr)
        self.assertIn("duplicate instruction line", generated.stderr)
        self.assertIn("On-Demand Pointers", generated.stderr)
        self.assertNotIn("Traceback", generated.stderr)

        # Duplicate lines inside fenced code and punctuation-only lines ignored.
        ws = Workspace(self)
        ws.write_local(
            "fenced.md",
            "---\nid: fence-frag\n---\n"
            "Outside one.\n"
            "```md\n"
            "- Duplicate fence line.\n"
            "* duplicate   fence line。\n"
            "```\n"
            "Outside two.\n"
            "---\n"
            "---\n",
        )
        ws.manifest = base_manifest(includes=["local:fenced.md"])
        ws.setup_files()
        out = ws.root / "out.md"
        ok = run_cli(ws.compile_args("build") + ["--out", str(out)])
        self.assertEqual(ok.returncode, 0, ok.stderr)
        text = out.read_text(encoding="utf-8")
        self.assertIn("Outside one.", text)
        self.assertIn("Outside two.", text)


class OnDemandResidentTests(unittest.TestCase):
    def test_non_resident_on_demand_installed_but_not_pointed(self):
        ws = Workspace(self)
        layer3_target_preview = (
            ws.install_root / "bpc.manage" / "on_demand" / "layer3-note.md"
        )
        ws.write_local(
            "on_demand/deep-review.md",
            f"# Deep review\n\nSee {layer3_target_preview}\n",
        )
        ws.write_local("on_demand/layer3-note.md", "# Layer3 note\n")
        ws.manifest = base_manifest(
            on_demand=[
                {
                    "id": "deep-review",
                    "ref": "local:on_demand/deep-review.md",
                    "triggers": ["deep review"],
                },
                {
                    "id": "layer3-note",
                    "ref": "local:on_demand/layer3-note.md",
                    "triggers": ["layer3"],
                    "resident": False,
                },
            ]
        )
        ws.setup_files()
        install = run_cli(ws.compile_args("install-on-demand"))
        self.assertEqual(install.returncode, 0, install.stderr)
        resident_target = ws.install_root / "bpc.manage" / "on_demand" / "deep-review.md"
        layer3_target = ws.install_root / "bpc.manage" / "on_demand" / "layer3-note.md"
        self.assertTrue(resident_target.is_file())
        self.assertTrue(layer3_target.is_file())

        validate = run_cli(ws.compile_args("validate"))
        self.assertEqual(validate.returncode, 0, validate.stderr)
        self.assertIn("on_demand=2", validate.stdout)
        out = ws.root / "out.md"
        build = run_cli(ws.compile_args("build") + ["--out", str(out)])
        self.assertEqual(build.returncode, 0, build.stderr)
        text = out.read_text(encoding="utf-8")
        self.assertIn("# On-Demand Pointers", text)
        self.assertIn("deep-review: WHEN deep review -> Read ", text)
        self.assertNotIn("layer3-note", text)
        self.assertNotIn(str(layer3_target), text)

        # Non-resident targets are still hash/mode verified.
        os.chmod(layer3_target, 0o644)
        layer3_target.write_text("tampered\n", encoding="utf-8")
        os.chmod(layer3_target, 0o444)
        drift = run_cli(ws.compile_args("validate"))
        self.assertEqual(drift.returncode, 1, drift.stderr)
        self.assertIn("hash mismatch", drift.stderr)
        os.chmod(layer3_target, 0o644)
        layer3_target.unlink()
        missing = run_cli(ws.compile_args("validate"))
        self.assertEqual(missing.returncode, 1, missing.stderr)
        self.assertIn("not installed", missing.stderr)

        # All non-resident entries -> no pointer section emitted, but the
        # installed path is still referenced from compiled text.
        ws2 = Workspace(self)
        ws2.write_local("on_demand/only-layer3.md", "# Layer3 only\n")
        layer3_only_target = (
            ws2.install_root / "bpc.manage" / "on_demand" / "only-layer3.md"
        )
        ws2.write_local(
            "refs.md",
            f"---\nid: refs-frag\n---\nSee {layer3_only_target}\n",
        )
        ws2.manifest = base_manifest(
            includes=["local:refs.md"],
            on_demand=[
                {
                    "id": "only-layer3",
                    "ref": "local:on_demand/only-layer3.md",
                    "triggers": ["layer3"],
                    "resident": False,
                }
            ],
        )
        ws2.setup_files()
        install2 = run_cli(ws2.compile_args("install-on-demand"))
        self.assertEqual(install2.returncode, 0, install2.stderr)
        out2 = ws2.root / "out2.md"
        build2 = run_cli(ws2.compile_args("build") + ["--out", str(out2)])
        self.assertEqual(build2.returncode, 0, build2.stderr)
        self.assertNotIn("# On-Demand Pointers", out2.read_text(encoding="utf-8"))

        # An unreferenced non-resident entry fails closed exit 1 and names the
        # entry and its installed path.
        ws3 = Workspace(self)
        ws3.profile = compact_profile()
        ws3.write_local("on_demand/orphan.md", "# Orphan\n")
        orphan_target = str(
            ws3.install_root / "bpc.manage" / "on_demand" / "orphan.md"
        )
        ws3.manifest = base_manifest(
            company="acme-corp",
            includes=["builtin:templates/roles/worker.md"],
            on_demand=[
                {
                    "id": "orphan",
                    "ref": "local:on_demand/orphan.md",
                    "triggers": ["orphan"],
                    "resident": False,
                }
            ],
            deploy={"target": "orphan-bot", "via": "updateBot"},
        )
        ws3.setup_files()
        orphan = run_cli(ws3.compile_args("install-on-demand"))
        self.assertEqual(orphan.returncode, 1, orphan.stderr)
        self.assertIn("orphan", orphan.stderr)
        self.assertIn(orphan_target, orphan.stderr)
        self.assertIn("not referenced", orphan.stderr)
        self.assertNotIn("Traceback", orphan.stderr)

    def test_org_index_path_validation_pass_and_fail(self):
        ws = Workspace(self)
        ws.write_local("orgs/Staff.md", "# Staff\n")
        staff_target = str(
            ws.install_root / "bpc.manage" / "on_demand" / "staff.md"
        )
        ws.write_local("orgs/index.md", f"# Org index\n- Staff: {staff_target}\n")
        ws.manifest = base_manifest(
            on_demand=[
                {
                    "id": "org-index",
                    "ref": "local:orgs/index.md",
                    "triggers": ["org index"],
                },
                {
                    "id": "staff",
                    "ref": "local:orgs/Staff.md",
                    "triggers": ["staff"],
                    "resident": False,
                },
            ]
        )
        ws.setup_files()
        install = run_cli(ws.compile_args("install-on-demand"))
        self.assertEqual(install.returncode, 0, install.stderr)
        validate = run_cli(ws.compile_args("validate"))
        self.assertEqual(validate.returncode, 0, validate.stderr)
        out = ws.root / "out.md"
        build = run_cli(ws.compile_args("build") + ["--out", str(out)])
        self.assertEqual(build.returncode, 0, build.stderr)
        text = out.read_text(encoding="utf-8")
        self.assertIn("org-index: WHEN org index -> Read ", text)
        self.assertNotIn("staff: WHEN", text)

        # Remove the installed path from org-index -> compile fails exit 1
        # before any write during install-on-demand.
        ws.write_local("orgs/index.md", "# Org index\n- Staff: missing path\n")
        failure = run_cli(ws.compile_args("install-on-demand"))
        self.assertEqual(failure.returncode, 1, failure.stderr)
        self.assertIn("staff", failure.stderr)
        self.assertIn(str(ws.install_root / "bpc.manage" / "on_demand" / "staff.md"), failure.stderr)
        self.assertIn("not referenced", failure.stderr)
        self.assertNotIn("Traceback", failure.stderr)


def strict_workspace(
    testcase,
    role="worker",
    bot_id="worker-one",
    extra_text=None,
    deploy_target=None,
    on_demand=None,
):
    ws = Workspace(testcase)
    ws.profile = compact_profile()
    ws.write_local("orgs/index.md", "# Org index\n")
    includes = [f"builtin:templates/roles/{role}.md"]
    if extra_text is not None:
        ws.write_local(
            "extra.md", "---\nid: extra-frag\n---\n" + extra_text
        )
        includes.append("local:extra.md")
    if on_demand is None:
        on_demand = [
            {
                "id": "org-index",
                "ref": "local:orgs/index.md",
                "triggers": ["org index"],
            }
        ]
    ws.manifest = base_manifest(
        role=role,
        bot_id=bot_id,
        company="acme-corp",
        includes=includes,
        on_demand=on_demand,
        deploy={"target": deploy_target or bot_id, "via": "updateBot"},
    )
    ws.setup_files()
    return ws


class StrictLayersTests(unittest.TestCase):
    def test_strict_layers_passes_clean_fixture_and_public_templates(self):
        cases = [
            ("admin", "admin-one", "admin.md"),
            ("lead", "lead-one", "lead.md"),
            ("worker", "worker-one", "worker.md"),
            ("lens", "lens-one", "lens.md"),
        ]
        for role, bot_id, _template in cases:
            with self.subTest(role=role):
                ws = strict_workspace(self, role=role, bot_id=bot_id)
                install = run_cli(ws.compile_args("install-on-demand"))
                self.assertEqual(install.returncode, 0, install.stderr)
                validate = run_cli(
                    ws.compile_args("validate") + ["--strict-layers"]
                )
                self.assertEqual(validate.returncode, 0, validate.stderr)
                out = ws.root / f"{role}-strict.md"
                build = run_cli(
                    ws.compile_args("build")
                    + ["--strict-layers", "--out", str(out)]
                )
                self.assertEqual(build.returncode, 0, build.stderr)
                headings = [
                    line for line in out.read_text(encoding="utf-8").splitlines()
                    if line.startswith("# ")
                ]
                self.assertEqual(
                    headings,
                    [
                        "# Identity",
                        "# Core Reflexes (WHEN -> DO)",
                        "# Hard Prohibitions (NEVER)",
                        "# On-Demand Pointers",
                    ],
                )

        # Non-resident Layer3 docs and their content are not scanned.
        ws = Workspace(self)
        ws.profile = compact_profile()
        ws.write_local("orgs/StaffNote.md", "# Staff note\n\nAcme Labs Avery.\n")
        staff_target = str(
            ws.install_root / "bpc.manage" / "on_demand" / "staff-note.md"
        )
        ws.write_local(
            "orgs/index.md", f"# Org index\n- Staff note: {staff_target}\n"
        )
        ws.manifest = base_manifest(
            role="worker",
            bot_id="worker-one",
            company="acme-corp",
            includes=["builtin:templates/roles/worker.md"],
            on_demand=[
                {
                    "id": "org-index",
                    "ref": "local:orgs/index.md",
                    "triggers": ["org index"],
                },
                {
                    "id": "staff-note",
                    "ref": "local:orgs/StaffNote.md",
                    "triggers": ["staff"],
                    "resident": False,
                },
            ],
            deploy={"target": "worker-one", "via": "updateBot"},
        )
        ws.setup_files()
        install = run_cli(ws.compile_args("install-on-demand"))
        self.assertEqual(install.returncode, 0, install.stderr)
        validate = run_cli(ws.compile_args("validate") + ["--strict-layers"])
        self.assertEqual(validate.returncode, 0, validate.stderr)

    def test_strict_layers_rejects_forbidden_terms(self):
        cases = [
            ("company name", "Contact Acme Labs.\n", None, "Acme Labs", None),
            ("company id", "Org acme-corp.\n", None, "acme-corp", None),
            ("member name", "Owner Avery.\n", None, "Avery", None),
            ("member key", "Member admin-one.\n", None, "admin-one", None),
            ("manifest id", "Bot worker-one.\n", None, "worker-one", None),
            (
                "manifest target",
                "Deploy deploy-bot.\n",
                "deploy-bot",
                "deploy-bot",
                None,
            ),
            ("posix home path", "Path /home/demo/secret.\n", None, "/home/", None),
            ("windows drive path", "Path D:\\secret\\file.\n", None, "D:\\", None),
            (
                "retired tool id",
                "Use codync_outreach.\n",
                None,
                "codync_outreach",
                None,
            ),
        ]
        for label, extra_text, deploy_target, needle, _ in cases:
            with self.subTest(label=label):
                ws = strict_workspace(
                    self,
                    extra_text=extra_text,
                    deploy_target=deploy_target,
                )
                install = run_cli(
                    ws.compile_args("install-on-demand") + ["--no-strict-layers"]
                )
                self.assertEqual(install.returncode, 0, install.stderr)
                proc = run_cli(ws.compile_args("validate") + ["--strict-layers"])
                self.assertEqual(proc.returncode, 1, proc.stderr)
                self.assertIn(needle, proc.stderr)
                self.assertIn("local org layer", proc.stderr)
                self.assertIn("local:extra.md", proc.stderr)
                self.assertNotIn("Traceback", proc.stderr)

        # Layer3 org stem is derived from local:orgs/ refs and matched
        # case-insensitively across resident content.
        ws = Workspace(self)
        ws.profile = compact_profile()
        ws.write_local("orgs/AcmeStaff.md", "# Acme staff\n")
        staff_target = str(
            ws.install_root / "bpc.manage" / "on_demand" / "staff.md"
        )
        ws.write_local(
            "orgs/index.md", f"# Org index\n- Staff: {staff_target}\n"
        )
        ws.write_local(
            "extra.md",
            "---\nid: extra-frag\n---\nRoster acmestaff data.\n",
        )
        ws.manifest = base_manifest(
            role="worker",
            bot_id="worker-one",
            company="acme-corp",
            includes=[
                "builtin:templates/roles/worker.md",
                "local:extra.md",
            ],
            on_demand=[
                {
                    "id": "org-index",
                    "ref": "local:orgs/index.md",
                    "triggers": ["org index"],
                },
                {
                    "id": "staff",
                    "ref": "local:orgs/AcmeStaff.md",
                    "triggers": ["staff"],
                    "resident": False,
                },
            ],
            deploy={"target": "worker-one", "via": "updateBot"},
        )
        ws.setup_files()
        install = run_cli(
            ws.compile_args("install-on-demand") + ["--no-strict-layers"]
        )
        self.assertEqual(install.returncode, 0, install.stderr)
        stem = run_cli(ws.compile_args("validate") + ["--strict-layers"])
        self.assertEqual(stem.returncode, 1, stem.stderr)
        self.assertIn("AcmeStaff", stem.stderr)
        self.assertIn("local:extra.md", stem.stderr)
        self.assertNotIn("Traceback", stem.stderr)

        # Resident on_demand compiled metadata is scanned.
        ws = strict_workspace(
            self,
            on_demand=[
                {
                    "id": "org-index",
                    "ref": "local:orgs/index.md",
                    "triggers": ["Acme Labs index"],
                }
            ],
        )
        install = run_cli(
            ws.compile_args("install-on-demand") + ["--no-strict-layers"]
        )
        self.assertEqual(install.returncode, 0, install.stderr)
        metadata = run_cli(ws.compile_args("validate") + ["--strict-layers"])
        self.assertEqual(metadata.returncode, 1, metadata.stderr)
        self.assertIn("manifest.on_demand[org-index].triggers[0]", metadata.stderr)
        self.assertIn("Acme Labs", metadata.stderr)

    def test_strict_layers_requires_exact_four_headings(self):
        # Three base headings with no resident pointers passes strict (auto and
        # forced).  The fourth On-Demand Pointers heading is optional here.
        ws = strict_workspace(self, on_demand=[])
        validate = run_cli(ws.compile_args("validate"))
        self.assertEqual(validate.returncode, 0, validate.stderr)
        forced = run_cli(ws.compile_args("validate") + ["--strict-layers"])
        self.assertEqual(forced.returncode, 0, forced.stderr)
        out = ws.root / "three.md"
        build = run_cli(ws.compile_args("build") + ["--out", str(out)])
        self.assertEqual(build.returncode, 0, build.stderr)
        headings = [
            line for line in out.read_text(encoding="utf-8").splitlines()
            if line.startswith("# ")
        ]
        self.assertEqual(
            headings,
            [
                "# Identity",
                "# Core Reflexes (WHEN -> DO)",
                "# Hard Prohibitions (NEVER)",
            ],
        )

        # Resident pointer case requires all four headings in order.
        ws_pointer = strict_workspace(self)
        install_pointer = run_cli(ws_pointer.compile_args("install-on-demand"))
        self.assertEqual(install_pointer.returncode, 0, install_pointer.stderr)
        out_pointer = ws_pointer.root / "four.md"
        build_pointer = run_cli(
            ws_pointer.compile_args("build") + ["--out", str(out_pointer)]
        )
        self.assertEqual(build_pointer.returncode, 0, build_pointer.stderr)
        pointer_headings = [
            line
            for line in out_pointer.read_text(encoding="utf-8").splitlines()
            if line.startswith("# ")
        ]
        self.assertEqual(
            pointer_headings,
            [
                "# Identity",
                "# Core Reflexes (WHEN -> DO)",
                "# Hard Prohibitions (NEVER)",
                "# On-Demand Pointers",
            ],
        )

        # Extra H1 heading -> exit 1.
        ws = strict_workspace(self, extra_text="# Extra\n\nExtra body.\n")
        install = run_cli(
            ws.compile_args("install-on-demand") + ["--no-strict-layers"]
        )
        self.assertEqual(install.returncode, 0, install.stderr)
        extra = run_cli(ws.compile_args("validate"))
        self.assertEqual(extra.returncode, 1, extra.stderr)
        self.assertIn("H1 headings", extra.stderr)
        self.assertIn("# Extra", extra.stderr)

        # Missing base heading -> exit 1 (forced strict on legacy headings).
        ws_missing = Workspace(self)
        ws_missing.write_local(
            "missing.md",
            "---\nid: missing-frag\n---\n"
            "# Identity\n\nIdentity body.\n\n"
            "# Core Reflexes (WHEN -> DO)\n\nReflex body.\n",
        )
        ws_missing.manifest = base_manifest(includes=["local:missing.md"])
        ws_missing.setup_files()
        missing_base = run_cli(
            ws_missing.compile_args("validate") + ["--strict-layers"]
        )
        self.assertEqual(missing_base.returncode, 1, missing_base.stderr)
        self.assertIn("H1 headings", missing_base.stderr)
        self.assertIn("# Hard Prohibitions (NEVER)", missing_base.stderr)
        self.assertNotIn("Traceback", missing_base.stderr)

        # Exact headings but one empty body -> exit 1.
        ws = Workspace(self)
        ws.profile = compact_profile()
        ws.write_local(
            "headings.md",
            "---\nid: headings-frag\n---\n"
            "# Identity\n\nIdentity body.\n\n"
            "# Core Reflexes (WHEN -> DO)\n\n"
            "# Hard Prohibitions (NEVER)\n\nHard body.\n\n"
            "# On-Demand Pointers\n\nPointer body.\n",
        )
        ws.manifest = base_manifest(
            role="worker",
            bot_id="worker-one",
            company="acme-corp",
            includes=["local:headings.md"],
            deploy={"target": "worker-one", "via": "updateBot"},
        )
        ws.setup_files()
        empty = run_cli(ws.compile_args("validate") + ["--strict-layers"])
        self.assertEqual(empty.returncode, 1, empty.stderr)
        self.assertIn("empty body", empty.stderr)
        self.assertIn("# Core Reflexes (WHEN -> DO)", empty.stderr)
        self.assertNotIn("Traceback", empty.stderr)

    def test_strict_layers_path_scan_patterns(self):
        positives = [
            ("posix /home/", "Path /home/demo/x.\n", "/home/"),
            ("posix /Users/", "Path /Users/demo/x.\n", "/Users/"),
            ("posix /root/", "Path /root/.ssh/x.\n", "/root/"),
            ("posix /opt/", "Path /opt/app/x.\n", "/opt/"),
            ("posix /srv/", "Path /srv/data/x.\n", "/srv/"),
            ("drive backslash", "Path C:\\secret\\file.\n", "C:\\"),
            ("drive slash", "Path C:/secret/file.\n", "C:/"),
            ("unc backslash", "Path \\\\server\\share\\file.\n", "\\\\server\\share"),
            ("unc slash", "Path //server/share/file.\n", "//server/share"),
            ("tilde slash", "Path ~/secrets.\n", "~/"),
            ("tilde backslash", "Path ~\\secrets.\n", "~\\"),
            ("tilde user", "Path ~alice/secrets.\n", "~alice/"),
        ]
        for label, extra_text, needle in positives:
            with self.subTest(label=label):
                ws = strict_workspace(self, extra_text=extra_text)
                install = run_cli(
                    ws.compile_args("install-on-demand") + ["--no-strict-layers"]
                )
                self.assertEqual(install.returncode, 0, install.stderr)
                proc = run_cli(ws.compile_args("validate"))
                self.assertEqual(proc.returncode, 1, proc.stderr)
                self.assertIn(needle, proc.stderr)
                self.assertNotIn("Traceback", proc.stderr)

        negatives = [
            ("http url", "See http://example.com/path for docs.\n"),
            ("https url", "See https://example.com/path for docs.\n"),
            ("numeric tilde", "Keep ~1000 samples in scope.\n"),
            ("word slash", "Use and/or fallback.\n"),
        ]
        for label, extra_text in negatives:
            with self.subTest(label=label):
                ws = strict_workspace(self, extra_text=extra_text)
                install = run_cli(ws.compile_args("install-on-demand"))
                self.assertEqual(install.returncode, 0, install.stderr)
                proc = run_cli(ws.compile_args("validate"))
                self.assertEqual(proc.returncode, 0, proc.stderr)

    def test_strict_layers_enforced_across_compile_commands(self):
        ws = strict_workspace(self, extra_text="Leak Acme Labs.\n")
        install = run_cli(
            ws.compile_args("install-on-demand") + ["--no-strict-layers"]
        )
        self.assertEqual(install.returncode, 0, install.stderr)
        out = ws.root / "strict-out.md"
        against = ws.root / "against.md"
        against.write_text("old\n", encoding="utf-8")
        commands = [
            ws.compile_args("validate") + ["--strict-layers"],
            ws.compile_args("build")
            + ["--strict-layers", "--out", str(out)],
            ws.compile_args("install-on-demand") + ["--strict-layers"],
            ws.compile_args("diff")
            + ["--strict-layers", "--against", str(against)],
            ws.compile_args("check-live") + ["--strict-layers"],
            ws.compile_args("apply") + ["--strict-layers"],
        ]
        for args in commands:
            with self.subTest(command=args[0]):
                proc = run_cli(args)
                self.assertEqual(proc.returncode, 1, proc.stderr)
                self.assertIn("Acme Labs", proc.stderr)
                self.assertNotIn("Traceback", proc.stderr)
        self.assertFalse(out.exists())


if __name__ == "__main__":
    unittest.main()
