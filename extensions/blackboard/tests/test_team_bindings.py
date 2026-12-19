#!/usr/bin/env python3
"""Tests for the read-only blackboard team bindings loader (stdlib only)."""

from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from core.team_bindings import (
    SCHEMA_ID,
    TeamBindingsError,
    bindings_path,
    lens_bindings,
    load_team_bindings,
    member_entry,
    members_for_blackboard_role,
)


def sample_bindings():
    return {
        "schema": SCHEMA_ID,
        "source_sha256": "0" * 64,
        "organization": {"id": "example-org", "name": "Example Organization"},
        "company": {"id": "example-org", "name": "Example Organization"},
        "members": {
            "example-admin": {
                "name": "Example Admin",
                "title": "Team Administrator",
                "governance_role": "admin",
                "capabilities": [],
                "blackboard_roles": ["coordinator"],
                "lenses": [],
            },
            "example-worker-code": {
                "name": "Example Worker Code",
                "title": "Implementation Worker",
                "governance_role": "member",
                "capabilities": ["worker:code"],
                "blackboard_roles": ["developer"],
                "lenses": [],
            },
            "example-lens-verdict": {
                "name": "Example Lens Verdict",
                "title": "Independent Reviewer",
                "governance_role": "member",
                "capabilities": ["lens:verdict_only"],
                "blackboard_roles": ["verifier"],
                "lenses": ["verdict_only"],
            },
        },
    }


class TeamBindingsTests(unittest.TestCase):
    def test_missing_file_returns_none_and_path_uses_codync_home(self):
        with tempfile.TemporaryDirectory(prefix="bb-bind-") as td:
            home = Path(td) / "home"
            self.assertEqual(
                bindings_path(home),
                home / "blackboard" / "team_bindings.json",
            )
            old = os.environ.get("CODYNC_HOME")
            os.environ["CODYNC_HOME"] = str(home)
            try:
                self.assertEqual(
                    bindings_path(), home / "blackboard" / "team_bindings.json"
                )
            finally:
                if old is None:
                    os.environ.pop("CODYNC_HOME", None)
                else:
                    os.environ["CODYNC_HOME"] = old
            self.assertIsNone(load_team_bindings(codync_home=home))

    def test_loads_valid_bindings_and_queries(self):
        with tempfile.TemporaryDirectory(prefix="bb-bind-") as td:
            home = Path(td) / "home"
            path = bindings_path(home)
            path.parent.mkdir(parents=True)
            path.write_text(
                json.dumps(sample_bindings(), ensure_ascii=False, indent=2) + "\n",
                encoding="utf-8",
            )
            data = load_team_bindings(codync_home=home)
            self.assertIsNotNone(data)
            self.assertEqual(data["schema"], SCHEMA_ID)
            self.assertEqual(member_entry(data, "example-worker-code")["name"], "Example Worker Code")
            self.assertIsNone(member_entry(data, "missing"))
            self.assertEqual(members_for_blackboard_role(data, "developer"), ["example-worker-code"])
            self.assertEqual(members_for_blackboard_role(data, "verifier"), ["example-lens-verdict"])
            self.assertEqual(
                lens_bindings(data), {"example-lens-verdict": ["verdict_only"]}
            )

    def test_rejects_malformed_bindings(self):
        cases = [
            "{not json",
            json.dumps({"schema": "wrong", "members": {}}),
            json.dumps({"schema": SCHEMA_ID, "members": []}),
            json.dumps(
                {
                    "schema": SCHEMA_ID,
                    "members": {
                        "bad": {
                            "name": "Bad",
                            "governance_role": "owner",
                            "capabilities": [],
                            "blackboard_roles": [],
                            "lenses": [],
                        }
                    },
                }
            ),
            json.dumps(
                {
                    "schema": SCHEMA_ID,
                    "members": {
                        "bad": {
                            "name": "Bad",
                            "governance_role": "member",
                            "capabilities": "worker:code",
                            "blackboard_roles": [],
                            "lenses": [],
                        }
                    },
                }
            ),
        ]
        for payload in cases:
            with self.subTest(payload=payload[:40]):
                with tempfile.TemporaryDirectory(prefix="bb-bind-bad-") as td:
                    path = Path(td) / "team_bindings.json"
                    path.write_text(payload, encoding="utf-8")
                    with self.assertRaises(TeamBindingsError):
                        load_team_bindings(path=path)


if __name__ == "__main__":
    unittest.main()
