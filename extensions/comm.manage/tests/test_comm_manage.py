#!/usr/bin/env python3
"""Focused offline tests for extensions/comm.manage/comm_manage.py (stdlib only)."""

from __future__ import annotations

import hashlib
import importlib.util
import io
import json
import os
import shlex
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

_SCRIPT = ROOT / "extensions" / "comm.manage" / "comm_manage.py"
_spec = importlib.util.spec_from_file_location("comm_manage_under_test", _SCRIPT)
comm_manage = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(comm_manage)

TARGETS = {
    "boss": "00000000-0000-4000-8000-000000000001",
    "shef": "00000000-0000-4000-8000-000000000002",
    "dev1": "00000000-0000-4000-8000-000000000003",
    "dev2": "00000000-0000-4000-8000-000000000004",
    "rev": "00000000-0000-4000-8000-000000000005",
}
GROUP = "group-main"


def make_profile(*, include_lead: bool = True, primary: str = GROUP) -> dict:
    members = {
        "boss": {
            "name": "Boss",
            "title": "Admin",
            "identity_anchor": "You are the admin.",
            "governance_role": "admin",
        },
        "dev1": {
            "name": "Dev One",
            "title": "Engineer",
            "identity_anchor": "You are dev1.",
            "governance_role": "member",
            "capabilities": ["worker:code"],
        },
        "dev2": {
            "name": "Dev Two",
            "title": "Engineer",
            "identity_anchor": "You are dev2.",
            "governance_role": "member",
            "capabilities": ["worker:code"],
        },
        "rev": {
            "name": "Reviewer",
            "title": "Reviewer",
            "identity_anchor": "You are rev.",
            "governance_role": "member",
            "capabilities": ["lens:verdict_only"],
        },
    }
    if include_lead:
        members["shef"] = {
            "name": "Chief",
            "title": "Lead",
            "identity_anchor": "You are the lead.",
            "governance_role": "lead",
        }
    return {
        "schema": "bpc.manage/v1",
        "company": {"id": "org-one", "name": "Org One"},
        "members": members,
        "blackboard": {
            "primary_group": primary,
            "quiet_when_human_away": True,
            "terminal_brief_max_chars": 80,
            "lenses": {
                "quality": {
                    "bot": "rev",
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


class CommTestBase(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(prefix="comm-test-")
        self.addCleanup(self.tmp.cleanup)
        self.base = Path(self.tmp.name)
        self.home = self.base / "codync"
        self.home.mkdir()
        self.profile = self.home / "diy" / "team_profile.json"
        self.profile.parent.mkdir(parents=True)
        self.manifests = self.profile.parent / "manifests"
        self.manifests.mkdir()
        self._write_profile(make_profile())
        self._write_manifests(set(TARGETS))
        for target in TARGETS.values():
            (self.home / "bots" / target / "workspace").mkdir(parents=True)
        self._state_counter = 0

    def _write_profile(self, profile: dict) -> None:
        self.profile.write_text(
            json.dumps(profile, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )

    def _write_manifests(self, keys: set[str]) -> None:
        for key in keys:
            payload = {
                "schema": "bpc.manage/v1",
                "id": key,
                "deploy": {"target": TARGETS[key], "via": "updateBot"},
            }
            (self.manifests / f"{key}.json").write_text(
                json.dumps(payload, indent=2) + "\n", encoding="utf-8"
            )

    def _set_single_admin(self) -> None:
        self._write_profile(make_profile(include_lead=False))
        shef_manifest = self.manifests / "shef.json"
        if shef_manifest.exists():
            shef_manifest.unlink()

    def new_state_dir(self) -> Path:
        self._state_counter += 1
        return self.base / f"state-{self._state_counter}"

    def write_host_db(
        self,
        *,
        archives: list[dict] | tuple = (),
        parked: list[dict] | tuple = (),
        bots: list[dict] | tuple = (),
        tables: tuple[str, ...] = ("thread_archive", "parked_threads", "bots"),
    ) -> Path:
        db_path = self.home / "codync.db"
        if db_path.exists():
            db_path.unlink()
        connection = sqlite3.connect(str(db_path))
        try:
            if "thread_archive" in tables:
                connection.execute(
                    "create table thread_archive "
                    "(task text, thread text, bot text, data text)"
                )
                for row in archives:
                    data = row.get("data")
                    if isinstance(data, (dict, list)):
                        data = json.dumps(data)
                    connection.execute(
                        "insert into thread_archive (task, thread, bot, data) "
                        "values (?, ?, ?, ?)",
                        (row.get("task"), row.get("thread"), row.get("bot"), data),
                    )
            if "parked_threads" in tables:
                connection.execute(
                    "create table parked_threads (id text, bot text, config text)"
                )
                for row in parked:
                    config = row.get("config")
                    if isinstance(config, (dict, list)):
                        config = json.dumps(config)
                    connection.execute(
                        "insert into parked_threads (id, bot, config) "
                        "values (?, ?, ?)",
                        (row.get("id"), row.get("bot"), config),
                    )
            if "bots" in tables:
                connection.execute(
                    "create table bots "
                    "(id text primary key, deleted integer default 0, config text)"
                )
                for row in bots:
                    config = row.get("config")
                    if isinstance(config, (dict, list)):
                        config = json.dumps(config)
                    connection.execute(
                        "insert into bots (id, deleted, config) values (?, ?, ?)",
                        (row.get("id"), row.get("deleted", 0), config),
                    )
            connection.commit()
        finally:
            connection.close()
        return db_path

    def send_payload(self, text: str, to=None) -> dict:
        if to is None:
            to = f"bot:{TARGETS['shef']}"
        return {
            "hook_event_name": "PreToolUse",
            "tool_name": "mcp__chat__send_message",
            "tool_input": {"to": to, "text": text},
        }

    def add_task_payload(
        self, title: str = "Task T1", brief: str = "goal: do work /work/wt", folder=None
    ) -> dict:
        tool_input = {"title": title, "brief": brief}
        if folder is not None:
            tool_input["folder"] = folder
        return {
            "hook_event_name": "PreToolUse",
            "tool_name": "mcp__chat__add_task",
            "tool_input": tool_input,
        }

    def run_hook(
        self,
        payload: dict | str,
        *,
        bot: str | None = "dev1",
        state_dir: Path | None = None,
        extra: dict | None = None,
    ) -> tuple[int, str, str]:
        if state_dir is None:
            state_dir = self.new_state_dir()
        args = SimpleNamespace(
            comm_command="hook",
            hook_action="run",
            bot=bot,
            event="PreToolUse",
            state_dir=str(state_dir),
            profile=str(self.profile),
            manifests_dir=str(self.manifests),
            codync_home=str(self.home),
            cooldown_seconds=5.0,
            dedupe_window_seconds=120.0,
            rate_window_seconds=60.0,
            max_calls_per_window=12,
        )
        if extra:
            for key, value in extra.items():
                setattr(args, key, value)
        raw = payload if isinstance(payload, str) else json.dumps(payload)
        out = io.StringIO()
        err = io.StringIO()
        with mock.patch.object(sys, "stdin", io.StringIO(raw)):
            with redirect_stdout(out), redirect_stderr(err):
                rc = comm_manage.dispatch(args)
        return rc, out.getvalue(), err.getvalue()

    def run_comm(self, **kwargs) -> tuple[int, str, str]:
        args = SimpleNamespace(comm_command="hook", **kwargs)
        out = io.StringIO()
        err = io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            rc = comm_manage.dispatch(args)
        return rc, out.getvalue(), err.getvalue()


class LengthGateTests(CommTestBase):
    def test_length_gate_boundaries(self) -> None:
        rc, out, err = self.run_hook(self.send_payload("hello"))
        self.assertEqual(rc, 0, err)
        self.assertEqual(out, "")
        self.assertEqual(err, "")

        rc, _out, err = self.run_hook(self.send_payload("a" * 500))
        self.assertEqual(rc, 0, err)

        rc, _out, err = self.run_hook(self.send_payload("a" * 501))
        self.assertEqual(rc, 2)
        self.assertIn("byte_limit", err)
        self.assertIn("500", err)

        rc, _out, err = self.run_hook(self.send_payload("\U0001f600" * 400))
        self.assertEqual(rc, 0, err)

        rc, _out, err = self.run_hook(self.send_payload("\U0001f600" * 401))
        self.assertEqual(rc, 2)
        self.assertIn("byte_limit", err)
        self.assertIn("1604", err)

        rc, _out, err = self.run_hook(self.send_payload("a" * 600))
        self.assertEqual(rc, 2)
        self.assertIn("byte_limit", err)

    def test_length_gate_allows_verified_file_fallback(self) -> None:
        payload_file = self.base / "long-payload.txt"
        payload_file.write_text("full long payload\n", encoding="utf-8")
        digest = hashlib.sha256(payload_file.read_bytes()).hexdigest()
        fallback = (
            f"{comm_manage.FALLBACK_MARKER} summary: full payload saved to "
            f"{payload_file} sha256 {digest}"
        )
        rc, _out, err = self.run_hook(self.send_payload("x" * 700))
        self.assertEqual(rc, 2)
        rc, _out, err = self.run_hook(self.send_payload(fallback))
        self.assertEqual(rc, 0, err)

    def test_length_gate_rejects_unverified_fallback(self) -> None:
        payload_file = self.base / "long-payload.txt"
        payload_file.write_text("full long payload\n", encoding="utf-8")
        digest = hashlib.sha256(payload_file.read_bytes()).hexdigest()
        wrong_digest = "0" * 64
        missing_file = self.base / "missing.txt"
        marker = comm_manage.FALLBACK_MARKER

        cases = [
            (
                f"{marker} summary of payload {payload_file} sha256 {wrong_digest}",
                "sha256",
            ),
            (
                f"{marker} summary of payload {missing_file} sha256 {digest}",
                "not a regular file",
            ),
            (
                f"{marker} summary of payload {self.home} sha256 {digest}",
                "not a regular file",
            ),
            (
                f"{marker} summary without hash {payload_file} " + "y" * 700,
                "500 chars",
            ),
            (
                f"{marker} {payload_file} {digest}",
                "non-empty summary",
            ),
            (
                f"{marker} summary of payload {payload_file}",
                "64-hex sha256",
            ),
            (
                f"{marker} " + "s" * 401 + " /no-such-file " + digest,
                "at most 400 chars",
            ),
        ]
        for text, needle in cases:
            rc, _out, err = self.run_hook(self.send_payload(text))
            self.assertEqual(rc, 2, text[:80])
            self.assertIn("byte_limit", err)
            self.assertIn(needle, err)

        no_marker_long = f"summary of payload {payload_file} sha256 {digest} " + "z" * 500
        rc, _out, err = self.run_hook(self.send_payload(no_marker_long))
        self.assertEqual(rc, 2)
        self.assertIn("byte_limit", err)
        self.assertIn("[file-fallback]", err)


class RoutingIsolationTests(CommTestBase):
    def test_role_routing_mbe_with_lead(self) -> None:
        rc, _out, err = self.run_hook(self.send_payload("hello lead"))
        self.assertEqual(rc, 0, err)

        rc, _out, err = self.run_hook(
            self.send_payload("routine request", to=f"bot:{TARGETS['boss']}")
        )
        self.assertEqual(rc, 2)
        self.assertIn("role_routing", err)
        self.assertIn("lead 'shef'", err)

        rc, _out, err = self.run_hook(
            self.send_payload(
                "ESCALATE: cross-group conflict needs admin",
                to=f"bot:{TARGETS['boss']}",
            )
        )
        self.assertEqual(rc, 0, err)

        rc, _out, err = self.run_hook(
            self.send_payload(
                "BLOCKED_FOR_HUMAN: needs admin decision",
                to=f"bot:{TARGETS['boss']}",
            )
        )
        self.assertEqual(rc, 0, err)

        rc, _out, err = self.run_hook(
            self.send_payload("lead routine admin ping", to=f"bot:{TARGETS['boss']}"),
            bot="shef",
        )
        self.assertEqual(rc, 2)
        self.assertIn("role_routing", err)

        rc, _out, err = self.run_hook(
            self.send_payload("admin to self", to=f"bot:{TARGETS['boss']}"), bot="boss"
        )
        self.assertEqual(rc, 2)
        self.assertIn("self_target", err)

        rc, _out, err = self.run_hook(
            self.send_payload("admin to dev", to=f"bot:{TARGETS['dev1']}"), bot="boss"
        )
        self.assertEqual(rc, 0, err)

        rc, _out, err = self.run_hook(
            self.send_payload("peer ask", to=f"bot:{TARGETS['dev2']}"), bot="dev1"
        )
        self.assertEqual(rc, 0, err)

    def test_role_routing_single_admin_allows_admin_target(self) -> None:
        self._set_single_admin()
        rc, _out, err = self.run_hook(
            self.send_payload("ask admin directly", to=f"bot:{TARGETS['boss']}")
        )
        self.assertEqual(rc, 0, err)

    def test_cross_group_and_target_isolation(self) -> None:
        rc, _out, err = self.run_hook(
            self.send_payload("group post", to=f"group:{GROUP}")
        )
        self.assertEqual(rc, 0, err)

        rc, _out, err = self.run_hook(
            self.send_payload("foreign group post", to="group:group-other")
        )
        self.assertEqual(rc, 2)
        self.assertIn("cross_group", err)

        rc, _out, err = self.run_hook(
            self.send_payload(
                "mixed targets", to=[f"group:{GROUP}", "group:group-other"]
            )
        )
        self.assertEqual(rc, 2)
        self.assertIn("cross_group", err)

        rc, _out, err = self.run_hook(
            self.send_payload(
                "external target", to="bot:99999999-9999-4999-8999-999999999999"
            )
        )
        self.assertEqual(rc, 2)
        self.assertIn("unknown_target", err)

        rc, _out, err = self.run_hook(
            self.send_payload("self target", to=f"bot:{TARGETS['dev1']}")
        )
        self.assertEqual(rc, 2)
        self.assertIn("self_target", err)

        rc, _out, err = self.run_hook(self.send_payload("ok target", to="user"))
        self.assertEqual(rc, 0, err)

        rc, _out, err = self.run_hook(
            self.send_payload("unresolved thread", to="thread:task-123")
        )
        self.assertEqual(rc, 2)
        self.assertIn("thread_ownership", err)
        self.assertIn("fail closed", err)

        for bad_target in ("channel:x", "", []):
            rc, _out, err = self.run_hook(
                self.send_payload("bad target", to=bad_target)
            )
            self.assertEqual(rc, 2)
            self.assertIn("invalid_target", err)


class ThreadOwnershipTests(CommTestBase):
    def test_thread_group_ownership_and_cross_group(self) -> None:
        foreign = "group-other"
        self.write_host_db(
            archives=[
                {
                    "task": "task-g",
                    "thread": "thread-1111",
                    "bot": TARGETS["dev1"],
                    "data": {"chat": {"group": {"id": GROUP}}},
                },
                {
                    "task": "task-mix",
                    "thread": "thread-2222",
                    "bot": TARGETS["dev2"],
                    "data": {"chat": {"group": {"id": GROUP}}},
                },
                {
                    "task": "task-foreign",
                    "thread": "thread-3333",
                    "bot": TARGETS["dev1"],
                    "data": {"chat": {"group": {"id": foreign}}},
                },
            ],
            parked=[
                {
                    "id": "task-park-group",
                    "config": {"chat": {"group": {"id": GROUP}}},
                }
            ],
        )
        for target in (
            "thread:task-g",
            "thread:thread-1111",
            "thread:task-mix",
            "thread:task-park-group",
        ):
            rc, _out, err = self.run_hook(
                self.send_payload("group thread post", to=target)
            )
            self.assertEqual(rc, 0, f"{target}: {err}")

        rc, _out, err = self.run_hook(
            self.send_payload("foreign group thread", to="thread:task-foreign")
        )
        self.assertEqual(rc, 2)
        self.assertIn("cross_group", err)

        rc, _out, err = self.run_hook(
            self.send_payload(
                "ESCALATE foreign group thread", to="thread:task-foreign"
            )
        )
        self.assertEqual(rc, 2)
        self.assertIn("cross_group", err)

    def test_thread_bot_ownership_and_role_routing(self) -> None:
        self.write_host_db(
            bots=[
                {
                    "id": "thread-lead",
                    "config": {"threadOf": TARGETS["shef"]},
                },
                {
                    "id": "thread-admin",
                    "config": {"threadOf": TARGETS["boss"]},
                },
                {
                    "id": "thread-own",
                    "config": {"threadOf": TARGETS["dev1"]},
                },
                {
                    "id": "thread-ext",
                    "config": {"threadOf": "99999999-9999-4999-8999-999999999999"},
                },
                {
                    "id": GROUP,
                    "config": {"kind": "group"},
                },
                {
                    "id": "thread-primary-group",
                    "config": {"threadOf": GROUP},
                },
                {
                    "id": "group-other",
                    "config": {"kind": "group"},
                },
                {
                    "id": "thread-foreign-group",
                    "config": {"threadOf": "group-other"},
                },
            ],
            archives=[
                {
                    "task": "task-archive-bot",
                    "bot": TARGETS["dev2"],
                    "data": "{}",
                },
                {
                    "task": "task-archive-admin",
                    "bot": TARGETS["boss"],
                    "data": "{}",
                },
            ],
            parked=[
                {
                    "id": "task-park-lead",
                    "config": {"threadOf": TARGETS["shef"]},
                },
                {
                    "id": "task-park-bot",
                    "bot": TARGETS["dev2"],
                    "config": "{}",
                },
                {
                    "id": "task-park-admin",
                    "config": {"threadOf": TARGETS["boss"]},
                },
                {
                    "id": "task-park-primary-group",
                    "config": {"threadOf": GROUP},
                },
                {
                    "id": "task-park-foreign-group",
                    "config": {"threadOf": "group-other"},
                },
            ],
        )
        for target in (
            "thread:lead",
            "thread:thread-lead",
            "thread:own",
            "thread:task-archive-bot",
            "thread:task-park-lead",
            "thread:task-park-bot",
            "thread:primary-group",
            "thread:task-park-primary-group",
        ):
            rc, _out, err = self.run_hook(
                self.send_payload("thread ok", to=target)
            )
            self.assertEqual(rc, 0, f"{target}: {err}")

        for target in (
            "thread:admin",
            "thread:task-archive-admin",
            "thread:task-park-admin",
        ):
            rc, _out, err = self.run_hook(
                self.send_payload("routine admin thread", to=target)
            )
            self.assertEqual(rc, 2, target)
            self.assertIn("role_routing", err)
            self.assertIn("lead 'shef'", err)

            rc, _out, err = self.run_hook(
                self.send_payload(
                    "ESCALATE: cross-group conflict needs admin", to=target
                )
            )
            self.assertEqual(rc, 0, f"{target}: {err}")

        rc, _out, err = self.run_hook(
            self.send_payload("undeclared owner", to="thread:ext")
        )
        self.assertEqual(rc, 2)
        self.assertIn("unknown_target", err)

        for target in ("thread:foreign-group", "thread:task-park-foreign-group"):
            rc, _out, err = self.run_hook(
                self.send_payload("foreign group owner", to=target)
            )
            self.assertEqual(rc, 2, target)
            self.assertIn("cross_group", err)

    def test_thread_ownership_fail_closed_cases(self) -> None:
        # No database file at all.
        rc, _out, err = self.run_hook(
            self.send_payload("no db thread", to="thread:task-123")
        )
        self.assertEqual(rc, 2)
        self.assertIn("thread_ownership", err)
        rc, _out, err = self.run_hook(
            self.send_payload("ESCALATE no db thread", to="thread:task-123")
        )
        self.assertEqual(rc, 0, err)

        # Empty database file (missing tables) fails closed.
        sqlite3.connect(str(self.home / "codync.db")).close()
        rc, _out, err = self.run_hook(
            self.send_payload("empty db thread", to="thread:task-123")
        )
        self.assertEqual(rc, 2)
        self.assertIn("thread_ownership", err)

        # Partial tables: missing archive/parked tables are skipped gracefully.
        self.write_host_db(
            tables=("bots",),
            bots=[{"id": "thread-partial", "config": {"threadOf": TARGETS["dev2"]}}],
        )
        rc, _out, err = self.run_hook(
            self.send_payload("partial tables", to="thread:partial")
        )
        self.assertEqual(rc, 0, err)

        # Malformed matching archive row fails closed.
        self.write_host_db(
            archives=[
                {"task": "task-bad", "bot": TARGETS["dev2"], "data": "{not json"}
            ]
        )
        rc, _out, err = self.run_hook(
            self.send_payload("malformed archive", to="thread:task-bad")
        )
        self.assertEqual(rc, 2)
        self.assertIn("thread_ownership", err)
        rc, _out, err = self.run_hook(
            self.send_payload("ESCALATE malformed archive", to="thread:task-bad")
        )
        self.assertEqual(rc, 0, err)

        # Malformed parked config fails closed.
        self.write_host_db(
            parked=[{"id": "task-park-bad", "config": "{bad"}]
        )
        rc, _out, err = self.run_hook(
            self.send_payload("malformed parked", to="thread:task-park-bad")
        )
        self.assertEqual(rc, 2)
        self.assertIn("thread_ownership", err)

        # Malformed matching bots thread row fails closed.
        self.write_host_db(
            bots=[{"id": "thread-bad", "config": "{bad"}]
        )
        rc, _out, err = self.run_hook(
            self.send_payload("malformed bots", to="thread:bad")
        )
        self.assertEqual(rc, 2)
        self.assertIn("thread_ownership", err)

        # Ambiguous bot owners fail closed.
        self.write_host_db(
            archives=[
                {"task": "task-amb", "bot": TARGETS["dev1"], "data": "{}"},
                {"task": "task-amb", "bot": TARGETS["dev2"], "data": "{}"},
            ]
        )
        rc, _out, err = self.run_hook(
            self.send_payload("ambiguous owners", to="thread:task-amb")
        )
        self.assertEqual(rc, 2)
        self.assertIn("thread_ownership", err)

        # Ambiguous group ids fail closed.
        self.write_host_db(
            archives=[
                {
                    "task": "task-amb-group",
                    "data": {"chat": {"group": {"id": GROUP}}},
                },
                {
                    "task": "task-amb-group",
                    "data": {"chat": {"group": {"id": "group-other"}}},
                },
            ]
        )
        rc, _out, err = self.run_hook(
            self.send_payload("ambiguous groups", to="thread:task-amb-group")
        )
        self.assertEqual(rc, 2)
        self.assertIn("thread_ownership", err)


class DelegationHandleTests(CommTestBase):
    def test_structured_send_message_delegation(self) -> None:
        rc, _out, err = self.run_hook(self.send_payload("plain short question"))
        self.assertEqual(rc, 0, err)

        good = (
            "task_id: T-101; goal: fix the parser; worktree: /work/wt-101; "
            "sha: " + "a" * 40
        )
        rc, _out, err = self.run_hook(self.send_payload(good))
        self.assertEqual(rc, 0, err)

        missing_goal = "task_id: T-102; worktree: /work/wt-102"
        rc, _out, err = self.run_hook(self.send_payload(missing_goal))
        self.assertEqual(rc, 2)
        self.assertIn("delegation_handle", err)
        self.assertIn("goal", err)

        missing_handle = "task_id: T-103; goal: fix the parser"
        rc, _out, err = self.run_hook(self.send_payload(missing_handle))
        self.assertEqual(rc, 2)
        self.assertIn("delegation_handle", err)
        self.assertIn("handle", err)

        placeholder = "task_id: tbd; goal: fix; /work/wt; " + "b" * 40
        rc, _out, err = self.run_hook(self.send_payload(placeholder))
        self.assertEqual(rc, 2)
        self.assertIn("delegation_handle", err)

    def test_structured_send_json_and_quoted_task_id(self) -> None:
        # Failed-closed Rule 3 is syntactic only: nonexistent paths are valid.
        self.assertFalse(Path("/work/wt").exists())
        allowed = [
            '{"task_id":"T-1","goal":"do work","path":"/work/wt"}',
            '{"task_id":"T-1","goal":"do work","path":"\\u002fwork\\u002fwt"}',
            '{"taskId": "T-3", "goal": "y", "path": "/work/wt"}',
            '{"\\u0074ask_id":"T-9","goal":"escaped key","path":"/work/wt"}',
            '{"task\\u005fid":"T-10","goal":"escaped underscore","path":"/work/wt"}',
            '{"task-id":"T-11","goal":"hyphen key","path":"/work/wt"}',
            r'{"payload":"{\"task_id\":\"T-12\",\"goal\":\"nested json\",\"path\":\"/work/wt\"}"}',
            '{"delegation":{"task_id":"T-8","goal":"do work"},'
            '"handle":"/work/wt"}',
            "'task_id': 'T-2', goal: x, path /work/wt",
            'please do {"task_id":"T-4","goal":"do work","path":"/work/wt"} thanks',
            'task_id="T-5"; goal: ship it; worktree: /no/such/worktree',
        ]
        for text in allowed:
            rc, _out, err = self.run_hook(self.send_payload(text))
            self.assertEqual(rc, 0, f"{text}: {err}")

        blocked = [
            ('{"task_id":"tbd","goal":"do work","path":"/work/wt"}', "task_id"),
            ('{"task_id":"","goal":"do work","path":"/work/wt"}', "task_id"),
            ('{"task_id":"T-5","path":"/work/wt"}', "goal"),
            ('{"task_id":"T-6","goal":"do work"}', "handle"),
            ('{"task_id":"T-7","goal":"n/a","path":"/work/wt"}', "goal"),
            ('{"task_id": "T-7", "goal": "do work", "path": "/work/wt"', "JSON"),
            ('{"task_id": "T-7", "goal":', "JSON"),
            ('note {"task_id": "T-7", broken', "JSON"),
            ('{"\\u0074ask_id": "T-7", "goal":', "JSON"),
            (r'{"payload":"{\"task_id\":\"T\",\"goal\":\"g\""}', "JSON"),
            ("\\u0074ask_id: T-16; goal: escaped no brace", "task_id"),
            ('{"\\u0074ask_id":"T-13","goal":"escaped missing handle"}', "handle"),
            ('{"task-id":"T-14","goal":"hyphen missing handle"}', "handle"),
            (
                r'{"payload":"{\"task_id\":\"T-15\",\"goal\":\"nested missing handle\"}"}',
                "handle",
            ),
            ("'task_id': 'tbd', goal: x, path /work/wt", "task_id"),
            ("task_id: T-9; goal: fix the parser", "handle"),
        ]
        for text, needle in blocked:
            rc, _out, err = self.run_hook(self.send_payload(text))
            self.assertEqual(rc, 2, f"{text}: {err}")
            self.assertIn("delegation_handle", err)
            self.assertIn(needle, err)

    def test_add_task_minimal_handle(self) -> None:
        rc, _out, err = self.run_hook(
            self.add_task_payload(folder=str(self.home))
        )
        self.assertEqual(rc, 0, err)

        rc, _out, err = self.run_hook(
            self.add_task_payload(brief="goal: inspect /work/repo and report")
        )
        self.assertEqual(rc, 0, err)

        rc, _out, err = self.run_hook(
            self.add_task_payload(brief="goal: verify " + "c" * 40)
        )
        self.assertEqual(rc, 0, err)

        file_path = self.base / "a-file"
        file_path.write_text("x", encoding="utf-8")
        # Rule 3 folder handles are lightweight syntactic checks only: no disk
        # existence or directory-type check.
        for folder in (
            str(file_path),
            str(self.base / "missing-dir"),
            "/no/such/absolute/worktree",
        ):
            rc, _out, err = self.run_hook(
                self.add_task_payload(folder=folder)
            )
            self.assertEqual(rc, 0, f"{folder}: {err}")

        cases = [
            (self.add_task_payload(title=""), "title"),
            (self.add_task_payload(brief=""), "brief"),
            (
                self.add_task_payload(brief="goal: inspect without any anchor"),
                "handle",
            ),
            (
                self.add_task_payload(folder="relative/dir"),
                "absolute",
            ),
            (
                self.add_task_payload(folder="/work/../etc"),
                "..",
            ),
            (
                self.add_task_payload(folder="/work/\x00bad"),
                "control",
            ),
            (
                self.add_task_payload(folder="/work/\x01bad"),
                "control",
            ),
        ]
        for payload, needle in cases:
            rc, _out, err = self.run_hook(payload)
            self.assertEqual(rc, 2)
            self.assertIn("delegation_handle", err)
            self.assertIn(needle, err)


class LoopGuardTests(CommTestBase):
    def test_loop_cooldown_and_rate_evaluation(self) -> None:
        config = {
            "cooldown_seconds": 5.0,
            "dedupe_window_seconds": 120.0,
            "rate_window_seconds": 60.0,
            "max_calls_per_window": 2,
        }
        state = {"schema": comm_manage.STATE_SCHEMA, "events": []}
        state = comm_manage._evaluate_guard(
            state,
            "dev1",
            comm_manage.SEND_MESSAGE_TOOL,
            "hash-a",
            ["bot:target-a"],
            1000.0,
            config,
        )
        self.assertEqual(len(state["events"]), 1)

        with self.assertRaises(comm_manage.Blocked) as ctx:
            comm_manage._evaluate_guard(
                state,
                "dev1",
                comm_manage.SEND_MESSAGE_TOOL,
                "hash-a",
                ["bot:target-a"],
                1005.0,
                config,
            )
        self.assertEqual(ctx.exception.rule, "loop_duplicate")

        with self.assertRaises(comm_manage.Blocked) as ctx:
            comm_manage._evaluate_guard(
                state,
                "dev1",
                comm_manage.SEND_MESSAGE_TOOL,
                "hash-b",
                ["bot:target-a"],
                1001.0,
                config,
            )
        self.assertEqual(ctx.exception.rule, "cooldown")

        state = comm_manage._evaluate_guard(
            state,
            "dev1",
            comm_manage.SEND_MESSAGE_TOOL,
            "hash-b",
            ["bot:target-b"],
            1001.0,
            config,
        )
        self.assertEqual(len(state["events"]), 2)

        with self.assertRaises(comm_manage.Blocked) as ctx:
            comm_manage._evaluate_guard(
                state,
                "dev1",
                comm_manage.SEND_MESSAGE_TOOL,
                "hash-c",
                ["bot:target-c"],
                1002.0,
                config,
            )
        self.assertEqual(ctx.exception.rule, "rate_limit")

        state = comm_manage._evaluate_guard(
            state,
            "dev1",
            comm_manage.SEND_MESSAGE_TOOL,
            "hash-d",
            ["bot:target-d"],
            1062.0,
            config,
        )
        self.assertEqual(len(state["events"]), 3)

        state = comm_manage._evaluate_guard(
            state,
            "dev1",
            comm_manage.SEND_MESSAGE_TOOL,
            "hash-a",
            ["bot:target-a"],
            1121.0,
            config,
        )

    def test_hook_loop_state_and_permissions(self) -> None:
        state_dir = self.new_state_dir()
        payload = self.send_payload("same message", to=f"bot:{TARGETS['shef']}")
        rc, _out, err = self.run_hook(payload, state_dir=state_dir)
        self.assertEqual(rc, 0, err)
        state_file = state_dir / "guard-state.json"
        self.assertTrue(state_file.is_file())
        if os.name == "posix":
            self.assertEqual(stat.S_IMODE(state_file.stat().st_mode), 0o600)
            self.assertEqual(stat.S_IMODE(state_dir.stat().st_mode), 0o700)
        stored = json.loads(state_file.read_text(encoding="utf-8"))
        self.assertEqual(stored["schema"], comm_manage.STATE_SCHEMA)
        self.assertEqual(len(stored["events"]), 1)

        rc, _out, err = self.run_hook(payload, state_dir=state_dir)
        self.assertEqual(rc, 2)
        self.assertIn("loop_duplicate", err)

        add_payload = self.add_task_payload(folder=str(self.home))
        rc, _out, err = self.run_hook(add_payload, state_dir=state_dir)
        self.assertEqual(rc, 0, err)
        rc, _out, err = self.run_hook(add_payload, state_dir=state_dir)
        self.assertEqual(rc, 2)
        self.assertIn("loop_duplicate", err)

    def test_blocked_call_does_not_record_state(self) -> None:
        state_dir = self.new_state_dir()
        rc, _out, err = self.run_hook(
            self.send_payload("x" * 700),
            state_dir=state_dir,
            extra={"cooldown_seconds": 0.0, "dedupe_window_seconds": 0.0},
        )
        self.assertEqual(rc, 2)
        self.assertIn("byte_limit", err)
        self.assertFalse((state_dir / "guard-state.json").exists())

    def test_malformed_state_fails_closed(self) -> None:
        state_dir = self.new_state_dir()
        state_dir.mkdir(parents=True)
        state_file = state_dir / "guard-state.json"
        state_file.write_text(
            json.dumps({"schema": "bad", "events": []}), encoding="utf-8"
        )
        rc, _out, err = self.run_hook(self.send_payload("hello"), state_dir=state_dir)
        self.assertEqual(rc, 2)
        self.assertIn("guard state", err)

        state_file.write_text("{not json", encoding="utf-8")
        rc, _out, err = self.run_hook(self.send_payload("hello"), state_dir=state_dir)
        self.assertEqual(rc, 2)
        self.assertIn("guard state", err)


class GuardConfigTests(CommTestBase):
    def _args(self, **overrides):
        values = {
            "cooldown_seconds": None,
            "dedupe_window_seconds": None,
            "rate_window_seconds": None,
            "max_calls_per_window": None,
        }
        values.update(overrides)
        return SimpleNamespace(**values)

    def test_defaults_profile_override_and_cli_precedence(self) -> None:
        ctx = comm_manage._load_context(self.profile, self.manifests)
        self.assertEqual(
            comm_manage._guard_config(self._args(), ctx),
            {
                "cooldown_seconds": 0.0,
                "dedupe_window_seconds": 60.0,
                "rate_window_seconds": 60.0,
                "max_calls_per_window": 12,
            },
        )
        profile = make_profile()
        profile["comm"] = {
            "cooldown_seconds": 30,
            "dedupe_window_seconds": 0,
            "rate_window_seconds": 120,
            "max_calls_per_window": 2,
        }
        self._write_profile(profile)
        ctx = comm_manage._load_context(self.profile, self.manifests)
        self.assertEqual(
            comm_manage._guard_config(self._args(), ctx),
            {
                "cooldown_seconds": 30.0,
                "dedupe_window_seconds": 0.0,
                "rate_window_seconds": 120.0,
                "max_calls_per_window": 2,
            },
        )
        self.assertEqual(
            comm_manage._guard_config(
                self._args(cooldown_seconds=0.0, max_calls_per_window=12), ctx
            ),
            {
                "cooldown_seconds": 0.0,
                "dedupe_window_seconds": 0.0,
                "rate_window_seconds": 120.0,
                "max_calls_per_window": 12,
            },
        )

    def test_defaults_and_profile_override_runtime_behavior(self) -> None:
        defaults = {
            "cooldown_seconds": None,
            "dedupe_window_seconds": None,
            "rate_window_seconds": None,
            "max_calls_per_window": None,
        }
        state_dir = self.new_state_dir()
        rc, _out, err = self.run_hook(
            self.send_payload("default one"), state_dir=state_dir, extra=defaults
        )
        self.assertEqual(rc, 0, err)
        rc, _out, err = self.run_hook(
            self.send_payload("default two"), state_dir=state_dir, extra=defaults
        )
        self.assertEqual(rc, 0, err)
        rc, _out, err = self.run_hook(
            self.send_payload("default one"), state_dir=state_dir, extra=defaults
        )
        self.assertEqual(rc, 2)
        self.assertIn("loop_duplicate", err)

        profile = make_profile()
        profile["comm"] = {
            "cooldown_seconds": 30,
            "dedupe_window_seconds": 0,
            "rate_window_seconds": 60,
            "max_calls_per_window": 12,
        }
        self._write_profile(profile)
        state_dir = self.new_state_dir()
        rc, _out, err = self.run_hook(
            self.send_payload("profile one"), state_dir=state_dir, extra=defaults
        )
        self.assertEqual(rc, 0, err)
        rc, _out, err = self.run_hook(
            self.send_payload("profile two"), state_dir=state_dir, extra=defaults
        )
        self.assertEqual(rc, 2)
        self.assertIn("cooldown", err)
        self.assertIn("30.0s", err)

        state_dir = self.new_state_dir()
        cli_override = dict(defaults)
        cli_override["cooldown_seconds"] = 0.0
        rc, _out, err = self.run_hook(
            self.send_payload("cli one"), state_dir=state_dir, extra=cli_override
        )
        self.assertEqual(rc, 0, err)
        rc, _out, err = self.run_hook(
            self.send_payload("cli two"), state_dir=state_dir, extra=cli_override
        )
        self.assertEqual(rc, 0, err)

    def test_invalid_guard_configuration_fails_closed(self) -> None:
        ctx = comm_manage._load_context(self.profile, self.manifests)
        bad_values = [
            {"cooldown_seconds": -1},
            {"cooldown_seconds": float("nan")},
            {"cooldown_seconds": float("inf")},
            {"cooldown_seconds": True},
            {"cooldown_seconds": "5"},
            {"dedupe_window_seconds": 86401},
            {"rate_window_seconds": -0.1},
            {"max_calls_per_window": 0},
            {"max_calls_per_window": 10001},
            {"max_calls_per_window": True},
            {"max_calls_per_window": 1.5},
        ]
        for bad in bad_values:
            with self.assertRaises(comm_manage.CommError) as cm:
                comm_manage._guard_config(self._args(**bad), ctx)
            self.assertEqual(cm.exception.code, 2)

        rc, _out, err = self.run_hook(
            self.send_payload("bad guard"),
            extra={"cooldown_seconds": -1.0},
        )
        self.assertEqual(rc, 2)
        self.assertIn("invalid guard configuration", err)

        profile = make_profile()
        profile["comm"] = {"cooldown_seconds": -5}
        self._write_profile(profile)
        rc, _out, err = self.run_hook(self.send_payload("bad profile guard"))
        self.assertEqual(rc, 2)
        self.assertIn("comm", err)


class HookInstallTests(CommTestBase):
    def _settings_path(self, key: str) -> Path:
        return self.home / "bots" / TARGETS[key] / "workspace" / ".claude" / "settings.local.json"

    def _seed_am_settings(self, key: str) -> dict:
        path = self._settings_path(key)
        path.parent.mkdir(parents=True, exist_ok=True)
        existing = {
            "env": {"PATH": "/opt/am/bin:/usr/bin"},
            "hooks": {
                "PreToolUse": [
                    {
                        "matcher": "Bash|Write|Edit|MultiEdit|NotebookEdit",
                        "hooks": [
                            {
                                "type": "command",
                                "command": "am hook-dispatch --host claude --event PreToolUse --auto-resolve-repo",
                            }
                        ],
                    }
                ],
                "PostToolUse": [
                    {
                        "matcher": "Write|Edit|MultiEdit|NotebookEdit",
                        "hooks": [
                            {
                                "type": "command",
                                "command": "am hook-dispatch --host claude --event PostToolUse --auto-resolve-repo",
                            }
                        ],
                    }
                ],
                "Stop": [
                    {
                        "hooks": [
                            {
                                "type": "command",
                                "command": "am hook-dispatch --host claude --event Stop --auto-resolve-repo",
                            }
                        ]
                    }
                ],
            },
            "custom": {"keep": True},
        }
        path.write_text(json.dumps(existing, indent=2) + "\n", encoding="utf-8")
        return existing

    def test_hook_install_status_preserves_settings_and_is_idempotent(self) -> None:
        seeded = self._seed_am_settings("dev1")
        path = self._settings_path("dev1")
        seeded_bytes = path.read_bytes()
        rc, out, err = self.run_comm(
            hook_action="install",
            bot=["dev1"],
            all=False,
            json=True,
            profile=str(self.profile),
            manifests_dir=str(self.manifests),
            codync_home=str(self.home),
        )
        self.assertEqual(rc, 0, err)
        payload = json.loads(out)
        item = payload["bots"][0]
        self.assertEqual(item["status"], "updated")
        self.assertEqual(item["bot"], "dev1")
        self.assertEqual(item["bot_id"], TARGETS["dev1"])
        self.assertIn("comm_manage.py", item["command"])
        self.assertIn(" hook run ", item["command"])
        self.assertIn("--bot dev1", item["command"])
        tokens = shlex.split(item["command"])
        self.assertIn("--codync-home", tokens)
        self.assertEqual(
            tokens[tokens.index("--codync-home") + 1], str(self.home.resolve())
        )
        self.assertTrue(item["valid"])
        self.assertEqual(item["problems"], [])

        backups = sorted(path.parent.glob("settings.local.json.bak.*"))
        self.assertEqual(len(backups), 1)
        self.assertEqual(backups[0].read_bytes(), seeded_bytes)
        if os.name == "posix":
            self.assertEqual(stat.S_IMODE(backups[0].stat().st_mode), 0o600)

        data = json.loads(path.read_text(encoding="utf-8"))
        self.assertEqual(data["env"], seeded["env"])
        self.assertEqual(data["custom"], seeded["custom"])
        self.assertEqual(data["hooks"]["PostToolUse"], seeded["hooks"]["PostToolUse"])
        self.assertEqual(data["hooks"]["Stop"], seeded["hooks"]["Stop"])
        pre = data["hooks"]["PreToolUse"]
        self.assertEqual(len(pre), 2)
        self.assertEqual(pre[0], seeded["hooks"]["PreToolUse"][0])
        self.assertEqual(pre[1]["matcher"], comm_manage.HOOK_MATCHER)
        handler = pre[1]["hooks"][0]
        self.assertEqual(handler["type"], "command")
        self.assertTrue(comm_manage._is_comm_handler(handler))
        if os.name == "posix":
            self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)

        first_bytes = path.read_bytes()
        rc, out, err = self.run_comm(
            hook_action="install",
            bot=["dev1"],
            all=False,
            json=True,
            profile=str(self.profile),
            manifests_dir=str(self.manifests),
            codync_home=str(self.home),
        )
        self.assertEqual(rc, 0, err)
        self.assertEqual(json.loads(out)["bots"][0]["status"], "unchanged")
        self.assertEqual(path.read_bytes(), first_bytes)
        self.assertEqual(
            len(list(path.parent.glob("settings.local.json.bak.*"))), 1
        )

        installed_command = json.loads(out)["bots"][0]["command"]
        proc = subprocess.run(
            shlex.split(installed_command),
            input=json.dumps(self.send_payload("hello from installed hook")),
            capture_output=True,
            text=True,
            timeout=60,
            env={**os.environ, "CODYNC_HOME": str(self.home)},
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(proc.stdout, "")

        rc, out, err = self.run_comm(
            hook_action="install",
            all=True,
            json=True,
            profile=str(self.profile),
            manifests_dir=str(self.manifests),
            codync_home=str(self.home),
        )
        self.assertEqual(rc, 0, err)
        statuses = {item["bot"]: item["status"] for item in json.loads(out)["bots"]}
        self.assertEqual(statuses["dev1"], "unchanged")
        self.assertEqual(statuses["dev2"], "created")
        self.assertEqual(len(statuses), 5)
        self.assertEqual(
            list(self._settings_path("dev2").parent.glob("*.bak.*")), []
        )

        rc, out, err = self.run_comm(
            hook_action="status",
            all=True,
            json=True,
            profile=str(self.profile),
            manifests_dir=str(self.manifests),
            codync_home=str(self.home),
        )
        self.assertEqual(rc, 0, err)
        status_payload = json.loads(out)["bots"]
        self.assertTrue(all(item["installed"] for item in status_payload))
        self.assertTrue(all(item["valid"] for item in status_payload))
        self.assertTrue(all(item["problems"] == [] for item in status_payload))

        # Remove the comm entry from dev2 and verify status reports missing.
        dev2_path = self._settings_path("dev2")
        data = json.loads(dev2_path.read_text(encoding="utf-8"))
        data["hooks"]["PreToolUse"] = [
            entry for entry in data["hooks"]["PreToolUse"] if not comm_manage._is_comm_handler(entry["hooks"][0])
        ]
        dev2_path.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
        rc, out, err = self.run_comm(
            hook_action="status",
            bot=["dev2"],
            all=False,
            json=True,
            profile=str(self.profile),
            manifests_dir=str(self.manifests),
            codync_home=str(self.home),
        )
        self.assertEqual(rc, 1)
        item = json.loads(out)["bots"][0]
        self.assertFalse(item["installed"])
        self.assertEqual(item["missing_events"], ["PreToolUse"])

    def _install_dev1(self) -> tuple[Path, str]:
        rc, out, err = self.run_comm(
            hook_action="install",
            bot=["dev1"],
            all=False,
            json=True,
            profile=str(self.profile),
            manifests_dir=str(self.manifests),
            codync_home=str(self.home),
        )
        self.assertEqual(rc, 0, err)
        item = json.loads(out)["bots"][0]
        return self._settings_path("dev1"), item["command"]

    def _set_installed_command(self, path: Path, command: str) -> None:
        data = json.loads(path.read_text(encoding="utf-8"))
        handler = comm_manage._comm_handlers_in(data)[0]
        handler["command"] = command
        path.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")

    def test_hook_uninstall_preserves_other_hooks_and_backs_up(self) -> None:
        seeded = self._seed_am_settings("dev1")
        path = self._settings_path("dev1")
        rc, out, err = self.run_comm(
            hook_action="install",
            bot=["dev1"],
            all=False,
            json=True,
            profile=str(self.profile),
            manifests_dir=str(self.manifests),
            codync_home=str(self.home),
        )
        self.assertEqual(rc, 0, err)
        before_uninstall = path.read_bytes()
        backups_before = sorted(path.parent.glob("settings.local.json.bak.*"))
        self.assertEqual(len(backups_before), 1)

        rc, out, err = self.run_comm(
            hook_action="uninstall",
            bot=["dev1"],
            all=False,
            json=True,
            profile=str(self.profile),
            manifests_dir=str(self.manifests),
            codync_home=str(self.home),
        )
        self.assertEqual(rc, 0, err)
        item = json.loads(out)["bots"][0]
        self.assertEqual(item["status"], "removed")
        backup = Path(item["backup"])
        self.assertTrue(backup.is_file())
        self.assertEqual(backup.read_bytes(), before_uninstall)
        if os.name == "posix":
            self.assertEqual(stat.S_IMODE(backup.stat().st_mode), 0o600)
        self.assertEqual(
            len(list(path.parent.glob("settings.local.json.bak.*"))), 2
        )

        data = json.loads(path.read_text(encoding="utf-8"))
        self.assertEqual(data["env"], seeded["env"])
        self.assertEqual(data["custom"], seeded["custom"])
        self.assertEqual(data["hooks"]["PostToolUse"], seeded["hooks"]["PostToolUse"])
        self.assertEqual(data["hooks"]["Stop"], seeded["hooks"]["Stop"])
        self.assertEqual(data["hooks"]["PreToolUse"], seeded["hooks"]["PreToolUse"])
        self.assertEqual(comm_manage._comm_handlers_in(data), [])
        if os.name == "posix":
            self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)

        after_bytes = path.read_bytes()
        rc, out, err = self.run_comm(
            hook_action="uninstall",
            bot=["dev1"],
            all=False,
            json=True,
            profile=str(self.profile),
            manifests_dir=str(self.manifests),
            codync_home=str(self.home),
        )
        self.assertEqual(rc, 0, err)
        self.assertEqual(json.loads(out)["bots"][0]["status"], "unchanged")
        self.assertEqual(path.read_bytes(), after_bytes)
        self.assertEqual(
            len(list(path.parent.glob("settings.local.json.bak.*"))), 2
        )

        rc, out, err = self.run_comm(
            hook_action="uninstall",
            bot=["dev1"],
            all=False,
            json=False,
            profile=str(self.profile),
            manifests_dir=str(self.manifests),
            codync_home=str(self.home),
        )
        self.assertEqual(rc, 0, err)
        self.assertIn("comm hook uninstall:", out)
        self.assertIn("target=dev1", out)
        self.assertIn("status=unchanged", out)
        self.assertIn(f"path={path}", out)

        # Missing settings file: no write, no backup, idempotent success.
        dev2_path = self._settings_path("dev2")
        rc, out, err = self.run_comm(
            hook_action="uninstall",
            bot=["dev2"],
            all=False,
            json=True,
            profile=str(self.profile),
            manifests_dir=str(self.manifests),
            codync_home=str(self.home),
        )
        self.assertEqual(rc, 0, err)
        self.assertEqual(json.loads(out)["bots"][0]["status"], "missing")
        self.assertFalse(dev2_path.exists())
        self.assertEqual(
            list(dev2_path.parent.glob("*.bak.*")) if dev2_path.parent.exists() else [],
            [],
        )

        # Settings without a comm handler: unchanged, no write, no backup.
        seeded_dev2 = self._seed_am_settings("dev2")
        dev2_bytes = dev2_path.read_bytes()
        rc, out, err = self.run_comm(
            hook_action="uninstall",
            bot=["dev2"],
            all=False,
            json=True,
            profile=str(self.profile),
            manifests_dir=str(self.manifests),
            codync_home=str(self.home),
        )
        self.assertEqual(rc, 0, err)
        self.assertEqual(json.loads(out)["bots"][0]["status"], "unchanged")
        self.assertEqual(dev2_path.read_bytes(), dev2_bytes)
        self.assertEqual(list(dev2_path.parent.glob("*.bak.*")), [])
        self.assertEqual(
            json.loads(dev2_path.read_text(encoding="utf-8"))["hooks"]["PreToolUse"],
            seeded_dev2["hooks"]["PreToolUse"],
        )

    def test_hook_uninstall_mixed_entry_keeps_other_handler(self) -> None:
        _path, command = self._install_dev1()
        path = self._settings_path("dev2")
        path.parent.mkdir(parents=True, exist_ok=True)
        am_handler = {
            "type": "command",
            "command": "am hook-dispatch --host claude --event PreToolUse",
        }
        comm_handler = {"type": "command", "command": command}
        existing = {
            "env": {"KEEP": "1"},
            "hooks": {
                "PreToolUse": [
                    {"matcher": "Bash", "hooks": [am_handler, comm_handler]},
                    {"matcher": "Other", "hooks": [{"type": "command", "command": "x"}]},
                ]
            },
        }
        path.write_text(json.dumps(existing, indent=2) + "\n", encoding="utf-8")
        rc, out, err = self.run_comm(
            hook_action="uninstall",
            bot=["dev2"],
            all=False,
            json=True,
            profile=str(self.profile),
            manifests_dir=str(self.manifests),
            codync_home=str(self.home),
        )
        self.assertEqual(rc, 0, err)
        self.assertEqual(json.loads(out)["bots"][0]["status"], "removed")
        data = json.loads(path.read_text(encoding="utf-8"))
        self.assertEqual(data["env"], {"KEEP": "1"})
        self.assertEqual(
            data["hooks"]["PreToolUse"][0], {"matcher": "Bash", "hooks": [am_handler]}
        )
        self.assertEqual(data["hooks"]["PreToolUse"][1], existing["hooks"]["PreToolUse"][1])

    def test_hook_status_validates_installed_command_and_is_read_only(self) -> None:
        path, command = self._install_dev1()
        original_bytes = path.read_bytes()
        backups_before = sorted(path.parent.glob("settings.local.json.bak.*"))

        rc, out, err = self.run_comm(
            hook_action="status",
            bot=["dev1"],
            all=False,
            json=True,
            profile=str(self.profile),
            manifests_dir=str(self.manifests),
            codync_home=str(self.home),
        )
        self.assertEqual(rc, 0, err)
        good = json.loads(out)["bots"][0]
        self.assertEqual(good["status"], "installed")
        self.assertTrue(good["valid"])
        self.assertEqual(good["problems"], [])
        self.assertFalse((self.home / "comm.manage" / "audit.log").exists())
        self.assertEqual(path.read_bytes(), original_bytes)
        self.assertEqual(
            sorted(path.parent.glob("settings.local.json.bak.*")), backups_before
        )

        tokens = shlex.split(command)

        def replace_after(flag: str, value: str) -> str:
            updated = list(tokens)
            index = updated.index(flag)
            updated[index + 1] = value
            return " ".join(shlex.quote(part) for part in updated)

        missing_home = list(tokens)
        home_index = missing_home.index("--codync-home")
        del missing_home[home_index:home_index + 2]
        missing_home_cmd = " ".join(shlex.quote(part) for part in missing_home)

        script_index = next(
            index
            for index, token in enumerate(tokens)
            if token.endswith("comm_manage.py")
        )
        missing_script = list(tokens)
        missing_script[script_index] = "/nonexistent/comm_manage.py"
        missing_script_cmd = " ".join(shlex.quote(part) for part in missing_script)

        bad_profile = self.base / "bad-profile.json"
        bad_profile.write_text("{bad json", encoding="utf-8")
        empty_manifests = self.base / "empty-manifests"
        empty_manifests.mkdir()

        cases = [
            (missing_home_cmd, "--codync-home"),
            (replace_after("--codync-home", str(self.base / "other-home")), "codync-home"),
            (replace_after("--bot", "dev2"), "--bot"),
            (missing_script_cmd, "script"),
            (
                replace_after("--profile", str(self.base / "missing-profile.json")),
                "--profile",
            ),
            (replace_after("--profile", str(bad_profile)), "not loadable"),
            (
                replace_after(
                    "--manifests-dir", str(self.base / "missing-manifests")
                ),
                "--manifests-dir",
            ),
            (replace_after("--manifests-dir", str(empty_manifests)), "not loadable"),
        ]
        for bad_command, needle in cases:
            self._set_installed_command(path, bad_command)
            before = path.read_bytes()
            rc, out, err = self.run_comm(
                hook_action="status",
                bot=["dev1"],
                all=False,
                json=True,
                profile=str(self.profile),
                manifests_dir=str(self.manifests),
                codync_home=str(self.home),
            )
            self.assertEqual(rc, 1, f"{needle}: {out} {err}")
            item = json.loads(out)["bots"][0]
            self.assertEqual(item["status"], "invalid", needle)
            self.assertTrue(item["problems"], needle)
            self.assertTrue(
                any(needle in problem for problem in item["problems"]),
                f"{needle}: {item['problems']}",
            )
            self.assertEqual(path.read_bytes(), before)
            self.assertEqual(
                sorted(path.parent.glob("settings.local.json.bak.*")),
                backups_before,
            )
            self.assertFalse((self.home / "comm.manage" / "audit.log").exists())

    def test_hook_install_error_cases(self) -> None:
        rc, out, err = self.run_comm(
            hook_action="install",
            bot=["someone-unknown"],
            all=False,
            json=True,
            profile=str(self.profile),
            manifests_dir=str(self.manifests),
            codync_home=str(self.home),
        )
        self.assertEqual(rc, 2)
        self.assertEqual(json.loads(out)["bots"][0]["status"], "error")

        path = self._settings_path("dev2")
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("{bad json", encoding="utf-8")
        rc, out, err = self.run_comm(
            hook_action="install",
            bot=["dev2"],
            all=False,
            json=True,
            profile=str(self.profile),
            manifests_dir=str(self.manifests),
            codync_home=str(self.home),
        )
        self.assertEqual(rc, 1)
        self.assertIn("invalid JSON", out)

        malformed_pre = json.dumps({"hooks": {"PreToolUse": {"bad": 1}}})
        path.write_text(malformed_pre, encoding="utf-8")
        rc, out, err = self.run_comm(
            hook_action="install",
            bot=["dev2"],
            all=False,
            json=True,
            profile=str(self.profile),
            manifests_dir=str(self.manifests),
            codync_home=str(self.home),
        )
        self.assertEqual(rc, 1)
        self.assertIn("PreToolUse", out)
        self.assertEqual(path.read_text(encoding="utf-8"), malformed_pre)
        self.assertEqual(list(path.parent.glob("settings.local.json.bak.*")), [])

        target = self.base / "target-settings.json"
        target.write_text("{}", encoding="utf-8")
        path.unlink()
        path.symlink_to(target)
        rc, out, err = self.run_comm(
            hook_action="install",
            bot=["dev2"],
            all=False,
            json=True,
            profile=str(self.profile),
            manifests_dir=str(self.manifests),
            codync_home=str(self.home),
        )
        self.assertEqual(rc, 1)
        self.assertIn("symlink", out)

        workspace = self.home / "bots" / TARGETS["rev"] / "workspace"
        # Remove the workspace; the default fallback directory no longer exists.
        for child in sorted(workspace.rglob("*"), reverse=True):
            if child.is_file():
                child.unlink()
            elif child.is_dir():
                child.rmdir()
        workspace.rmdir()
        rc, out, err = self.run_comm(
            hook_action="install",
            bot=["rev"],
            all=False,
            json=True,
            profile=str(self.profile),
            manifests_dir=str(self.manifests),
            codync_home=str(self.home),
        )
        self.assertEqual(rc, 2)
        self.assertIn("workspace directory not found", out)

    def test_hook_write_errors_are_controlled_and_handler_detection_is_token_based(self) -> None:
        path = self._settings_path("dev1")
        seeded = self._seed_am_settings("dev1")
        original = path.read_bytes()
        with mock.patch.object(
            comm_manage, "atomic_exclusive_backup", side_effect=OSError("disk full")
        ):
            rc, out, err = self.run_comm(
                hook_action="install",
                bot=["dev1"],
                all=False,
                json=True,
                profile=str(self.profile),
                manifests_dir=str(self.manifests),
                codync_home=str(self.home),
            )
        self.assertEqual(rc, 1)
        self.assertIn("cannot update Claude settings", out)
        self.assertNotIn("Traceback", out + err)
        self.assertEqual(path.read_bytes(), original)
        self.assertEqual(path.parent.exists(), True)

        rc, out, err = self.run_comm(
            hook_action="install",
            bot=["dev1"],
            all=False,
            json=True,
            profile=str(self.profile),
            manifests_dir=str(self.manifests),
            codync_home=str(self.home),
        )
        self.assertEqual(rc, 0, err)
        installed_bytes = path.read_bytes()
        with mock.patch.object(
            comm_manage, "atomic_write_bytes", side_effect=OSError("read-only")
        ):
            rc, out, err = self.run_comm(
                hook_action="uninstall",
                bot=["dev1"],
                all=False,
                json=True,
                profile=str(self.profile),
                manifests_dir=str(self.manifests),
                codync_home=str(self.home),
            )
        self.assertEqual(rc, 1)
        self.assertIn("cannot update Claude settings", out)
        self.assertNotIn("Traceback", out + err)
        self.assertEqual(path.read_bytes(), installed_bytes)
        self.assertTrue(seeded)  # seeded fixture remains valid JSON

        self.assertTrue(
            comm_manage._is_comm_handler(
                {"command": "/x/comm_manage.py  hook  run --bot dev1"}
            )
        )
        self.assertTrue(
            comm_manage._is_comm_handler(
                {"command": "/x/comm_manage.py\thook\trun --bot dev1"}
            )
        )
        self.assertFalse(
            comm_manage._is_comm_handler(
                {"command": "/x/comm_manage.py status --bot dev1"}
            )
        )


class HookRunContractTests(CommTestBase):
    def test_hook_ignores_other_tools_and_events(self) -> None:
        rc, _out, err = self.run_hook(
            {"hook_event_name": "PreToolUse", "tool_name": "Read", "tool_input": {}}
        )
        self.assertEqual(rc, 0, err)
        rc, _out, err = self.run_hook(
            {"hook_event_name": "PostToolUse", "tool_name": "mcp__chat__send_message", "tool_input": {"to": "user", "text": "hi"}}
        )
        self.assertEqual(rc, 0, err)
        rc, _out, err = self.run_hook(
            self.send_payload("hi"), extra={"event": "Stop"}
        )
        self.assertEqual(rc, 0, err)

    def test_hook_payload_validation_and_identity_resolution(self) -> None:
        rc, _out, err = self.run_hook("{not json")
        self.assertEqual(rc, 2)
        self.assertIn("payload", err)

        rc, _out, err = self.run_hook(
            {"hook_event_name": "PreToolUse", "tool_name": "mcp__chat__send_message", "tool_input": "x"}
        )
        self.assertEqual(rc, 2)
        self.assertIn("payload", err)

        rc, _out, err = self.run_hook(
            {"hook_event_name": "PreToolUse", "tool_name": "mcp__chat__send_message", "tool_input": {"to": "user", "text": 123}}
        )
        self.assertEqual(rc, 2)
        self.assertIn("invalid_input", err)

        cwd_payload = self.send_payload("hello from cwd")
        cwd_payload["cwd"] = str(self.home / "bots" / TARGETS["dev1"] / "workspace")
        rc, _out, err = self.run_hook(cwd_payload, bot=None)
        self.assertEqual(rc, 0, err)

        unknown_cwd_payload = self.send_payload("hello from nowhere")
        unknown_cwd_payload["cwd"] = str(self.base / "not-a-bot")
        rc, _out, err = self.run_hook(unknown_cwd_payload, bot=None)
        self.assertEqual(rc, 2)
        self.assertIn("cannot resolve caller", err)

        rc, _out, err = self.run_hook(self.send_payload("hello"), bot="ghost")
        self.assertEqual(rc, 2)
        self.assertIn("unknown bot identity", err)

    def test_root_cli_comm_hook_status_dispatch(self) -> None:
        command = [
            sys.executable,
            str(ROOT / "codync-diy"),
            "comm",
            "hook",
            "status",
            "--bot",
            "dev1",
            "--profile",
            str(self.profile),
            "--manifests-dir",
            str(self.manifests),
            "--codync-home",
            str(self.home),
            "--json",
        ]
        proc = subprocess.run(command, capture_output=True, text=True, timeout=60)
        self.assertEqual(proc.returncode, 1, proc.stderr)
        payload = json.loads(proc.stdout)
        self.assertEqual(payload["action"], "status")
        self.assertEqual(payload["bots"][0]["bot"], "dev1")


class HookErrorContractTests(CommTestBase):
    def test_hook_run_converts_comm_error_and_unexpected_to_exit2(self) -> None:
        with mock.patch.object(
            comm_manage,
            "_load_context",
            side_effect=comm_manage.CommError(1, "line1\nSECRET_DETAIL"),
        ):
            rc, out, err = self.run_hook(self.send_payload("hello"))
        self.assertEqual(rc, 2)
        self.assertEqual(out, "")
        self.assertNotIn("Traceback", err)
        self.assertEqual(len(err.strip().splitlines()), 1)
        self.assertIn("comm.manage error: line1 SECRET_DETAIL", err)

        with mock.patch.object(
            comm_manage,
            "_load_context",
            side_effect=RuntimeError("SECRET_SHOULD_NOT_APPEAR"),
        ):
            rc, out, err = self.run_hook(self.send_payload("hello"))
        self.assertEqual(rc, 2)
        self.assertEqual(out, "")
        self.assertNotIn("Traceback", err)
        self.assertNotIn("SECRET_SHOULD_NOT_APPEAR", err)
        self.assertEqual(len(err.strip().splitlines()), 1)
        self.assertIn(
            "comm.manage error: unexpected hook failure (RuntimeError)", err
        )

        with mock.patch.object(
            comm_manage,
            "_load_context",
            side_effect=comm_manage.CommError(1, "non-hook error"),
        ):
            rc, out, err = self.run_comm(
                hook_action="install",
                bot=["dev1"],
                all=False,
                json=True,
                profile=str(self.profile),
                manifests_dir=str(self.manifests),
                codync_home=str(self.home),
            )
        self.assertEqual(rc, 1)
        self.assertIn("comm.manage error: non-hook error", err)

    def _run_probe(self, raiser: str) -> subprocess.CompletedProcess:
        script = self.base / "hook-probe.py"
        script.write_text(
            "import importlib.util, sys\n"
            "from pathlib import Path\n"
            "ROOT = Path(sys.argv[1])\n"
            "sys.path.insert(0, str(ROOT))\n"
            "spec = importlib.util.spec_from_file_location(\n"
            "    'comm_manage_probe',\n"
            "    ROOT / 'extensions' / 'comm.manage' / 'comm_manage.py',\n"
            ")\n"
            "mod = importlib.util.module_from_spec(spec)\n"
            "spec.loader.exec_module(mod)\n"
            "def boom(*args, **kwargs):\n"
            f"    raise {raiser}\n"
            "mod._load_context = boom\n"
            "rc = mod.main([\n"
            "    'hook', 'run', '--bot', 'dev1', '--profile', sys.argv[2],\n"
            "    '--manifests-dir', sys.argv[3], '--codync-home', sys.argv[4],\n"
            "])\n"
            "raise SystemExit(rc)\n",
            encoding="utf-8",
        )
        return subprocess.run(
            [
                sys.executable,
                "-I",
                str(script),
                str(ROOT),
                str(self.profile),
                str(self.manifests),
                str(self.home),
            ],
            input=json.dumps(self.send_payload("hello probe")),
            capture_output=True,
            text=True,
            timeout=60,
        )

    def test_hook_run_subprocess_probes_exit2_without_traceback(self) -> None:
        unexpected = self._run_probe('RuntimeError("SECRET_SHOULD_NOT_APPEAR")')
        self.assertEqual(unexpected.returncode, 2, unexpected.stderr)
        self.assertEqual(unexpected.stdout, "")
        self.assertNotIn("Traceback", unexpected.stderr)
        self.assertNotIn("SECRET_SHOULD_NOT_APPEAR", unexpected.stderr)
        self.assertEqual(len(unexpected.stderr.strip().splitlines()), 1)
        self.assertIn("unexpected hook failure (RuntimeError)", unexpected.stderr)

        comm_error = self._run_probe(
            'mod.CommError(1, "line1\\nSECRET_LINE_TWO")'
        )
        self.assertEqual(comm_error.returncode, 2, comm_error.stderr)
        self.assertEqual(comm_error.stdout, "")
        self.assertNotIn("Traceback", comm_error.stderr)
        self.assertEqual(len(comm_error.stderr.strip().splitlines()), 1)
        self.assertIn("comm.manage error: line1 SECRET_LINE_TWO", comm_error.stderr)


class AuditLogTests(CommTestBase):
    def _audit_path(self) -> Path:
        return self.home / "comm.manage" / "audit.log"

    def _records(self) -> list[dict]:
        raw = self._audit_path().read_text(encoding="utf-8")
        return [json.loads(line) for line in raw.splitlines() if line.strip()]

    def test_audit_records_allowed_blocked_and_errors(self) -> None:
        secret_text = "audit allowed secret message"
        rc, out, err = self.run_hook(self.send_payload(secret_text))
        self.assertEqual(rc, 0, err)
        path = self._audit_path()
        self.assertTrue(path.is_file())
        if os.name == "posix":
            self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
            self.assertEqual(
                stat.S_IMODE(path.parent.stat().st_mode), 0o700
            )
        records = self._records()
        self.assertGreaterEqual(len(records), 1)
        last = records[-1]
        self.assertEqual(set(last), {"ts", "caller", "rule", "blocked"})
        self.assertIsInstance(last["ts"], (int, float))
        self.assertNotIsInstance(last["ts"], bool)
        self.assertEqual(last["caller"], "dev1")
        self.assertEqual(last["rule"], "allow")
        self.assertIs(last["blocked"], False)
        raw = path.read_text(encoding="utf-8")
        self.assertNotIn(secret_text, raw)
        self.assertNotIn(TARGETS["shef"], raw)

        rc, _out, err = self.run_hook(self.send_payload("x" * 700))
        self.assertEqual(rc, 2)
        last = self._records()[-1]
        self.assertEqual(last["rule"], "byte_limit")
        self.assertIs(last["blocked"], True)
        self.assertEqual(last["caller"], "dev1")
        raw = path.read_text(encoding="utf-8")
        self.assertNotIn(TARGETS["shef"], raw)

        rc, _out, err = self.run_hook("{not json")
        self.assertEqual(rc, 2)
        last = self._records()[-1]
        self.assertEqual(last["rule"], "payload")
        self.assertIs(last["blocked"], True)
        self.assertEqual(last["caller"], "unknown")

        with mock.patch.object(
            comm_manage,
            "_load_context",
            side_effect=comm_manage.CommError(1, "SECRET_AUDIT_ERROR"),
        ):
            rc, _out, err = self.run_hook(self.send_payload("hello"))
        self.assertEqual(rc, 2)
        last = self._records()[-1]
        self.assertEqual(last["rule"], "error")
        self.assertIs(last["blocked"], True)
        self.assertEqual(last["caller"], "unknown")
        self.assertNotIn("SECRET_AUDIT_ERROR", path.read_text(encoding="utf-8"))

        with mock.patch.object(
            comm_manage,
            "_load_context",
            side_effect=RuntimeError("SECRET_AUDIT_INTERNAL"),
        ):
            rc, _out, err = self.run_hook(self.send_payload("hello"))
        self.assertEqual(rc, 2)
        last = self._records()[-1]
        self.assertEqual(last["rule"], "internal_error")
        self.assertIs(last["blocked"], True)
        self.assertEqual(last["caller"], "unknown")
        self.assertNotIn("SECRET_AUDIT_INTERNAL", path.read_text(encoding="utf-8"))

    def test_non_guarded_tools_do_not_write_audit(self) -> None:
        rc, _out, err = self.run_hook(
            {"hook_event_name": "PreToolUse", "tool_name": "Read", "tool_input": {}}
        )
        self.assertEqual(rc, 0, err)
        self.assertFalse(self._audit_path().exists())
        rc, _out, err = self.run_hook(
            {
                "hook_event_name": "PostToolUse",
                "tool_name": "mcp__chat__send_message",
                "tool_input": {"to": "user", "text": "hi"},
            }
        )
        self.assertEqual(rc, 0, err)
        self.assertFalse(self._audit_path().exists())

    def test_audit_failure_does_not_change_decision(self) -> None:
        self._audit_path().parent.mkdir(parents=True, exist_ok=True)
        self._audit_path().mkdir()
        rc, _out, err = self.run_hook(self.send_payload("audit dir allowed"))
        self.assertEqual(rc, 0, err)
        self.assertEqual(err, "")
        self.assertNotIn("Traceback", err)
        rc, _out, err = self.run_hook(self.send_payload("x" * 700))
        self.assertEqual(rc, 2)
        self.assertIn("byte_limit", err)
        self.assertNotIn("Traceback", err)

        with mock.patch.object(
            comm_manage, "_append_audit", side_effect=RuntimeError("audit boom")
        ):
            rc, _out, err = self.run_hook(self.send_payload("patched audit allowed"))
            self.assertEqual(rc, 0, err)
            self.assertEqual(err, "")
            rc, _out, err = self.run_hook(self.send_payload("y" * 700))
            self.assertEqual(rc, 2)
            self.assertIn("byte_limit", err)
            self.assertNotIn("Traceback", err)

        self._audit_path().rmdir()
        with mock.patch.object(
            comm_manage.os, "write", side_effect=OSError("audit write boom")
        ):
            comm_manage._append_audit(self.home, "dev1", "allow", False)
            rc, _out, err = self.run_hook(self.send_payload("write boom audit"))
            self.assertEqual(rc, 0, err)
            self.assertEqual(err, "")
            self.assertNotIn("Traceback", err)

        if os.name == "posix":
            if self._audit_path().is_dir():
                self._audit_path().rmdir()
            elif self._audit_path().exists() or self._audit_path().is_symlink():
                self._audit_path().unlink()
            victim = self.base / "audit-victim.txt"
            victim.write_text("keep me", encoding="utf-8")
            os.symlink(victim, self._audit_path())
            rc, _out, err = self.run_hook(self.send_payload("symlink audit"))
            self.assertEqual(rc, 0, err)
            self.assertEqual(victim.read_text(encoding="utf-8"), "keep me")
            self.assertTrue(self._audit_path().is_symlink())


if __name__ == "__main__":
    unittest.main()
