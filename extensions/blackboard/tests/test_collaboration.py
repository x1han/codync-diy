"""Tests for the v0.4.0 generalized collaboration layer."""

from __future__ import annotations

import copy
import json
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from contextlib import contextmanager
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
REPO_ROOT = ROOT.parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from adapters.base import BaseAdapter
from adapters.cli_adapter import CLIAdapter
from core.board import Board, atomic_write_bytes, canonical_bytes, sha256_hex
from core.brief import format_brief
from core.collaboration import HighSpeedRunner, run_high_speed_task
from core.errors import (
    AuthorizationError,
    BoardError,
    IntegrityError,
    InvalidTransition,
    ValidationError,
)
from core.gate_runner import GateRunner
from core.lenses import (
    DIRECT_PATCH,
    VERDICT_ONLY,
    LensRunner,
    PatchApplyError,
    PatchMergeError,
    apply_patch_sequence,
    derive_patch_paths,
    gc_patch_branches,
    load_review_bundle,
    merge_patch_back,
    patch_branch,
    patch_ident,
    patch_worktree_path,
    revised_artifact_id,
    validate_defect,
    validate_lens_output,
    validate_patch,
    validate_review_bundle,
    validate_role_lens,
)
from core.task_control import (
    TaskControlStore,
    cancel_task,
    handoff_commander,
    process_group_members,
    process_ref_alive,
    process_start_time,
    proc_pids_with_env_token,
    supersede_task,
    terminate_process_tree,
)
from core.team_profile import (
    authorize_action,
    default_commander,
    load_team_profile,
    role_of,
    validate_identity,
    validate_team_profile,
)
from core.validation import validate_artifact, validate_spec, validate_state

FIXED_TS = "2026-12-19T12:00:00Z"


def fixed_clock() -> str:
    return FIXED_TS


def git_env() -> dict:
    env = os.environ.copy()
    env.update(
        {
            "GIT_AUTHOR_NAME": "AB Test",
            "GIT_AUTHOR_EMAIL": "ab@example.invalid",
            "GIT_COMMITTER_NAME": "AB Test",
            "GIT_COMMITTER_EMAIL": "ab@example.invalid",
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_CONFIG_GLOBAL": os.devnull,
            "GIT_TERMINAL_PROMPT": "0",
        }
    )
    return env


def run_git(repo: Path, *args: str, check: bool = True) -> subprocess.CompletedProcess:
    proc = subprocess.run(
        ["git", "-C", str(repo), *args],
        capture_output=True,
        env=git_env(),
    )
    if check and proc.returncode != 0:
        raise AssertionError(
            f"git {' '.join(args)} failed ({proc.returncode}): "
            f"{proc.stderr.decode('utf-8', errors='replace')}"
        )
    return proc


def init_repo(repo: Path) -> str:
    repo.mkdir(parents=True)
    run_git(repo, "init", "-q", "-b", "main")
    (repo / "base.txt").write_text("base\n", encoding="utf-8")
    (repo / "frozen").mkdir()
    (repo / "frozen" / "source.txt").write_text("secret\n", encoding="utf-8")
    (repo / "allowed").mkdir()
    (repo / "allowed" / "move.txt").write_text("move\n", encoding="utf-8")
    (repo / "src").mkdir()
    (repo / "src" / "keep.txt").write_text("keep\n", encoding="utf-8")
    run_git(repo, "add", ".")
    run_git(repo, "commit", "-qm", "base")
    return run_git(repo, "rev-parse", "HEAD").stdout.decode().strip()


def make_commit(
    repo: Path,
    base_sha: str,
    branch: str,
    changes: dict[str, str] | None = None,
    *,
    delete: list[str] | None = None,
    rename: list[tuple[str, str]] | None = None,
    message: str = "change",
) -> tuple[str, list[dict]]:
    changes = dict(changes or {})
    delete = list(delete or [])
    rename = list(rename or [])
    fd, index_path = tempfile.mkstemp(prefix="ab-index-")
    os.close(fd)
    os.unlink(index_path)
    env = git_env()
    env["GIT_INDEX_FILE"] = index_path

    def g(*args: str, input_data: bytes | None = None) -> subprocess.CompletedProcess:
        proc = subprocess.run(
            ["git", "-C", str(repo), *args],
            input=input_data,
            capture_output=True,
            env=env,
        )
        if proc.returncode != 0:
            raise AssertionError(
                f"git {' '.join(args)} failed: "
                f"{proc.stderr.decode('utf-8', errors='replace')}"
            )
        return proc

    changed_files: list[dict] = []
    try:
        g("read-tree", base_sha)

        def exists_in_base(path: str) -> bool:
            probe = subprocess.run(
                ["git", "-C", str(repo), "cat-file", "-e", f"{base_sha}:{path}"],
                capture_output=True,
                env=env,
            )
            return probe.returncode == 0

        for old_path, new_path in rename:
            base_content = subprocess.run(
                ["git", "-C", str(repo), "show", f"{base_sha}:{old_path}"],
                capture_output=True,
                env=env,
            )
            if base_content.returncode != 0:
                raise AssertionError(f"rename source missing in base: {old_path}")
            content = changes.pop(new_path, base_content.stdout)
            g("update-index", "--force-remove", old_path)
            blob = g("hash-object", "-w", "--stdin", input_data=content).stdout.decode().strip()
            g("update-index", "--add", "--cacheinfo", f"100644,{blob},{new_path}")
            changed_files.append(
                {"path": new_path, "change_type": "renamed", "old_path": old_path}
            )
        for path in delete:
            g("update-index", "--force-remove", path)
            changed_files.append({"path": path, "change_type": "deleted"})
        for path, content in changes.items():
            existed = exists_in_base(path)
            data = content if isinstance(content, bytes) else content.encode("utf-8")
            blob = g("hash-object", "-w", "--stdin", input_data=data).stdout.decode().strip()
            g("update-index", "--add", "--cacheinfo", f"100644,{blob},{path}")
            changed_files.append(
                {"path": path, "change_type": "modified" if existed else "added"}
            )
        tree = g("write-tree").stdout.decode().strip()
        commit = g("commit-tree", tree, "-p", base_sha, "-m", message).stdout.decode().strip()
        run_git(repo, "update-ref", f"refs/heads/{branch}", commit)
        return commit, changed_files
    finally:
        try:
            os.unlink(index_path)
        except OSError:
            pass


def make_spec(
    task_id: str,
    repo: Path,
    base: str,
    *,
    commands: list[dict] | None = None,
    frozen: list[str] | None = None,
    max_failed_rounds: int | None = None,
    gate_git_metadata: bool | None = None,
) -> dict:
    spec = {
        "schema_version": "1.1.0",
        "task_id": task_id,
        "title": "Collab test",
        "objective": "Exercise collaboration",
        "workspace": {"repo_root": str(repo), "base_commit": base},
        "frozen_boundaries": {"paths": list(frozen or [])},
        "acceptance_commands": commands
        or [{"id": "check-app", "command": "test -f app.txt"}],
        "created_at": FIXED_TS,
    }
    if max_failed_rounds is not None:
        spec["max_failed_rounds"] = max_failed_rounds
    if gate_git_metadata is not None:
        spec["gate_git_metadata"] = gate_git_metadata
    return spec


def make_artifact(
    task_id: str,
    round_num: int,
    repo_root: str | Path,
    base_commit: str,
    branch: str,
    commit_sha: str,
    changed_files: list[dict],
    *,
    artifact_id: str | None = None,
    summary: str = "developer artifact",
) -> dict:
    return {
        "schema_version": "1.0.0",
        "artifact_id": artifact_id or f"art-{task_id}-r{round_num}",
        "task_id": task_id,
        "round": round_num,
        "producer": "fake-dev",
        "workspace": {
            "repo_root": str(repo_root),
            "base_commit": base_commit,
            "branch": branch,
            "commit_sha": commit_sha,
        },
        "changed_files": changed_files,
        "summary": summary,
        "artifacts": [],
        "created_at": FIXED_TS,
    }


def make_profile(
    *,
    admin: str = "admin-bot",
    lead: str | None = "lead-bot",
    lenses: list[dict] | None = None,
    max_brief: int = 150,
    quiet: bool = True,
) -> dict:
    """Build a canonical shared team profile (bpc.manage/v1) for tests."""
    members: dict[str, dict] = {
        admin: {
            "name": "Admin Bot",
            "title": "Team Administrator",
            "governance_role": "admin",
            "capabilities": [],
            "identity_anchor": "Maintain team configuration and deployment hygiene.",
        }
    }
    if lead is not None:
        members[lead] = {
            "name": "Lead Bot",
            "title": "Team Lead",
            "governance_role": "lead",
            "capabilities": [],
            "identity_anchor": "Coordinate bounded work and surface unresolved conflicts.",
        }
    for worker_id in ("worker-1", "worker-2"):
        members[worker_id] = {
            "name": worker_id,
            "title": "Worker",
            "governance_role": "member",
            "capabilities": ["worker:code"],
            "identity_anchor": "Execute assigned work directly and report observed evidence.",
        }
    lens_list = copy.deepcopy(
        lenses
        if lenses is not None
        else [
            {
                "id": "lens-1",
                "bot": "lens-1",
                "mode": VERDICT_ONLY,
                "scope_globs": ["**"],
                "allowed_patch_globs": [],
            }
        ]
    )
    blackboard_lenses: dict[str, dict] = {}
    cap_for_mode = {VERDICT_ONLY: "lens:verdict_only", DIRECT_PATCH: "lens:direct_patch"}
    for lens in lens_list:
        mode = lens["mode"]
        lens_id = lens["id"]
        bot = lens["bot"]
        if bot not in members:
            members[bot] = {
                "name": bot,
                "title": "Lens",
                "governance_role": "member",
                "capabilities": [],
                "identity_anchor": "Review independently and report observed evidence.",
            }
        cap = cap_for_mode[mode]
        if cap not in members[bot]["capabilities"]:
            members[bot]["capabilities"].append(cap)
        cfg = {
            "bot": bot,
            "mode": mode,
            "scope_globs": list(lens["scope_globs"]),
            "allowed_patch_globs": list(lens["allowed_patch_globs"]),
        }
        if "rubric_path" in lens:
            cfg["rubric_path"] = lens["rubric_path"]
        blackboard_lenses[lens_id] = cfg
    return {
        "schema": "bpc.manage/v1",
        "organization": {"id": "example-org", "name": "Example Organization"},
        "company": {"id": "example-org", "name": "Example Organization"},
        "members": members,
        "blackboard": {
            "primary_group": "example-team",
            "quiet_when_human_away": quiet,
            "terminal_brief_max_chars": max_brief,
            "lenses": blackboard_lenses,
            "transport": {
                "allow_message_bot_for_formal_deliverables": False,
                "allow_brief_in_pair_groups": False,
            },
        },
    }


def make_lens_output(
    role_id: str,
    *,
    exit_code: int = 0,
    defects: list[dict] | None = None,
    patch_diff: str = "",
    session_id: str | None = None,
) -> dict:
    return {
        "role_id": role_id,
        "exit_code": exit_code,
        "defects": list(defects or []),
        "patch_diff": patch_diff,
        "session_id": session_id or f"sess-{role_id}",
    }


def make_defect(
    file: str = "app.txt",
    line: int = 1,
    rule_id: str = "lint",
    summary: str = "problem",
    repro_cmd: str = "",
) -> dict:
    return {
        "file": file,
        "line": line,
        "rule_id": rule_id,
        "summary": summary,
        "repro_cmd": repro_cmd,
    }


def make_patch_text(
    repo: Path,
    base_commit: str,
    changes: dict[str, str],
    tag: str,
    *,
    delete: list[str] | None = None,
    rename: list[tuple[str, str]] | None = None,
) -> str:
    branch = f"tmp-patch-{tag}"
    commit, _ = make_commit(
        repo,
        base_commit,
        branch,
        changes,
        delete=delete,
        rename=rename,
        message="patch template",
    )
    diff = run_git(
        repo, "diff", "--no-color", base_commit, commit
    ).stdout.decode("utf-8")
    run_git(repo, "branch", "-D", branch, check=False)
    return diff


class CollabAdapter(BaseAdapter):
    """In-process adapter for developer, lens, and notification observations."""

    def __init__(self, developer=None, lens=None):
        self.developer = developer
        self.lens = lens
        self.lock = threading.Lock()
        self.calls: list[dict] = []
        self.lens_observations: list[dict] = []
        self.notifications: list[dict] = []
        self.delivered: list[dict] = []
        self.active = 0
        self.max_active = 0
        self.fail_notify_remaining = 0

    def spawn_subagent(
        self,
        role,
        *,
        task,
        state,
        attempt_id,
        sandbox_dir=None,
        spec=None,
        artifact=None,
    ):
        with self.lock:
            self.calls.append(
                {
                    "role": role,
                    "task": task,
                    "attempt_id": attempt_id,
                    "round": state["round"],
                    "state": copy.deepcopy(state),
                    "sandbox_dir": sandbox_dir,
                    "spec": copy.deepcopy(spec),
                    "artifact": copy.deepcopy(artifact),
                }
            )
            self.active += 1
            self.max_active = max(self.max_active, self.active)
        try:
            ctx = {
                "role": role,
                "task": task,
                "state": copy.deepcopy(state),
                "attempt_id": attempt_id,
                "sandbox_dir": sandbox_dir,
                "spec": copy.deepcopy(spec),
                "artifact": copy.deepcopy(artifact),
            }
            if role == "developer":
                if self.developer is not None:
                    return self.developer(ctx)
                return self.default_developer(ctx)
            if role == "lens":
                self.lens_observations.append(inspect_lens_sandbox(sandbox_dir, ctx))
                if self.lens is not None:
                    return self.lens(ctx)
                role_id = state["lens"]["role_id"]
                return make_lens_output(role_id)
            raise NotImplementedError(f"unsupported role {role}")
        finally:
            with self.lock:
                self.active -= 1

    def default_developer(self, ctx):
        repo = Path(ctx["spec"]["workspace"]["repo_root"])
        base = ctx["spec"]["workspace"]["base_commit"]
        round_num = ctx["state"]["round"]
        branch = f"dev-{ctx['task']}-r{round_num}"
        commit, changed = make_commit(
            repo, base, branch, {"app.txt": f"ok round {round_num}\n"}
        )
        return make_artifact(
            ctx["task"], round_num, repo, base, branch, commit, changed
        )

    def notify_human(self, event_id, task_id, state, brief):
        with self.lock:
            self.notifications.append(
                {
                    "event_id": event_id,
                    "task_id": task_id,
                    "state": state["state"],
                    "brief": brief,
                }
            )
            should_fail = self.fail_notify_remaining > 0
            if should_fail:
                self.fail_notify_remaining -= 1
        if should_fail:
            raise RuntimeError("fake notification failure")
        with self.lock:
            self.delivered.append(
                {
                    "event_id": event_id,
                    "task_id": task_id,
                    "state": state["state"],
                    "brief": brief,
                }
            )


def inspect_lens_sandbox(sandbox_dir, ctx) -> dict:
    sb = Path(sandbox_dir)
    files = sorted(
        str(p.relative_to(sb)) for p in sb.rglob("*") if p.is_file()
    )
    obs = {
        "exists": sb.is_dir(),
        "git_any": any(p.name == ".git" for p in sb.rglob(".git")),
        "files": files,
        "board_files": sorted(
            str(p.relative_to(sb))
            for p in sb.rglob("*")
            if p.name in ("history.jsonl", "state.json", "control.json", "cancelled.json")
            or p.name in ("verdicts", "artifacts", "logs", "control-history.jsonl")
        ),
        "spec": None,
        "lens": None,
        "diff": None,
        "spec_mode": None,
        "lens_mode": None,
        "diff_mode": None,
        "state": copy.deepcopy(ctx["state"]),
        "artifact": copy.deepcopy(ctx["artifact"]),
    }
    for key, name in (
        ("spec", "spec.json"),
        ("lens", "lens.json"),
        ("diff", "diff.patch"),
    ):
        path = sb / name
        if path.is_file():
            if key != "diff":
                obs[key] = json.loads(path.read_text(encoding="utf-8"))
            else:
                obs[key] = path.read_text(encoding="utf-8", errors="replace")
            obs[f"{key}_mode"] = stat.S_IMODE(path.stat().st_mode)
    return obs


# ---------------------------------------------------------------------- team profile


class TeamProfileTests(unittest.TestCase):
    def test_example_profile_valid_and_helpers(self):
        example_path = REPO_ROOT / "schemas" / "examples" / "team_profile.example.json"
        profile = load_team_profile(example_path)
        self.assertEqual(profile["schema"], "bpc.manage/v1")
        self.assertEqual(default_commander(profile), "example-lead")
        no_lead = make_profile(lead=None)
        self.assertEqual(default_commander(no_lead), "admin-bot")
        self.assertEqual(role_of(profile, "example-admin"), "admin")
        self.assertEqual(role_of(profile, "example-lead"), "lead")
        self.assertIsNone(role_of(profile, "example-worker-code"))
        validate_identity(profile, "example-worker-code")
        validate_identity(profile, "example-lens-verdict")
        with self.assertRaises(AuthorizationError):
            validate_identity(profile, "unknown-bot")
        with self.assertRaises(AuthorizationError):
            validate_identity(profile, "")
        # A physical bot may hold worker and lens roles at once.
        self.assertIn(
            "example-worker-design",
            [worker["id"] for worker in profile["workers"]],
        )
        self.assertIn(
            "example-worker-design",
            [lens["bot"] for lens in profile["lenses"]],
        )

    def test_authorize_commander_hard_check_for_all_lead_actions(self):
        profile = make_profile()
        lead_control = {"commander_id": "lead-bot"}
        handoff_control = {"commander_id": "admin-bot"}
        for action in (
            "create_spec",
            "dispatch_workers",
            "schedule_lenses",
            "aggregate",
            "rework",
            "terminal_brief",
        ):
            # Current lead commander may perform every task-level lead action.
            self.assertTrue(authorize_action(profile, "lead-bot", action, lead_control))
            self.assertTrue(authorize_action(profile, "lead-bot", action))
            # Admin is not commander and must be rejected for every lead action,
            # including terminal_brief (Bug B regression).
            with self.assertRaises(AuthorizationError):
                authorize_action(profile, "admin-bot", action, lead_control)
            # After an atomic handoff the admin is commander; the stale lead must
            # be rejected for every lead action (Bug A regression).
            self.assertTrue(
                authorize_action(profile, "admin-bot", action, handoff_control)
            )
            with self.assertRaises(AuthorizationError):
                authorize_action(profile, "lead-bot", action, handoff_control)
            with self.assertRaises(AuthorizationError):
                authorize_action(profile, "lead-bot", action, handoff_control)

        # Passing a non-dict/malformed control is a hard fail, never a bypass.
        with self.assertRaises(AuthorizationError):
            authorize_action(profile, "admin-bot", "terminal_brief", {})
        with self.assertRaises(AuthorizationError):
            authorize_action(profile, "lead-bot", "terminal_brief", {"commander_id": None})

        # Without control, single-speaker separation still forbids admin lead
        # actions while an active lead exists.
        for action in (
            "create_spec",
            "dispatch_workers",
            "schedule_lenses",
            "aggregate",
            "rework",
            "terminal_brief",
        ):
            with self.assertRaises(AuthorizationError):
                authorize_action(profile, "admin-bot", action)

        # No lead: admin is fallback commander.
        no_lead = make_profile(lead=None)
        for action in (
            "create_spec",
            "dispatch_workers",
            "schedule_lenses",
            "aggregate",
            "rework",
            "terminal_brief",
        ):
            self.assertTrue(authorize_action(no_lead, "admin-bot", action))
            self.assertTrue(
                authorize_action(
                    no_lead, "admin-bot", action, {"commander_id": "admin-bot"}
                )
            )
            with self.assertRaises(AuthorizationError):
                authorize_action(
                    no_lead, "admin-bot", action, {"commander_id": "other"}
                )

    def test_authorize_admin_actions_and_emergency_controls(self):
        profile = make_profile()
        lead_control = {"commander_id": "lead-bot"}
        for action in (
            "env_ops",
            "team_ops",
            "cancel",
            "supersede",
            "force_cancel",
            "emergency_supersede",
            "audit",
            "final_closeout",
            "judge",
            "fallback_dispatch",
        ):
            self.assertTrue(authorize_action(profile, "admin-bot", action, lead_control))
            with self.assertRaises(AuthorizationError):
                authorize_action(profile, "lead-bot", action, lead_control)
        with self.assertRaises(AuthorizationError):
            authorize_action(profile, "worker-1", "dispatch_workers", lead_control)
        with self.assertRaises(ValidationError):
            authorize_action(profile, "lead-bot", "not-a-real-action")
        with self.assertRaises(AuthorizationError):
            authorize_action(profile, "pseudo-admin", "env_ops")

    def test_invalid_profiles_rejected(self):
        base = make_profile()
        validate_team_profile(base)
        for transport_key in (
            "allow_message_bot_for_formal_deliverables",
            "allow_brief_in_pair_groups",
        ):
            bad = copy.deepcopy(base)
            bad["blackboard"]["transport"][transport_key] = True
            with self.assertRaises(ValidationError):
                validate_team_profile(bad)
            bad2 = copy.deepcopy(base)
            bad2["blackboard"]["transport"][transport_key] = "false"
            with self.assertRaises(ValidationError):
                validate_team_profile(bad2)

        cases = []

        def add(mutator):
            bad = copy.deepcopy(base)
            mutator(bad)
            cases.append(bad)

        add(lambda p: p.pop("schema"))
        add(lambda p: p.__setitem__("schema", "bpc.manage/v2"))
        add(lambda p: p.pop("company"))
        add(lambda p: p.__setitem__("company", {"id": "Bad Slug", "name": "X"}))
        add(lambda p: p.__setitem__("companies", [{"id": "other", "name": "Other"}]))
        add(lambda p: p.__setitem__("companies", [
            {"id": "example-org", "name": "Example Organization"},
            {"id": "example-org", "name": "Duplicate"},
        ]))
        add(lambda p: p["members"]["admin-bot"].pop("governance_role"))
        add(lambda p: p["members"]["admin-bot"].__setitem__("governance_role", "owner"))
        add(lambda p: p["members"].__setitem__(
            "bad key", copy.deepcopy(p["members"]["admin-bot"])
        ))
        add(lambda p: p["members"]["admin-bot"].__setitem__("capabilities", ["x"]))
        add(lambda p: p["members"]["worker-1"].__setitem__("capabilities", ["worker:code", "worker:code"]))
        add(lambda p: p["members"]["worker-1"].__setitem__("company", "missing-company"))
        add(lambda p: p["members"]["worker-1"].__setitem__("name", " "))
        add(lambda p: p["members"]["worker-1"].__setitem__(
            "interaction_mode", {"mix": {"x_as_a_service": 90, "collaboration": 15, "facilitating": 5}}
        ))
        add(lambda p: p["members"]["worker-2"].__setitem__("governance_role", "admin"))
        add(lambda p: p["members"]["worker-2"].__setitem__("governance_role", "lead"))
        add(lambda p: p["blackboard"].pop("primary_group"))
        add(lambda p: p["blackboard"].__setitem__("primary_group", "  "))
        add(lambda p: p["blackboard"].__setitem__("quiet_when_human_away", "yes"))
        add(lambda p: p["blackboard"].__setitem__("terminal_brief_max_chars", 0))
        add(lambda p: p["blackboard"].__setitem__("terminal_brief_max_chars", 151))
        add(lambda p: p["blackboard"].__setitem__("terminal_brief_max_chars", True))
        add(lambda p: p["blackboard"].__setitem__("unknown", 1))
        add(lambda p: p["blackboard"]["lenses"].pop("lens-1"))
        add(lambda p: p["blackboard"]["lenses"].__setitem__(
            "bad key", copy.deepcopy(p["blackboard"]["lenses"]["lens-1"])
        ))
        add(lambda p: p["blackboard"]["lenses"]["lens-1"].__setitem__("bot", "missing-bot"))
        add(lambda p: p["blackboard"]["lenses"]["lens-1"].__setitem__("mode", "PATCH_MAYBE"))
        add(lambda p: p["blackboard"]["lenses"]["lens-1"].__setitem__("scope_globs", []))
        add(lambda p: p["blackboard"]["lenses"]["lens-1"].__setitem__(
            "allowed_patch_globs", ["src/**"]
        ))  # VERDICT_ONLY must be empty
        add(lambda p: p["blackboard"]["lenses"]["lens-1"].__setitem__(
            "scope_globs", ["../evil"]
        ))
        add(lambda p: p["blackboard"]["lenses"]["lens-1"].__setitem__(
            "rubric_path", "../rubric.md"
        ))
        add(lambda p: p["blackboard"]["lenses"].__setitem__(
            "lens-2",
            {
                "bot": "lens-1",
                "mode": DIRECT_PATCH,
                "scope_globs": ["docs/**"],
                "allowed_patch_globs": ["docs/**"],
            },
        ))
        add(lambda p: p.__setitem__("extra", True))
        for idx, bad_profile in enumerate(cases):
            with self.assertRaises(ValidationError, msg=f"profile case {idx}"):
                validate_team_profile(bad_profile)

    def test_direct_patch_lens_rules(self):
        lenses = [
            {
                "id": "lens-1",
                "bot": "lens-1",
                "mode": DIRECT_PATCH,
                "scope_globs": ["docs/**"],
                "allowed_patch_globs": [],
            }
        ]
        with self.assertRaises(ValidationError):
            validate_team_profile(make_profile(lenses=lenses))
        lenses[0]["allowed_patch_globs"] = ["../evil"]
        with self.assertRaises(ValidationError):
            validate_team_profile(make_profile(lenses=lenses))
        lenses[0]["allowed_patch_globs"] = ["docs/**"]
        lenses[0]["rubric_path"] = "../rubric.md"
        with self.assertRaises(ValidationError):
            validate_team_profile(make_profile(lenses=lenses))

    def test_direct_patch_lens_rejects_globs_outside_low_risk_allowlist(self):
        for bad_glob in ("src/**", "**", "docs/*.md"):
            lenses = [
                {
                    "id": "lens-1",
                    "bot": "lens-1",
                    "mode": DIRECT_PATCH,
                    "scope_globs": ["**"],
                    "allowed_patch_globs": [bad_glob],
                }
            ]
            with self.assertRaises(ValidationError, msg=bad_glob):
                validate_team_profile(make_profile(lenses=lenses))
        lenses = [
            {
                "id": "lens-1",
                "bot": "lens-1",
                "mode": DIRECT_PATCH,
                "scope_globs": ["**"],
                "allowed_patch_globs": ["README.md", "docs/**"],
            }
        ]
        validate_team_profile(make_profile(lenses=lenses))

    def test_same_bot_worker_and_lens_allowed_but_entity_ids_unique(self):
        lenses = [
            {
                "id": "lens-worker",
                "bot": "worker-1",
                "mode": VERDICT_ONLY,
                "scope_globs": ["**"],
                "allowed_patch_globs": [],
            }
        ]
        profile = make_profile(lenses=lenses)
        runtime = validate_team_profile(profile)
        self.assertIn("worker-1", [worker["id"] for worker in runtime["workers"]])
        self.assertEqual(runtime["lenses"][0]["bot"], "worker-1")
        validate_identity(profile, "worker-1")
        validate_identity(profile, "lens-worker")
        # Two admins or two leads are duplicate governance entities.
        bad = copy.deepcopy(profile)
        bad["members"]["worker-2"]["governance_role"] = "admin"
        with self.assertRaises(ValidationError):
            validate_team_profile(bad)
        bad = copy.deepcopy(profile)
        bad["members"]["worker-2"]["governance_role"] = "lead"
        with self.assertRaises(ValidationError):
            validate_team_profile(bad)
        # A lens role id may not reuse a worker role id, even for the same bot.
        bad = copy.deepcopy(profile)
        bad["blackboard"]["lenses"] = {
            "worker-1": {
                "bot": "worker-1",
                "scope_globs": ["**"],
                "allowed_patch_globs": [],
                "mode": VERDICT_ONLY,
            }
        }
        with self.assertRaises(ValidationError):
            validate_team_profile(bad)

    def test_legacy_profile_same_bot_worker_and_lens_allowed(self):
        profile = {
            "schema": "bpc.manage/v1",
            "company": {"id": "example-org", "name": "Example Organization"},
            "admin": {
                "name": "Admin",
                "title": "Team Administrator",
                "identity_anchor": "Maintain team configuration.",
            },
            "lead": {
                "name": "Lead",
                "title": "Team Lead",
                "identity_anchor": "Coordinate bounded work.",
            },
            "workers": {
                "worker-1": {
                    "name": "Worker One",
                    "title": "Implementation Worker",
                    "identity_anchor": "Execute assigned work.",
                    "capabilities": ["worker:code"],
                }
            },
            "lenses": {
                "worker-1": {
                    "name": "Worker Lens",
                    "title": "Independent Reviewer",
                    "identity_anchor": "Check claims independently.",
                    "capabilities": ["lens:verdict_only"],
                }
            },
            "blackboard": {
                "primary_group": "example-team",
                "quiet_when_human_away": True,
                "terminal_brief_max_chars": 150,
                "lenses": {
                    "lens-worker": {
                        "bot": "worker-1",
                        "mode": VERDICT_ONLY,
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
        runtime = validate_team_profile(profile)
        self.assertEqual(
            [lens["bot"] for lens in runtime["lenses"]], ["worker-1"]
        )
        self.assertEqual(runtime["lenses"][0]["mode"], VERDICT_ONLY)
        self.assertIn("worker-1", [worker["id"] for worker in runtime["workers"]])
        validate_identity(profile, "worker-1")
        validate_identity(profile, "lens-worker")

    def test_identifiers_reject_whitespace_and_control(self):
        base = make_profile()
        for field, bad_id in (
            ("member", "admin bot"),
            ("member", "admin\tbot"),
            ("member", "admin\x01bot"),
            ("member", "../admin"),
            ("lens", "lens 1"),
            ("lens_bot", "lens/bot"),
        ):
            bad = copy.deepcopy(base)
            if field == "member":
                bad["members"][bad_id] = bad["members"].pop("worker-2")
            elif field == "lens":
                bad["blackboard"]["lenses"][bad_id] = bad["blackboard"]["lenses"].pop("lens-1")
            else:
                bad["blackboard"]["lenses"]["lens-1"]["bot"] = bad_id
            with self.assertRaises(ValidationError, msg=repr(bad_id)):
                validate_team_profile(bad)

    def test_load_team_profile_missing_and_invalid(self):
        missing = Path(self.id()) / "does-not-exist.json"
        with self.assertRaises(ValidationError):
            load_team_profile(missing, required=True)
        self.assertIsNone(load_team_profile(missing, required=False))
        with tempfile.TemporaryDirectory() as td:
            bad = Path(td) / "profile.json"
            bad.write_text("{not json", encoding="utf-8")
            with self.assertRaises(ValidationError):
                load_team_profile(bad, required=False)
            bad.write_text(json.dumps({"schema": "bpc.manage/v1"}), encoding="utf-8")
            with self.assertRaises(ValidationError):
                load_team_profile(bad)
            bad.write_text(
                '{"schema": "bpc.manage/v1", "schema": "bpc.manage/v1"}',
                encoding="utf-8",
            )
            with self.assertRaises(ValidationError):
                load_team_profile(bad)
            spoof = {
                "schema": "bpc.manage/v1",
                "runtime_schema": "codync.blackboard/team-profile-runtime/v1",
                "governance": {"admin": "x"},
                "workers": [],
                "lenses": [],
                "transport": {},
            }
            bad.write_text(json.dumps(spoof), encoding="utf-8")
            with self.assertRaises(ValidationError):
                load_team_profile(bad)
            # The in-memory shortcut exists only for already-normalized views.
            self.assertEqual(validate_team_profile(spoof)["governance"], {"admin": "x"})

    def test_team_profile_schema_with_jsonschema(self):
        try:
            import jsonschema
            from jsonschema import Draft202012Validator
        except ImportError:
            self.skipTest("jsonschema is not installed")
        schema = json.loads(
            (REPO_ROOT / "schemas" / "team-profile.schema.json").read_text(encoding="utf-8")
        )
        Draft202012Validator.check_schema(schema)
        validator = Draft202012Validator(schema)
        example = json.loads(
            (REPO_ROOT / "schemas" / "examples" / "team_profile.example.json").read_text(
                encoding="utf-8"
            )
        )
        validator.validate(example)
        for mutate in (
            lambda p: p["blackboard"]["transport"].__setitem__("allow_brief_in_pair_groups", True),
            lambda p: p["blackboard"]["lenses"]["example-lens-verdict"].__setitem__(
                "allowed_patch_globs", ["src/**"]
            ),
            lambda p: p["blackboard"]["lenses"]["example-lens-direct-patch"].__setitem__(
                "allowed_patch_globs", []
            ),
            lambda p: p["blackboard"]["lenses"]["example-lens-direct-patch"].__setitem__(
                "allowed_patch_globs", ["src/**"]
            ),
            lambda p: p.__setitem__("unknown", 1),
            lambda p: p["members"]["example-worker-code"]["capabilities"].append("python"),
            lambda p: p["members"].__setitem__("Bad Key", copy.deepcopy(p["members"]["example-worker-code"])),
            lambda p: p["blackboard"]["lenses"]["example-lens-verdict"].__setitem__("bot", "a/b"),
            lambda p: p["members"]["example-admin"].__setitem__("governance_role", "owner"),
            lambda p: p["blackboard"]["lenses"].__setitem__("lens 1", copy.deepcopy(p["blackboard"]["lenses"]["example-lens-verdict"])),
            lambda p: p["blackboard"]["lenses"]["example-lens-verdict"].__setitem__("scope_globs", [".."]),
            lambda p: p["blackboard"]["lenses"]["example-lens-verdict"].__setitem__("scope_globs", ["../evil"]),
            lambda p: p["blackboard"]["lenses"]["example-lens-direct-patch"].__setitem__(
                "allowed_patch_globs", ["../evil"]
            ),
            lambda p: p["blackboard"]["lenses"]["example-lens-direct-patch"].__setitem__("rubric_path", "../evil"),
            lambda p: p["blackboard"]["lenses"]["example-lens-direct-patch"].__setitem__("rubric_path", ".."),
            lambda p: p["blackboard"]["lenses"]["example-lens-direct-patch"].__setitem__("rubric_path", "a/../b"),
        ):
            bad = copy.deepcopy(example)
            mutate(bad)
            with self.assertRaises(jsonschema.ValidationError):
                validator.validate(bad)


    def test_schema_lens_limit_matches_runtime(self):
        schema = json.loads(
            (REPO_ROOT / "schemas" / "team-profile.schema.json").read_text(
                encoding="utf-8"
            )
        )
        self.assertEqual(
            schema["$defs"]["blackboard"]["properties"]["lenses"].get(
                "maxProperties"
            ),
            32,
        )
        lenses = [
            {
                "id": f"lens-{idx}",
                "bot": f"lens-{idx}",
                "mode": VERDICT_ONLY,
                "scope_globs": ["**"],
                "allowed_patch_globs": [],
            }
            for idx in range(33)
        ]
        with self.assertRaises(ValidationError):
            validate_team_profile(make_profile(lenses=lenses))


# ---------------------------------------------------------------------- control/handoff/supersede


class TaskControlTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="ab-collab-test-")
        self.tmp = Path(self._tmp.name)
        self.repo = self.tmp / "repo"
        self.base = init_repo(self.repo)
        self.board = Board(self.tmp / "board", clock=fixed_clock)
        self.store = TaskControlStore(self.board)
        self.profile = make_profile()

    def tearDown(self):
        self._tmp.cleanup()

    def create_task(self, task_id, **kwargs):
        return self.board.create_task(make_spec(task_id, self.repo, self.base, **kwargs))

    def test_initialize_and_commander_authorization(self):
        task_id = "task-ctrl"
        self.create_task(task_id)
        self.assertFalse(self.store.exists(task_id))
        control = self.store.initialize(task_id, profile=self.profile)
        self.assertEqual(control["commander_id"], "lead-bot")
        self.assertEqual(control["status"], "ACTIVE")
        self.assertTrue((self.board.task_dir(task_id) / "collab" / "marker.json").is_file())
        self.assertTrue((self.board.task_dir(task_id) / "control.json").is_file())
        self.assertEqual(control["history_seq"], 1)
        # idempotent initialize
        again = self.store.initialize(task_id, profile=self.profile)
        self.assertEqual(again, control)
        with self.assertRaises(AuthorizationError):
            self.store.initialize(task_id, commander_id="admin-bot", profile=self.profile)
        # admin cannot initialize as commander while lead exists
        task2 = "task-ctrl-admin-init"
        self.create_task(task2)
        with self.assertRaises(AuthorizationError):
            self.store.initialize(task2, commander_id="admin-bot", profile=self.profile)
        # profile without lead allows admin as fallback
        no_lead = make_profile(lead=None)
        task3 = "task-ctrl-no-lead"
        self.create_task(task3)
        c3 = self.store.initialize(task3, profile=no_lead)
        self.assertEqual(c3["commander_id"], "admin-bot")
        self.assertEqual(
            self.store.initialize(task3, profile=no_lead)["commander_id"], "admin-bot"
        )
        # explicit commander without profile requires commander id
        task4 = "task-ctrl-noprofile"
        self.create_task(task4)
        with self.assertRaises(ValidationError):
            self.store.initialize(task4)
        c4 = self.store.initialize(task4, commander_id="boss-bot")
        self.assertEqual(c4["commander_id"], "boss-bot")

        # authorize_dispatch checks.
        self.store.authorize_dispatch(task_id, "lead-bot", self.profile)
        with self.assertRaises(AuthorizationError):
            self.store.authorize_dispatch(task_id, "admin-bot", self.profile)
        with self.assertRaises(AuthorizationError):
            self.store.authorize_dispatch(task_id, "worker-1", self.profile)
        with self.assertRaises(AuthorizationError):
            self.store.authorize_dispatch(task_id, "", self.profile)

    def test_board_mutations_require_commander_and_legacy_unchanged(self):
        legacy = "task-legacy"
        self.create_task(legacy)
        state = self.board.dispatch(legacy)
        self.assertEqual(state["state"], "IN_PROGRESS")
        self.assertFalse(self.store.exists(legacy))

        task_id = "task-auth"
        self.create_task(task_id)
        self.store.initialize(task_id, profile=self.profile)
        with self.assertRaises(AuthorizationError):
            self.board.dispatch(task_id)
        with self.assertRaises(AuthorizationError):
            self.board.dispatch(task_id, actor_id="admin-bot")
        dispatched = self.board.dispatch(task_id, actor_id="lead-bot")
        self.assertEqual(dispatched["state"], "IN_PROGRESS")
        artifact = make_artifact(
            task_id,
            1,
            self.repo,
            self.base,
            "dev-auth",
            *make_commit(self.repo, self.base, "dev-auth", {"app.txt": "ok\n"})[:1],
            make_commit(self.repo, self.base, "dev-auth", {"app.txt": "ok\n"})[1],
        )
        # avoid double commit; build artifact properly
        commit, changed = make_commit(self.repo, self.base, "dev-auth-2", {"app.txt": "ok\n"})
        artifact = make_artifact(task_id, 1, self.repo, self.base, "dev-auth-2", commit, changed)
        with self.assertRaises(AuthorizationError):
            self.board.submit_artifact(task_id, artifact, actor_id="admin-bot")
        gate_state = self.board.submit_artifact(task_id, artifact, actor_id="lead-bot")
        self.assertEqual(gate_state["state"], "GATE_CHECKING")
        with self.assertRaises(AuthorizationError):
            GateRunner(self.board).run(task_id)
        gate_state = GateRunner(self.board).run(task_id, actor_id="lead-bot")
        self.assertEqual(gate_state["state"], "VERIFYING")
        control = self.store.get(task_id)
        self.assertEqual(control["board_state"], "VERIFYING")
        self.assertEqual(control["failed_rounds"], 0)
        self.assertEqual(control["max_failed_rounds"], 2)

    def test_handoff_commander_atomic_and_idempotent(self):
        task_id = "task-handoff"
        self.create_task(task_id)
        self.store.initialize(task_id, profile=self.profile)
        with self.assertRaises(AuthorizationError):
            handoff_commander(
                self.board, task_id, "admin-bot", "worker-1", self.profile
            )
        with self.assertRaises(AuthorizationError):
            handoff_commander(
                self.board, task_id, "lead-bot", "worker-1", self.profile
            )
        with self.assertRaises(ValidationError):
            handoff_commander(
                self.board, task_id, "lead-bot", "lead-bot", self.profile
            )
        control = handoff_commander(
            self.board,
            task_id,
            "lead-bot",
            "admin-bot",
            self.profile,
            reason="lead away",
        )
        self.assertEqual(control["commander_id"], "admin-bot")
        self.assertEqual(control["handoffs"][0]["from"], "lead-bot")
        self.assertEqual(control["handoffs"][0]["to"], "admin-bot")
        self.assertEqual(control["read_only_bots"], ["lead-bot"])
        # idempotent repeat same request
        seq = control["history_seq"]
        repeat = self.store.handoff_commander(
            task_id,
            "lead-bot",
            "admin-bot",
            profile=self.profile,
            reason="lead away",
        )
        self.assertEqual(repeat["history_seq"], seq)
        with self.assertRaises(InvalidTransition):
            self.store.handoff_commander(
                task_id,
                "lead-bot",
                "admin-bot",
                profile=self.profile,
                reason="different",
            )
        with self.assertRaises(InvalidTransition):
            self.store.handoff_commander(
                task_id,
                "admin-bot",
                "lead-bot",
                profile=self.profile,
                reason="back",
            )
        # admin now dispatches; old lead cannot mutate
        with self.assertRaises(AuthorizationError):
            self.board.dispatch(task_id, actor_id="lead-bot")
        with self.assertRaises(AuthorizationError):
            self.store.authorize_dispatch(task_id, "lead-bot", self.profile)
        self.store.authorize_dispatch(task_id, "admin-bot", self.profile)
        state = self.board.dispatch(task_id, actor_id="admin-bot")
        self.assertEqual(state["state"], "IN_PROGRESS")

    def test_handoff_from_mismatch_guard_uses_explicit_commander(self):
        task_id = "task-handoff-mismatch"
        self.create_task(task_id)
        self.store.initialize(task_id, commander_id="boss-bot")
        with self.assertRaises(AuthorizationError):
            handoff_commander(
                self.board,
                task_id,
                "lead-bot",
                "admin-bot",
                self.profile,
            )
        control = self.store.get(task_id)
        self.assertEqual(control["commander_id"], "boss-bot")
        self.assertEqual(control["history_seq"], 1)
        self.assertEqual(control["handoffs"], [])

    def test_set_boss_active_permissions_and_history(self):
        task_id = "task-boss"
        self.create_task(task_id)
        self.store.initialize(task_id, profile=self.profile, boss_active=True)
        with self.assertRaises(AuthorizationError):
            self.store.set_boss_active(task_id, False, "worker-1", self.profile)
        updated = self.store.set_boss_active(
            task_id, False, "admin-bot", self.profile
        )
        self.assertFalse(updated["boss_active"])
        self.assertEqual(updated["history_seq"], 2)
        same = self.store.set_boss_active(task_id, False, "lead-bot", self.profile)
        self.assertEqual(same["history_seq"], 2)
        # history chain verifies and includes BOSS_ACTIVE
        lines = [
            json.loads(line)
            for line in (
                self.board.task_dir(task_id) / "control-history.jsonl"
            ).read_text(encoding="utf-8").splitlines()
        ]
        self.assertEqual([line["seq"] for line in lines], [1, 2])
        self.assertEqual(lines[-1]["event"], "BOSS_ACTIVE")
        prev = "0" * 64
        for line in lines:
            body = {k: v for k, v in line.items() if k != "entry_hash"}
            self.assertEqual(line["entry_hash"], sha256_hex(canonical_bytes(body)))
            self.assertEqual(line["prev_hash"], prev)
            prev = line["entry_hash"]

    def test_supersede_fence_links_idempotent_and_conflicts(self):
        old_id, new_id = "task-old", "task-new"
        self.create_task(old_id)
        self.create_task(new_id)
        self.store.initialize(old_id, profile=self.profile)
        seen_lock_names: list[list[str]] = []
        real_acquire = self.board._acquire_locks

        def recording_acquire(names):
            seen_lock_names.append(list(names))
            return real_acquire(names)

        with mock.patch.object(self.board, "_acquire_locks", side_effect=recording_acquire):
            old = self.store.supersede_task(old_id, new_id, profile=self.profile)
        self.assertEqual(seen_lock_names[0], sorted([old_id, new_id]))
        self.assertEqual(old["status"], "CANCELLED")
        self.assertEqual(old["superseded_by"], new_id)
        fence = self.board.cancel_fence(old_id)
        self.assertEqual(fence["reason"], "superseded")
        self.assertEqual(fence["superseded_by"], new_id)
        self.assertTrue(self.board.is_task_cancelled(old_id))
        with self.assertRaises(InvalidTransition):
            self.board.dispatch(old_id, actor_id="lead-bot")
        with self.assertRaises(InvalidTransition):
            self.store.set_boss_active(old_id, False, "admin-bot", self.profile)
        new_control = self.store.get(new_id)
        self.assertEqual(new_control["supersedes"], old_id)
        self.assertEqual(new_control["status"], "ACTIVE")
        # idempotent repeat
        repeat = self.store.supersede_task(old_id, new_id, profile=self.profile)
        self.assertEqual(repeat["status"], "CANCELLED")
        # conflicting supersede differs
        other_id = "task-other"
        self.create_task(other_id)
        with self.assertRaises(InvalidTransition):
            self.store.supersede_task(old_id, other_id, profile=self.profile)
        # supersede requires active old status
        done_like = "task-done-like"
        self.create_task(done_like)
        self.store.initialize(done_like, profile=self.profile)
        self.board.escalate(done_like, "human needed", actor_id="lead-bot")
        with self.assertRaises(InvalidTransition):
            self.store.supersede_task(done_like, new_id, profile=self.profile)
        # admin authorization: lead cannot supersede (admin action)
        t_a, t_b = "task-sup-a", "task-sup-b"
        self.create_task(t_a)
        self.create_task(t_b)
        self.store.initialize(t_a, profile=self.profile)
        with self.assertRaises(AuthorizationError):
            self.store.supersede_task(
                t_a, t_b, profile=self.profile, commander_id="lead-bot"
            )

    def test_multi_task_lock_helper_is_parent_first(self):
        parent_id, child_id = "task-lock-parent", "task-lock-child"
        parent_spec = make_spec(parent_id, self.repo, self.base)
        parent_spec["child_task_ids"] = [child_id]
        self.board.create_task(parent_spec)
        child_spec = make_spec(child_id, self.repo, self.base)
        child_spec["parent_task_id"] = parent_id
        self.board.create_task(child_spec)
        seen: list[list[str]] = []
        real_acquire = self.board._acquire_locks

        def recording_acquire(names):
            seen.append(list(names))
            return real_acquire(names)

        with mock.patch.object(
            self.board, "_acquire_locks", side_effect=recording_acquire
        ):
            with self.board._acquire_tasks_locks([child_id, parent_id]):
                pass
        self.assertTrue(seen)
        self.assertEqual(seen[0][0], parent_id)
        self.assertIn(child_id, seen[0])

    def test_supersede_missing_control_fails_closed(self):
        old_id, new_id = "task-nocontrol-old", "task-nocontrol-new"
        self.create_task(old_id)
        self.create_task(new_id)
        with self.assertRaises(IntegrityError):
            self.store.supersede_task(old_id, new_id)

    def test_missing_or_corrupt_control_fail_closed(self):
        task_id = "task-corrupt"
        self.create_task(task_id)
        self.store.initialize(task_id, profile=self.profile)
        tdir = self.board.task_dir(task_id)
        control_path = tdir / "control.json"
        good = control_path.read_bytes()
        control_path.write_bytes(b"{broken")
        with self.assertRaises(IntegrityError):
            self.store.get(task_id)
        with self.assertRaises(IntegrityError):
            self.board.dispatch(task_id, actor_id="lead-bot")
        control_path.write_bytes(good)
        # corrupt control history fails closed
        hist_path = tdir / "control-history.jsonl"
        good_hist = hist_path.read_bytes()
        hist_path.write_bytes(b"{corrupt\n")
        with self.assertRaises(IntegrityError):
            self.store.get(task_id)
        with self.assertRaises(IntegrityError):
            self.board.dispatch(task_id, actor_id="lead-bot")
        hist_path.write_bytes(good_hist)
        # marker without control
        control_path.unlink()
        with self.assertRaises(IntegrityError):
            self.store.get(task_id)
        with self.assertRaises(IntegrityError):
            self.board.dispatch(task_id, actor_id="lead-bot")
        control_path.write_bytes(good)
        # control without marker
        (tdir / "collab" / "marker.json").unlink()
        with self.assertRaises(IntegrityError):
            self.store.get(task_id)
        with self.assertRaises(IntegrityError):
            self.store.authorize_dispatch(task_id, "lead-bot", self.profile)

    def test_terminal_control_mirror_and_reconcile(self):
        # Normal Board commit mirrors terminal status and notify ack.
        task_id = "task-terminal-ctrl"
        self.create_task(task_id)
        self.store.initialize(task_id, profile=self.profile)
        self.board.dispatch(task_id, actor_id="lead-bot")
        commit, changed = make_commit(self.repo, self.base, "dev-tc", {"app.txt": "ok\n"})
        artifact = make_artifact(task_id, 1, self.repo, self.base, "dev-tc", commit, changed)
        self.board.submit_artifact(task_id, artifact, actor_id="lead-bot")
        gate_state = GateRunner(self.board).run(task_id, actor_id="lead-bot")
        verdict = {
            "schema_version": "1.0.0",
            "verdict_id": "v-verify-tc-1",
            "task_id": task_id,
            "artifact_id": artifact["artifact_id"],
            "attempt_id": gate_state["active_attempt_id"],
            "round": 1,
            "stage": "verify",
            "exit_code": 0,
            "result": "PASS",
            "reason": "ok",
            "produced_by": "independent_subagent",
            "producer_session_id": "sess-tc",
            "created_at": FIXED_TS,
            "checks": [{"id": "c1", "exit_code": 0}],
        }
        done_state = self.board.record_verdict(
            task_id, verdict, actor_id="lead-bot"
        )
        control = self.store.get(task_id)
        self.assertEqual(control["status"], "DONE")
        self.assertEqual(control["terminal_commander_id"], "lead-bot")
        self.assertEqual(
            control["terminal_event_id"], done_state["notification"]["event_id"]
        )
        self.assertFalse(control["terminal_notified"])
        with self.assertRaises(AuthorizationError):
            self.board.mark_notified(
                task_id, control["terminal_event_id"], actor_id="admin-bot"
            )
        with self.assertRaises(AuthorizationError):
            self.store.mark_terminal_notified(
                task_id, control["terminal_event_id"], "admin-bot"
            )
        acked = self.board.mark_notified(
            task_id, control["terminal_event_id"], actor_id="lead-bot"
        )
        control2 = self.store.get(task_id)
        self.assertTrue(control2["terminal_notified"])
        self.assertFalse(acked["notification"]["pending"])

        # Reconcile repairs ACTIVE control after a terminal board state.
        repaired_id = "task-terminal-repair"
        self.create_task(repaired_id)
        self.store.initialize(repaired_id, profile=self.profile)
        with mock.patch(
            "core.task_control.mirror_board_state_locked", return_value=False
        ):
            self.board.dispatch(repaired_id, actor_id="lead-bot")
            commit, changed = make_commit(
                self.repo, self.base, "dev-tr", {"app.txt": "ok\n"}
            )
            artifact = make_artifact(
                repaired_id, 1, self.repo, self.base, "dev-tr", commit, changed
            )
            self.board.submit_artifact(repaired_id, artifact, actor_id="lead-bot")
            gate_state = GateRunner(self.board).run(
                repaired_id, actor_id="lead-bot"
            )
            verdict2 = copy.deepcopy(verdict)
            verdict2["verdict_id"] = "v-verify-tr-1"
            verdict2["task_id"] = repaired_id
            verdict2["artifact_id"] = artifact["artifact_id"]
            verdict2["attempt_id"] = gate_state["active_attempt_id"]
            done2 = self.board.record_verdict(
                repaired_id, verdict2, actor_id="lead-bot"
            )
        # control.json still says ACTIVE because mirror was disabled
        on_disk = json.loads(
            (self.board.task_dir(repaired_id) / "control.json").read_text(
                encoding="utf-8"
            )
        )
        self.assertEqual(on_disk["status"], "ACTIVE")
        repaired = self.store.get(repaired_id)
        self.assertEqual(repaired["status"], "DONE")
        self.assertEqual(
            repaired["terminal_event_id"], done2["notification"]["event_id"]
        )
        self.assertEqual(repaired["terminal_commander_id"], "lead-bot")

        # Pending false mirrors terminal_notified true.
        pending_false = "task-pending-false"
        self.create_task(pending_false)
        self.store.initialize(pending_false, profile=self.profile)
        self.board.escalate(pending_false, "stop", actor_id="lead-bot")
        self.board.mark_notified(
            pending_false,
            self.store.get(pending_false)["terminal_event_id"],
            actor_id="lead-bot",
        )
        on_disk2 = json.loads(
            (self.board.task_dir(pending_false) / "control.json").read_text(
                encoding="utf-8"
            )
        )
        self.assertEqual(on_disk2["status"], "BLOCKED_FOR_HUMAN")
        self.assertTrue(on_disk2["terminal_notified"])
        with self.assertRaises(InvalidTransition):
            self.store.handoff_commander(
                pending_false,
                "lead-bot",
                "admin-bot",
                profile=self.profile,
            )

        # Control terminal while board non-terminal fails closed.
        bad_id = "task-ctrl-terminal-board-active"
        self.create_task(bad_id)
        self.store.initialize(bad_id, profile=self.profile)
        control_path = self.board.task_dir(bad_id) / "control.json"
        control = json.loads(control_path.read_text(encoding="utf-8"))
        control["status"] = "DONE"
        control_path.write_bytes(canonical_bytes(control))
        with self.assertRaises(IntegrityError):
            self.store.get(bad_id)
        with self.assertRaises(IntegrityError):
            self.board.dispatch(bad_id, actor_id="lead-bot")

    def test_control_marker_or_control_task_id_mismatch_fails_closed(self):
        from core.task_control import load_control_optional

        task_a, task_b = "task-id-a", "task-id-b"
        self.create_task(task_a)
        self.create_task(task_b)
        self.store.initialize(task_a, profile=self.profile)
        a_dir = self.board.task_dir(task_a)
        b_dir = self.board.task_dir(task_b)
        shutil.copytree(a_dir / "collab", b_dir / "collab")
        with self.assertRaises(IntegrityError):
            load_control_optional(b_dir)
        with self.assertRaises(IntegrityError):
            self.store.get(task_b)
        with self.assertRaises(IntegrityError):
            self.board.dispatch(task_b, actor_id="lead-bot")

        shutil.rmtree(b_dir / "collab")
        self.store.initialize(task_b, profile=self.profile)
        marker_file = b_dir / "collab" / "marker.json"
        marker = json.loads(marker_file.read_text(encoding="utf-8"))
        marker["task_id"] = task_a
        marker_file.write_bytes(canonical_bytes(marker))
        with self.assertRaises(IntegrityError):
            load_control_optional(b_dir)
        with self.assertRaises(IntegrityError):
            self.board.dispatch(task_b, actor_id="lead-bot")

        marker["task_id"] = task_b
        marker_file.write_bytes(canonical_bytes(marker))
        control_file = b_dir / "control.json"
        control = json.loads(control_file.read_text(encoding="utf-8"))
        control["task_id"] = task_a
        control_file.write_bytes(canonical_bytes(control))
        with self.assertRaises(IntegrityError):
            load_control_optional(b_dir)
        with self.assertRaises(IntegrityError):
            self.store.get(task_b)
        with self.assertRaises(IntegrityError):
            self.board.dispatch(task_b, actor_id="lead-bot")

    def test_control_repairs_history_gaps_and_reconciles_fence(self):
        from core import task_control as tc
        from core.task_control import load_control_optional

        ahead = "task-ctrl-ahead"
        self.create_task(ahead)
        self.store.initialize(ahead, profile=self.profile)
        a_dir = self.board.task_dir(ahead)
        a_hist = a_dir / "control-history.jsonl"
        a_hist.write_bytes(b"")
        repaired = load_control_optional(a_dir, reconcile=True)
        self.assertEqual(repaired["status"], "ACTIVE")
        lines = [
            json.loads(line)
            for line in a_hist.read_text(encoding="utf-8").splitlines()
        ]
        self.assertEqual(len(lines), 1)
        self.assertEqual(lines[0]["event"], "RECOVERED")
        self.assertEqual(lines[0]["seq"], 1)
        self.assertEqual(self.store.get(ahead)["history_seq"], 1)

        legacy = "task-ctrl-history-ahead"
        self.create_task(legacy)
        self.store.initialize(legacy, profile=self.profile)
        l_dir = self.board.task_dir(legacy)
        l_hist = l_dir / "control-history.jsonl"
        first = json.loads(l_hist.read_text(encoding="utf-8").splitlines()[0])
        tc._append_control_history_locked(
            l_dir,
            2,
            first["entry_hash"],
            "LEGACY_RECORD",
            {"k": "v"},
            FIXED_TS,
        )
        loaded_legacy = load_control_optional(l_dir, reconcile=True)
        self.assertEqual(loaded_legacy["history_seq"], 2)
        self.assertEqual(self.store.get(legacy)["history_seq"], 2)

        fenced = "task-ctrl-fence"
        self.create_task(fenced)
        self.store.initialize(fenced, profile=self.profile)
        f_dir = self.board.task_dir(fenced)
        stale = copy.deepcopy(load_control_optional(f_dir))
        self.board._write_cancel_fence_locked(f_dir, "manual", None, FIXED_TS)
        reconciled = self.store._reconcile_locked(
            f_dir, stale, self.board._load_locked(fenced)["state"], FIXED_TS
        )
        self.assertEqual(reconciled["status"], "CANCELLED")
        self.assertEqual(self.store.get(fenced)["status"], "CANCELLED")
        self.assertEqual(
            load_control_optional(f_dir, reconcile=True)["status"], "CANCELLED"
        )
        f_events = [
            json.loads(line)["event"]
            for line in (f_dir / "control-history.jsonl")
            .read_text(encoding="utf-8")
            .splitlines()
        ]
        self.assertIn("RECONCILED", f_events)

        fenced_load = "task-ctrl-fence-load"
        self.create_task(fenced_load)
        self.store.initialize(fenced_load, profile=self.profile)
        fl_dir = self.board.task_dir(fenced_load)
        self.board._write_cancel_fence_locked(fl_dir, "manual", None, FIXED_TS)
        self.assertEqual(
            load_control_optional(fl_dir, reconcile=True)["status"], "CANCELLED"
        )
        self.assertEqual(self.store.get(fenced_load)["status"], "CANCELLED")

    def test_supersede_control_before_history_and_retry_after_crash(self):
        from core import task_control as tc

        old_id, new_id = "task-sup-order-old", "task-sup-order-new"
        self.create_task(old_id)
        self.create_task(new_id)
        self.store.initialize(old_id, profile=self.profile)
        self.store.register_process(old_id, 999999, pgid=999999, start_time=1)
        order: list[tuple[str, object]] = []
        real_fence = self.board._write_cancel_fence_locked

        def fence_spy(task_dir, reason, superseded_by, now_str):
            order.append(("fence", Path(task_dir).name))
            return real_fence(task_dir, reason, superseded_by, now_str)

        def terminate_spy(ref):
            order.append(("terminate", ref.get("pid")))
            return []

        real_append = tc._append_control_history_locked

        def append_spy(task_dir, seq, prev_hash, event, payload, at):
            ctrl = json.loads(
                (Path(task_dir) / "control.json").read_text(encoding="utf-8")
            )
            self.assertEqual(ctrl["history_seq"], seq)
            if event == "SUPERSEDED":
                self.assertEqual(ctrl["status"], "CANCELLED")
                self.assertEqual(ctrl["superseded_by"], new_id)
                existing_events = [
                    json.loads(line)["event"]
                    for line in (Path(task_dir) / "control-history.jsonl")
                    .read_text(encoding="utf-8")
                    .splitlines()
                ]
                self.assertNotIn("SUPERSEDED", existing_events)
                order.append(("history", event))
            return real_append(task_dir, seq, prev_hash, event, payload, at)

        with mock.patch.object(
            self.board, "_write_cancel_fence_locked", side_effect=fence_spy
        ), mock.patch.object(
            tc, "terminate_process_tree", side_effect=terminate_spy
        ), mock.patch.object(
            tc, "_append_control_history_locked", side_effect=append_spy
        ):
            updated = self.store.supersede_task(
                old_id, new_id, profile=self.profile
            )
        self.assertEqual(updated["status"], "CANCELLED")
        self.assertGreaterEqual(len(order), 3)
        self.assertEqual(order[0], ("fence", old_id))
        self.assertEqual(order[1], ("terminate", 999999))
        self.assertEqual(order[2], ("history", "SUPERSEDED"))

        crash_old, crash_new = "task-sup-crash-old", "task-sup-crash-new"
        self.create_task(crash_old)
        self.create_task(crash_new)
        self.store.initialize(crash_old, profile=self.profile)
        real_record = tc._record_control_event_locked

        def fail_new_init(task_dir, control, event, payload, now_str, **kwargs):
            if Path(task_dir).name == crash_new and event == "INITIALIZED":
                raise RuntimeError("simulated crash before new control init")
            return real_record(task_dir, control, event, payload, now_str, **kwargs)

        with mock.patch.object(
            tc, "_record_control_event_locked", side_effect=fail_new_init
        ):
            with self.assertRaises(RuntimeError):
                self.store.supersede_task(
                    crash_old, crash_new, profile=self.profile
                )
        self.assertEqual(self.store.get(crash_old)["status"], "CANCELLED")
        self.store.supersede_task(crash_old, crash_new, profile=self.profile)
        new_control = self.store.get(crash_new)
        self.assertEqual(new_control["status"], "ACTIVE")
        self.assertEqual(new_control["supersedes"], crash_old)

        linked_old, linked_new = "task-sup-link-old", "task-sup-link-new"
        self.create_task(linked_old)
        self.create_task(linked_new)
        self.store.initialize(linked_old, profile=self.profile)
        self.store.initialize(linked_new, profile=self.profile)

        def fail_link(task_dir, control, event, payload, now_str, **kwargs):
            if Path(task_dir).name == linked_new and event == "SUPERSEDE_LINK":
                raise RuntimeError("simulated crash before new link")
            return real_record(task_dir, control, event, payload, now_str, **kwargs)

        with mock.patch.object(
            tc, "_record_control_event_locked", side_effect=fail_link
        ):
            with self.assertRaises(RuntimeError):
                self.store.supersede_task(
                    linked_old, linked_new, profile=self.profile
                )
        self.assertEqual(self.store.get(linked_old)["status"], "CANCELLED")
        self.assertIsNone(self.store.get(linked_new)["supersedes"])
        self.store.supersede_task(linked_old, linked_new, profile=self.profile)
        self.assertEqual(self.store.get(linked_new)["supersedes"], linked_old)

    def test_create_task_parent_fence_blocks_child_creation(self):
        parent_id, child_id = "task-parent-fence", "task-parent-fence-child"
        parent_spec = make_spec(parent_id, self.repo, self.base)
        parent_spec["child_task_ids"] = [child_id]
        self.board.create_task(parent_spec)
        self.board._write_cancel_fence_locked(
            self.board.task_dir(parent_id), "manual", None, FIXED_TS
        )
        child_spec = make_spec(child_id, self.repo, self.base)
        child_spec["parent_task_id"] = parent_id
        with self.assertRaises(InvalidTransition):
            self.board.create_task(child_spec)
        self.assertFalse(self.board.task_dir(child_id).exists())

    def test_parent_reconcile_requires_actor_and_get_task_skips_commit(self):
        parent_id, child_id = "task-parent-auth", "task-parent-auth-child"
        parent_spec = make_spec(parent_id, self.repo, self.base)
        parent_spec["child_task_ids"] = [child_id]
        self.board.create_task(parent_spec)
        child_spec = make_spec(child_id, self.repo, self.base)
        child_spec["parent_task_id"] = parent_id
        self.board.create_task(child_spec)
        self.store.initialize(parent_id, profile=self.profile)
        self.store.initialize(child_id, profile=self.profile)
        self.board.dispatch(parent_id, actor_id="lead-bot")
        with mock.patch.object(self.board, "reconcile_parent", return_value=None):
            self.board.escalate(child_id, "child stopped", actor_id="lead-bot")
        self.assertEqual(
            self.board.get_task(child_id)["state"], "BLOCKED_FOR_HUMAN"
        )
        before_history = len(self.board.get_history(parent_id))
        read = self.board.get_task(parent_id)
        self.assertNotEqual(read["state"], "BLOCKED_FOR_HUMAN")
        self.assertEqual(len(self.board.get_history(parent_id)), before_history)
        with self.assertRaises(AuthorizationError):
            self.board.reconcile_parent(child_id)
        with self.assertRaises(AuthorizationError):
            self.board.reconcile_parent(child_id, actor_id="admin-bot")
        reconciled = self.board.reconcile_parent(child_id, actor_id="lead-bot")
        self.assertEqual(reconciled["state"], "BLOCKED_FOR_HUMAN")
        self.assertIn("child", reconciled["blocked_reason"])

    def test_commit_mirror_failure_rolls_back_task_files(self):
        task_id = "task-commit-rollback"
        self.create_task(task_id)
        self.store.initialize(task_id, profile=self.profile)
        tdir = self.board.task_dir(task_id)
        names = [
            "history.jsonl",
            "state.json",
            "spec.json",
            "control.json",
            "control-history.jsonl",
        ]
        before = {name: (tdir / name).read_bytes() for name in names}
        with mock.patch(
            "core.task_control.mirror_board_state_locked",
            side_effect=RuntimeError("mirror boom"),
        ):
            with self.assertRaises(RuntimeError):
                self.board.dispatch(task_id, actor_id="lead-bot")
        for name in names:
            self.assertEqual(
                (tdir / name).read_bytes(), before[name], name
            )
        self.assertEqual(self.board.get_task(task_id)["state"], "SPEC_READY")
        self.assertEqual(self.store.get(task_id)["status"], "ACTIVE")


    def test_terminal_notify_command_tracked_with_control_store(self):
        task_id = "task-terminal-notify-cli"
        self.create_task(task_id)
        self.store.initialize(task_id, profile=self.profile)
        self.board.escalate(task_id, "stop", actor_id="lead-bot")
        counter = self.tmp / "terminal_notify.txt"
        script = self.tmp / "terminal_notify.py"
        script.write_text(
            "import sys\n"
            "sys.stdin.read()\n"
            f"open({str(counter)!r}, 'a', encoding='utf-8').write('call\\n')\n",
            encoding="utf-8",
        )
        adapter = CLIAdapter(
            notify_cmd=[sys.executable, str(script)],
            outbox_path=self.tmp / "terminal-outbox.jsonl",
            process_tracker=self.store,
            timeout=30,
        )
        state = self.board.get_task(task_id)
        adapter.notify_human(
            state["notification"]["event_id"], task_id, state, "brief"
        )
        self.assertEqual(counter.read_text(encoding="utf-8").splitlines(), ["call"])
        control = self.store.get(task_id)
        self.assertEqual(control["status"], "BLOCKED_FOR_HUMAN")
        self.assertEqual(control["active_processes"], [])


    def test_multi_task_lock_order_is_parent_first_lexicographic(self):
        parent_id = "task-order-parent"
        child_a = "task-order-child-a"
        child_z = "task-order-child-z"
        parent_spec = make_spec(parent_id, self.repo, self.base)
        parent_spec["child_task_ids"] = [child_z, child_a]
        self.board.create_task(parent_spec)
        for child_id in (child_a, child_z):
            spec = make_spec(child_id, self.repo, self.base)
            spec["parent_task_id"] = parent_id
            self.board.create_task(spec)
        self.assertEqual(
            self.board._ordered_task_lock_targets(
                [parent_id, child_a, child_z]
            ),
            [parent_id, child_a, child_z],
        )
        self.assertEqual(
            self.board._ordered_task_lock_targets([parent_id, child_a]),
            [parent_id, child_a, child_z],
        )
        self.assertEqual(
            self.board._ordered_task_lock_targets([child_a, child_z]),
            [child_a, child_z],
        )

    def test_concurrent_parent_child_lock_orders_do_not_deadlock(self):
        parent_id = "task-conc-parent"
        child_a = "task-conc-child-a"
        child_z = "task-conc-child-z"
        parent_spec = make_spec(parent_id, self.repo, self.base)
        parent_spec["child_task_ids"] = [child_z, child_a]
        self.board.create_task(parent_spec)
        for child_id in (child_a, child_z):
            spec = make_spec(child_id, self.repo, self.base)
            spec["parent_task_id"] = parent_id
            self.board.create_task(spec)
        board2 = Board(self.board.root, clock=fixed_clock, lock_timeout=1.0)
        real_acquire_one = board2._acquire_one_lock
        t2_has_a = threading.Event()

        @contextmanager
        def hooked(lock_name):
            with real_acquire_one(lock_name):
                if (
                    threading.current_thread().name == "lock-t2"
                    and lock_name == child_a
                ):
                    t2_has_a.set()
                    time.sleep(0.2)
                yield

        errors: list[Exception] = []

        def acquire_t2():
            try:
                with board2._acquire_tasks_locks([child_a, child_z]):
                    pass
            except Exception as exc:
                errors.append(exc)

        def acquire_t1():
            try:
                with board2._acquire_tasks_locks([parent_id, child_a]):
                    pass
            except Exception as exc:
                errors.append(exc)

        with mock.patch.object(
            board2, "_acquire_one_lock", side_effect=hooked
        ):
            t2 = threading.Thread(target=acquire_t2, name="lock-t2")
            t2.start()
            self.assertTrue(t2_has_a.wait(2))
            t1 = threading.Thread(target=acquire_t1, name="lock-t1")
            t1.start()
            t1.join(4)
            t2.join(4)
            self.assertFalse(t1.is_alive())
            self.assertFalse(t2.is_alive())
        self.assertEqual(errors, [])

    def test_board_read_paths_do_not_mutate_or_kill_control(self):
        task_id = "task-read-pure"
        self.create_task(task_id, commands=[{"id": "ok", "command": "true"}])
        self.store.initialize(task_id, profile=self.profile)
        self.board.dispatch(task_id, actor_id="lead-bot")
        commit, changed = make_commit(
            self.repo, self.base, "dev-read-pure", {"app.txt": "ok\n"}
        )
        artifact = make_artifact(
            task_id, 1, self.repo, self.base, "dev-read-pure", commit, changed
        )
        self.board.submit_artifact(task_id, artifact, actor_id="lead-bot")
        gate_state = GateRunner(self.board).run(task_id, actor_id="lead-bot")
        self.assertEqual(gate_state["state"], "VERIFYING")
        self.store.register_process(task_id, 999999, pgid=999999, start_time=1)
        tdir = self.board.task_dir(task_id)
        self.board._write_cancel_fence_locked(tdir, "manual", None, FIXED_TS)
        names = [
            "control.json",
            "control-history.jsonl",
            "history.jsonl",
            "state.json",
            "spec.json",
            "cancelled.json",
        ]
        before = {name: (tdir / name).read_bytes() for name in names}
        with mock.patch("core.task_control.terminate_process_tree") as kill:
            self.assertEqual(self.board.get_task(task_id)["state"], "VERIFYING")
            self.assertEqual(self.board.get_spec(task_id)["task_id"], task_id)
            self.assertTrue(self.board.get_history(task_id))
            got_artifact = self.board.get_artifact(task_id, artifact["artifact_id"])
            self.assertEqual(got_artifact["artifact_id"], artifact["artifact_id"])
            got_verdict = self.board.get_verdict(
                task_id, gate_state["last_verdict_id"]
            )
            self.assertEqual(got_verdict["exit_code"], 0)
            listed = self.board.list_tasks()
            self.assertIn(task_id, [item["task_id"] for item in listed])
            kill.assert_not_called()
        for name, data in before.items():
            self.assertEqual((tdir / name).read_bytes(), data, name)
        with mock.patch("core.task_control.terminate_process_tree") as kill:
            reconciled = self.store.get(task_id)
        kill.assert_called_once()
        self.assertEqual(kill.call_args.args[0]["pid"], 999999)
        self.assertEqual(reconciled["status"], "CANCELLED")
        self.assertEqual(reconciled["active_processes"], [])

    def test_orphan_control_history_fails_closed_on_load_and_supersede(self):
        from core import task_control as tc
        from core.task_control import load_control_optional

        task_id = "task-orphan-history"
        self.create_task(task_id)
        tdir = self.board.task_dir(task_id)
        hist_path = tdir / "control-history.jsonl"
        tc._append_control_history_locked(
            tdir, 1, tc.ZERO_HASH, "STRAY", {}, FIXED_TS
        )
        before = hist_path.read_bytes()
        with self.assertRaises(IntegrityError):
            load_control_optional(tdir)
        with self.assertRaises(IntegrityError):
            self.store.initialize(task_id, profile=self.profile)
        with self.assertRaises(IntegrityError):
            self.board.get_task(task_id)
        self.assertEqual(hist_path.read_bytes(), before)
        self.assertFalse((tdir / "collab" / "marker.json").exists())
        self.assertFalse((tdir / "control.json").exists())
        self.assertFalse((tdir / "cancelled.json").exists())

        old_id, new_id = "task-orphan-old", "task-orphan-new"
        self.create_task(old_id)
        self.create_task(new_id)
        self.store.initialize(old_id, profile=self.profile)
        new_dir = self.board.task_dir(new_id)
        new_hist = new_dir / "control-history.jsonl"
        tc._append_control_history_locked(
            new_dir, 1, tc.ZERO_HASH, "STRAY", {}, FIXED_TS
        )
        new_before = new_hist.read_bytes()
        with self.assertRaises(IntegrityError):
            self.store.supersede_task(old_id, new_id, profile=self.profile)
        self.assertEqual(new_hist.read_bytes(), new_before)
        self.assertFalse((new_dir / "collab" / "marker.json").exists())
        self.assertFalse((new_dir / "control.json").exists())
        old_control = load_control_optional(self.board.task_dir(old_id))
        self.assertEqual(old_control["status"], "ACTIVE")
        self.assertIsNone(self.board.cancel_fence(old_id))

    def test_supersede_cancelled_branch_rejects_conflicting_fences(self):
        from core import task_control as tc
        from core.task_control import load_control_optional

        old_id, new_id, other_id = (
            "task-sup-conflict-old",
            "task-sup-conflict-new",
            "task-sup-conflict-other",
        )
        for task_id in (old_id, new_id, other_id):
            self.create_task(task_id)
        self.store.initialize(old_id, profile=self.profile)
        tdir = self.board.task_dir(old_id)
        control = copy.deepcopy(load_control_optional(tdir))
        control["status"] = "CANCELLED"
        control["superseded_by"] = new_id
        tc._record_control_event_locked(
            tdir, control, "MANUAL_CANCEL", {}, FIXED_TS
        )
        self.board._write_cancel_fence_locked(tdir, "manual", None, FIXED_TS)
        with self.assertRaises(InvalidTransition):
            self.store.supersede_task(old_id, new_id, profile=self.profile)

        old2, new2, other2 = (
            "task-sup-next-old",
            "task-sup-next-new",
            "task-sup-next-other",
        )
        for task_id in (old2, new2, other2):
            self.create_task(task_id)
        self.store.initialize(old2, profile=self.profile)
        tdir2 = self.board.task_dir(old2)
        control2 = copy.deepcopy(load_control_optional(tdir2))
        control2["status"] = "CANCELLED"
        control2["superseded_by"] = new2
        tc._record_control_event_locked(
            tdir2, control2, "MANUAL_CANCEL", {}, FIXED_TS
        )
        self.board._write_cancel_fence_locked(
            tdir2, "superseded", other2, FIXED_TS
        )
        with self.assertRaises(InvalidTransition):
            self.store.supersede_task(old2, new2, profile=self.profile)

    def test_terminal_notify_falls_back_to_current_commander(self):
        task_id = "task-terminal-fallback"
        self.create_task(task_id)
        self.store.initialize(task_id, profile=self.profile)
        state = self.board.escalate(task_id, "stop", actor_id="lead-bot")
        event_id = state["notification"]["event_id"]
        control_path = self.board.task_dir(task_id) / "control.json"
        control = json.loads(control_path.read_text(encoding="utf-8"))
        self.assertEqual(control["status"], "BLOCKED_FOR_HUMAN")
        control["terminal_commander_id"] = None
        control_path.write_bytes(canonical_bytes(control))
        with self.assertRaises(AuthorizationError):
            self.board.mark_notified(task_id, event_id, actor_id="admin-bot")
        acked = self.board.mark_notified(task_id, event_id, actor_id="lead-bot")
        self.assertFalse(acked["notification"]["pending"])
        final = self.store.get(task_id)
        self.assertEqual(final["terminal_commander_id"], "lead-bot")
        self.assertTrue(final["terminal_notified"])

    def test_cancel_task_authorized_idempotent_and_conflict_safe(self):
        task_id = "task-cancel-api"
        self.create_task(task_id)
        self.store.initialize(task_id, profile=self.profile)
        self.store.register_process(task_id, 999999, pgid=999999, start_time=1)
        with mock.patch("core.task_control.terminate_process_tree") as kill:
            canceled = self.store.cancel_task(task_id, profile=self.profile)
        kill.assert_called_once()
        self.assertEqual(kill.call_args.args[0]["pid"], 999999)
        self.assertEqual(canceled["status"], "CANCELLED")
        self.assertEqual(canceled["active_processes"], [])
        fence = self.board.cancel_fence(task_id)
        self.assertEqual(fence["reason"], "cancelled")
        self.assertIsNone(fence["superseded_by"])
        self.assertTrue(self.board.is_task_cancelled(task_id))
        hist_path = self.board.task_dir(task_id) / "control-history.jsonl"
        hist_before = hist_path.read_bytes()
        events = [
            json.loads(line)["event"]
            for line in hist_before.decode("utf-8").splitlines()
        ]
        self.assertEqual(events[-1], "CANCELLED")
        with mock.patch("core.task_control.terminate_process_tree") as kill2:
            repeated = self.store.cancel_task(task_id, profile=self.profile)
        kill2.assert_not_called()
        self.assertEqual(repeated["status"], "CANCELLED")
        self.assertEqual(hist_path.read_bytes(), hist_before)

        task2 = "task-cancel-unauthorized"
        self.create_task(task2)
        self.store.initialize(task2, profile=self.profile)
        with self.assertRaises(AuthorizationError):
            self.store.cancel_task(
                task2,
                profile=self.profile,
                commander_id="lead-bot",
            )
        self.assertIsNone(self.board.cancel_fence(task2))
        self.assertEqual(self.store.get(task2)["status"], "ACTIVE")
        canceled2 = cancel_task(self.board, task2, profile=self.profile)
        self.assertEqual(canceled2["status"], "CANCELLED")

        task3 = "task-cancel-conflict"
        self.create_task(task3)
        self.store.initialize(task3, profile=self.profile)
        self.board._write_cancel_fence_locked(
            self.board.task_dir(task3), "other", None, FIXED_TS
        )
        with self.assertRaises(InvalidTransition):
            self.store.cancel_task(task3, profile=self.profile)
        self.assertEqual(self.store.get(task3)["status"], "CANCELLED")

    def test_cancel_task_fence_crash_retry_kills_tracked_process(self):
        task_id = "task-cancel-crash"
        self.create_task(task_id)
        self.store.initialize(task_id, profile=self.profile)
        self.store.register_process(task_id, 999999, pgid=999999, start_time=1)
        tdir = self.board.task_dir(task_id)
        self.board._write_cancel_fence_locked(
            tdir, "cancelled", None, FIXED_TS
        )
        with mock.patch("core.task_control.terminate_process_tree") as kill:
            canceled = self.store.cancel_task(task_id, profile=self.profile)
        kill.assert_called_once()
        self.assertEqual(kill.call_args.args[0]["pid"], 999999)
        self.assertEqual(canceled["status"], "CANCELLED")
        self.assertEqual(canceled["active_processes"], [])

@unittest.skipIf(os.name != "posix", "POSIX process tree tests")
class ProcessTreeTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="ab-proc-test-")
        self.tmp = Path(self._tmp.name)
        self.repo = self.tmp / "repo"
        self.base = init_repo(self.repo)
        self.board = Board(self.tmp / "board", clock=fixed_clock)
        self.store = TaskControlStore(self.board)
        self.profile = make_profile()
        self._procs: list[subprocess.Popen] = []

    def tearDown(self):
        for proc in self._procs:
            try:
                proc.kill()
            except Exception:
                pass
            try:
                proc.wait(timeout=1)
            except Exception:
                pass
        self._tmp.cleanup()

    def spawn_sleeper(self, *, token: str, shell: str | None = None) -> subprocess.Popen:
        env = os.environ.copy()
        env["AGENT_BLACKBOARD_PROCESS_TOKEN"] = token
        if shell is not None:
            proc = subprocess.Popen(
                ["/bin/sh", "-c", shell],
                env=env,
                start_new_session=True,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
        else:
            proc = subprocess.Popen(
                [sys.executable, "-c", "import time; time.sleep(60)"],
                env=env,
                start_new_session=True,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
        self._procs.append(proc)
        return proc

    def test_process_start_time_parses_odd_comm(self):
        proc = subprocess.Popen(
            [
                sys.executable,
                "-c",
                "import ctypes, time; "
                "ctypes.CDLL(None).prctl(15, b'a b) c', 0, 0, 0); "
                "time.sleep(60)",
            ],
            start_new_session=True,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        self._procs.append(proc)
        deadline = time.monotonic() + 2
        start = None
        while time.monotonic() < deadline:
            start = process_start_time(proc.pid)
            if start is not None:
                break
            time.sleep(0.02)
        self.assertIsInstance(start, int)
        raw = Path(f"/proc/{proc.pid}/stat").read_text(encoding="utf-8")
        rest = raw[raw.rfind(")") + 2 :].split()
        self.assertEqual(start, int(rest[19]))

    def test_terminate_token_identified_and_leader_exited_group(self):
        token = "tok-" + os.urandom(8).hex()
        # Shell leader with a background child sharing session/process group/token.
        proc = self.spawn_sleeper(
            token=token, shell="sleep 60 & echo $!; wait"
        )
        # Read child pid from shell stdout? We redirected stdout to devnull; use
        # process group scanning instead.
        deadline = time.monotonic() + 3
        pgid = os.getpgid(proc.pid)
        members: list[int] = []
        while time.monotonic() < deadline:
            members = process_group_members(pgid)
            if len(members) >= 2:
                break
            time.sleep(0.05)
        self.assertGreaterEqual(len(members), 2)
        self.assertIn(proc.pid, proc_pids_with_env_token(token))
        start = process_start_time(proc.pid)
        ref = {
            "pid": proc.pid,
            "pgid": pgid,
            "start_time": start,
            "token": token,
            "leader_exited": False,
        }
        self.assertTrue(process_ref_alive(ref))
        # Kill leader externally, leaving the child alive in the same group.
        os.kill(proc.pid, 9)
        proc.wait(timeout=3)
        time.sleep(0.1)
        surviving = [
            pid for pid in process_group_members(pgid) if pid != proc.pid
        ]
        self.assertTrue(surviving)
        self.assertIn(surviving[0], proc_pids_with_env_token(token))
        # Leader exited: group scan/token must find and kill remaining children.
        terminate_process_tree(ref, grace=0.3)
        deadline = time.monotonic() + 3
        while time.monotonic() < deadline:
            remaining = [
                pid for pid in process_group_members(pgid) if pid != os.getpid()
            ]
            if not remaining:
                break
            time.sleep(0.05)
        self.assertEqual(
            [pid for pid in process_group_members(pgid) if pid != os.getpid()], []
        )
        self.assertFalse(process_ref_alive(ref))

    def test_stale_identity_safety_does_not_signal_reused_pid(self):
        # Stale ref claiming self's pid but a different start time: must not
        # signal our own process or its group.
        stale_self = {
            "pid": os.getpid(),
            "pgid": os.getpgid(0),
            "start_time": 1,
            "token": None,
            "leader_exited": False,
        }
        self.assertFalse(process_ref_alive(stale_self))
        self.assertEqual(terminate_process_tree(stale_self, grace=0.05), [])
        # Unrelated live process with wrong recorded start time must survive.
        token = "tok-other-" + os.urandom(4).hex()
        proc = self.spawn_sleeper(token=token)
        actual = process_start_time(proc.pid)
        stale = {
            "pid": proc.pid,
            "pgid": os.getpgid(proc.pid),
            "start_time": (actual or 0) - 1,
            "token": None,
            "leader_exited": False,
        }
        self.assertFalse(process_ref_alive(stale))
        self.assertEqual(terminate_process_tree(stale, grace=0.05), [])
        time.sleep(0.1)
        self.assertIsNone(proc.poll())
        # A matching ref does get terminated.
        live = {
            "pid": proc.pid,
            "pgid": os.getpgid(proc.pid),
            "start_time": actual,
            "token": token,
            "leader_exited": False,
        }
        self.assertTrue(process_ref_alive(live))
        terminate_process_tree(live, grace=0.3)
        deadline = time.monotonic() + 3
        while time.monotonic() < deadline and proc.poll() is None:
            time.sleep(0.05)
        self.assertIsNotNone(proc.poll())

    def test_dead_leader_reused_pgid_does_not_signal_unrelated_group(self):
        old_token = "tok-dead-" + os.urandom(4).hex()
        unrelated = self.spawn_sleeper(
            token="tok-unrelated-" + os.urandom(4).hex()
        )
        dead = subprocess.Popen(
            [sys.executable, "-c", "pass"],
            env=os.environ.copy(),
            start_new_session=True,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        dead.wait(timeout=3)
        deadline = time.monotonic() + 2
        while time.monotonic() < deadline:
            if process_start_time(unrelated.pid) is not None:
                break
            time.sleep(0.02)
        ref = {
            "pid": dead.pid,
            "pgid": os.getpgid(unrelated.pid),
            "start_time": 1,
            "token": old_token,
            "leader_exited": True,
        }
        self.assertEqual(terminate_process_tree(ref, grace=0.05), [])
        self.assertIsNone(unrelated.poll())

    def test_terminate_ref_with_wrong_pgid_skips_killpg(self):
        leader_token = "tok-leader-" + os.urandom(4).hex()
        other_token = "tok-other-" + os.urandom(4).hex()
        leader = self.spawn_sleeper(token=leader_token)
        unrelated = self.spawn_sleeper(token=other_token)
        deadline = time.monotonic() + 2
        while time.monotonic() < deadline:
            if (
                process_start_time(leader.pid) is not None
                and process_start_time(unrelated.pid) is not None
            ):
                break
            time.sleep(0.02)
        start = process_start_time(leader.pid)
        self.assertIsNotNone(start)
        wrong_pgid = os.getpgid(unrelated.pid)
        self.assertNotEqual(os.getpgid(leader.pid), wrong_pgid)
        ref = {
            "pid": leader.pid,
            "pgid": wrong_pgid,
            "start_time": start,
            "token": leader_token,
            "leader_exited": False,
        }
        terminate_process_tree(ref, grace=0.3)
        deadline = time.monotonic() + 3
        while time.monotonic() < deadline and leader.poll() is None:
            time.sleep(0.05)
        self.assertIsNotNone(leader.poll())
        time.sleep(0.1)
        self.assertIsNone(unrelated.poll())

    def test_fence_only_crash_supersede_retry_kills_tracked_process(self):
        old_id, new_id = "task-fence-proc-old", "task-fence-proc-new"
        self.board.create_task(make_spec(old_id, self.repo, self.base))
        self.board.create_task(make_spec(new_id, self.repo, self.base))
        self.store.initialize(old_id, profile=self.profile)
        token = "tok-" + os.urandom(8).hex()
        proc = self.spawn_sleeper(token=token, shell="sleep 60 & wait")
        deadline = time.monotonic() + 3
        pgid = os.getpgid(proc.pid)
        while time.monotonic() < deadline and len(process_group_members(pgid)) < 2:
            time.sleep(0.05)
        self.assertGreaterEqual(len(process_group_members(pgid)), 2)
        start = process_start_time(proc.pid)
        self.assertIsNotNone(start)
        self.store.register_process(
            old_id, proc.pid, pgid=pgid, start_time=start, token=token
        )
        # Simulate crash after fence write but before kill/control update.
        old_dir = self.board.task_dir(old_id)
        self.board._write_cancel_fence_locked(
            old_dir, "superseded", new_id, FIXED_TS
        )
        raw = json.loads(
            (old_dir / "control.json").read_text(encoding="utf-8")
        )
        self.assertEqual(raw["status"], "ACTIVE")
        self.assertTrue(process_group_members(pgid))
        self.store.supersede_task(old_id, new_id, profile=self.profile)
        deadline = time.monotonic() + 3
        while time.monotonic() < deadline:
            if not process_group_members(pgid):
                break
            time.sleep(0.05)
        self.assertEqual(process_group_members(pgid), [])
        old_control = self.store.get(old_id)
        self.assertEqual(old_control["status"], "CANCELLED")
        self.assertEqual(old_control["active_processes"], [])
        self.assertEqual(self.store.get(new_id)["supersedes"], old_id)
        repeat = self.store.supersede_task(old_id, new_id, profile=self.profile)
        self.assertEqual(repeat["status"], "CANCELLED")
        self.assertEqual(repeat["active_processes"], [])

    def test_reconcile_locked_fence_kills_tracked_process(self):
        from core.task_control import load_control_optional

        task_id = "task-fence-reconcile-proc"
        self.board.create_task(make_spec(task_id, self.repo, self.base))
        self.store.initialize(task_id, profile=self.profile)
        token = "tok-" + os.urandom(8).hex()
        proc = self.spawn_sleeper(token=token, shell="sleep 60 & wait")
        deadline = time.monotonic() + 3
        pgid = os.getpgid(proc.pid)
        while time.monotonic() < deadline and len(process_group_members(pgid)) < 2:
            time.sleep(0.05)
        self.assertGreaterEqual(len(process_group_members(pgid)), 2)
        start = process_start_time(proc.pid)
        self.store.register_process(
            task_id, proc.pid, pgid=pgid, start_time=start, token=token
        )
        tdir = self.board.task_dir(task_id)
        stale = copy.deepcopy(load_control_optional(tdir))
        board_state = self.board._load_locked(task_id)["state"]
        self.board._write_cancel_fence_locked(tdir, "manual", None, FIXED_TS)
        reconciled = self.store._reconcile_locked(
            tdir, stale, board_state, FIXED_TS
        )
        self.assertEqual(reconciled["status"], "CANCELLED")
        self.assertEqual(reconciled["active_processes"], [])
        deadline = time.monotonic() + 3
        while time.monotonic() < deadline:
            if not process_group_members(pgid):
                break
            time.sleep(0.05)
        self.assertEqual(process_group_members(pgid), [])

    def test_supersede_retry_cancelled_control_kills_tracked_process(self):
        from core import task_control as tc
        from core.task_control import load_control_optional

        old_id, new_id = "task-sup-cancel-proc-old", "task-sup-cancel-proc-new"
        self.board.create_task(make_spec(old_id, self.repo, self.base))
        self.board.create_task(make_spec(new_id, self.repo, self.base))
        self.store.initialize(old_id, profile=self.profile)
        self.store.register_process(old_id, 999999, pgid=999999, start_time=1)
        tdir = self.board.task_dir(old_id)
        control = copy.deepcopy(load_control_optional(tdir))
        control["status"] = "CANCELLED"
        control["superseded_by"] = new_id
        tc._record_control_event_locked(
            tdir, control, "MANUAL_CANCEL", {}, FIXED_TS
        )
        with mock.patch.object(tc, "terminate_process_tree") as kill:
            self.store.supersede_task(old_id, new_id, profile=self.profile)
        self.assertEqual(kill.call_count, 1)
        self.assertEqual(kill.call_args.args[0]["pid"], 999999)
        old_control = self.store.get(old_id)
        self.assertEqual(old_control["status"], "CANCELLED")
        self.assertEqual(old_control["active_processes"], [])

    def test_register_unregister_and_supersede_kills_processes(self):
        task_id, new_id = "task-proc", "task-proc-new"
        self.board.create_task(make_spec(task_id, self.repo, self.base))
        self.board.create_task(make_spec(new_id, self.repo, self.base))
        self.store.initialize(task_id, profile=self.profile)
        token = "tok-" + os.urandom(8).hex()
        proc = self.spawn_sleeper(token=token, shell="sleep 60 & wait")
        deadline = time.monotonic() + 3
        pgid = os.getpgid(proc.pid)
        while time.monotonic() < deadline and len(process_group_members(pgid)) < 2:
            time.sleep(0.05)
        start = process_start_time(proc.pid)
        self.store.register_process(
            task_id,
            proc.pid,
            pgid=pgid,
            start_time=start,
            token=token,
        )
        # Supersede writes fence, kills tracked process trees, cancels old, links new.
        old = self.store.supersede_task(task_id, new_id, profile=self.profile)
        self.assertEqual(old["status"], "CANCELLED")
        self.assertTrue(self.board.is_task_cancelled(task_id))
        deadline = time.monotonic() + 3
        while time.monotonic() < deadline:
            if not process_group_members(pgid):
                break
            time.sleep(0.05)
        self.assertEqual(process_group_members(pgid), [])
        self.assertIsNotNone(proc.poll() or True)
        new_control = self.store.get(new_id)
        self.assertEqual(new_control["supersedes"], task_id)

    def test_unregister_keeps_ref_when_group_members_live(self):
        task_id = "task-unregister"
        self.board.create_task(make_spec(task_id, self.repo, self.base))
        self.store.initialize(task_id, profile=self.profile)
        token = "tok-" + os.urandom(8).hex()
        proc = self.spawn_sleeper(token=token, shell="sleep 60 & wait")
        pgid = os.getpgid(proc.pid)
        deadline = time.monotonic() + 3
        while time.monotonic() < deadline and len(process_group_members(pgid)) < 2:
            time.sleep(0.05)
        start = process_start_time(proc.pid)
        self.store.register_process(
            task_id, proc.pid, pgid=pgid, start_time=start, token=token
        )
        os.kill(proc.pid, 9)
        proc.wait(timeout=3)
        time.sleep(0.1)
        updated = self.store.unregister_process(task_id, proc.pid)
        refs = updated["active_processes"]
        self.assertEqual(len(refs), 1)
        self.assertTrue(refs[0]["leader_exited"])
        terminate_process_tree(refs[0], grace=0.3)
        updated2 = self.store.unregister_process(task_id, proc.pid)
        self.assertEqual(updated2["active_processes"], [])


# ---------------------------------------------------------------------- patch utilities


class PatchUtilityTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="ab-patch-test-")
        self.tmp = Path(self._tmp.name)
        self.repo = self.tmp / "repo"
        self.base = init_repo(self.repo)

    def tearDown(self):
        self._tmp.cleanup()

    def test_derive_patch_paths_and_reject_bad_patches(self):
        commit, _ = make_commit(
            self.repo,
            self.base,
            "dev-patch-paths",
            {"src/new.txt": "new\n"},
            delete=["base.txt"],
            rename=[("allowed/move.txt", "allowed/renamed.txt")],
        )
        diff = run_git(
            self.repo, "diff", "--no-color", self.base, commit
        ).stdout.decode("utf-8")
        paths = derive_patch_paths(diff)
        self.assertIn("base.txt", paths)
        self.assertIn("src/new.txt", paths)
        self.assertIn("allowed/move.txt", paths)
        self.assertIn("allowed/renamed.txt", paths)
        self.assertNotIn("src/keep.txt", paths)
        # All returned paths are valid repo paths.
        for path in paths:
            self.assertNotIn("..", path.split("/"))
        clean = make_patch_text(
            self.repo, self.base, {"src/fix.txt": "fixed\n"}, "clean"
        )
        self.assertEqual(derive_patch_paths(clean), ["src/fix.txt"])
        for bad in (
            "",
            "hello world\n",
            "diff --git a/src/x b/src/x\nindex 1..2 100644\nGIT binary patch\nabc\n",
            "diff --git a/src/x b/src/x\nnew file mode 120000\n--- /dev/null\n+++ b/src/x\n@@ -0,0 +1 @@\n+target\n",
            "diff --git a/src/x b/src/x\nnew file mode 160000\n--- /dev/null\n+++ b/src/x\n@@ -0,0 +1 @@\n+abc\n",
            "diff --git a/.git/config b/.git/config\n--- a/.git/config\n+++ b/.git/config\n@@ -1 +1 @@\n-a\n+b\n",
            "diff --git a/.agent-blackboard/tasks/x b/.agent-blackboard/tasks/x\n--- a/.agent-blackboard/tasks/x\n+++ b/.agent-blackboard/tasks/x\n@@ -1 +1 @@\n-a\n+b\n",
            "diff --git a/../evil b/../evil\n--- a/../evil\n+++ b/../evil\n@@ -1 +1 @@\n-a\n+b\n",
        ):
            with self.assertRaises(ValidationError, msg=repr(bad[:60])):
                derive_patch_paths(bad)

    def test_validate_patch_allowed_frozen_and_boundaries(self):
        patch = make_patch_text(
            self.repo, self.base, {"src/fix.txt": "fixed\n"}, "allow"
        )
        ok = validate_patch(
            patch, allowed_patch_globs=["src/**"], frozen_globs=["frozen/**"]
        )
        self.assertEqual(ok["errors"], [])
        self.assertEqual(ok["paths"], ["src/fix.txt"])
        not_allowed = validate_patch(
            patch, allowed_patch_globs=["docs/**"], frozen_globs=[]
        )
        self.assertTrue(not_allowed["errors"])
        frozen_patch = make_patch_text(
            self.repo, self.base, {"frozen/source.txt": "changed\n"}, "frozen"
        )
        frozen = validate_patch(
            frozen_patch,
            allowed_patch_globs=["**"],
            frozen_globs=["frozen/**"],
        )
        self.assertTrue(frozen["errors"])
        self.assertIn("frozen", frozen["errors"][0])
        rename_patch = make_patch_text(
            self.repo,
            self.base,
            {},
            "rename-boundary",
            rename=[("allowed/move.txt", "src/moved.txt")],
        )
        boundary = validate_patch(
            rename_patch, allowed_patch_globs=["src/**"], frozen_globs=[]
        )
        self.assertTrue(boundary["errors"])
        self.assertTrue(any("allowed/move.txt" in e for e in boundary["errors"]))
        invalid = validate_patch(
            "not a patch", allowed_patch_globs=["**"], frozen_globs=[]
        )
        self.assertTrue(invalid["errors"])

    def test_apply_patch_sequence_success_identity_and_cleanup(self):
        patch1 = make_patch_text(
            self.repo, self.base, {"src/fix.txt": "fixed\n"}, "seq1"
        )
        patch2 = make_patch_text(
            self.repo, self.base, {"src/second.txt": "two\n"}, "seq2"
        )
        wt = self.tmp / "wt-success"
        branch = "collab-patch-test-success"
        result = apply_patch_sequence(
            self.repo,
            self.base,
            [patch1, patch2],
            branch=branch,
            worktree_path=wt,
            actor="lead-bot",
        )
        self.assertNotEqual(result["commit_sha"], self.base)
        self.assertEqual(result["branch"], branch)
        paths = sorted(entry["path"] for entry in result["changed_files"])
        self.assertEqual(paths, ["src/fix.txt", "src/second.txt"])
        self.assertFalse(wt.exists())
        show = run_git(
            self.repo, "show", "-s", "--format=%an|%ae|%cn|%ce", result["commit_sha"]
        )
        self.assertEqual(
            show.stdout.decode().strip(),
            "agent-blackboard|agent-blackboard@example.invalid|"
            "agent-blackboard|agent-blackboard@example.invalid",
        )
        ref = run_git(
            self.repo, "show-ref", "--verify", f"refs/heads/{branch}"
        )
        self.assertEqual(ref.returncode, 0)
        diff_names = run_git(
            self.repo,
            "diff",
            "--name-only",
            self.base,
            result["commit_sha"],
        ).stdout.decode().splitlines()
        self.assertEqual(sorted(diff_names), ["src/fix.txt", "src/second.txt"])

    def test_apply_patch_sequence_rollback_and_conflict(self):
        patch1 = make_patch_text(
            self.repo, self.base, {"src/fix.txt": "fixed\n"}, "rb1"
        )
        patch_conflict = make_patch_text(
            self.repo, self.base, {"src/fix.txt": "different\n"}, "rb2"
        )
        wt = self.tmp / "wt-fail"
        branch = "collab-patch-test-fail"
        with self.assertRaises(PatchApplyError) as ctx:
            apply_patch_sequence(
                self.repo,
                self.base,
                [patch1, patch_conflict],
                branch=branch,
                worktree_path=wt,
            )
        self.assertEqual(ctx.exception.stage, "check")
        self.assertEqual(ctx.exception.patch_index, 1)
        self.assertFalse(wt.exists())
        probe = run_git(self.repo, "show-ref", "--verify", f"refs/heads/{branch}", check=False)
        self.assertNotEqual(probe.returncode, 0)
        worktrees = run_git(self.repo, "worktree", "list", "--porcelain").stdout.decode()
        self.assertNotIn("wt-fail", worktrees)
        # Read-only bad patch fails parse stage cleanly.
        with self.assertRaises(PatchApplyError):
            apply_patch_sequence(
                self.repo,
                self.base,
                [p for p in [patch1, "not a patch"]],
                branch="collab-patch-test-bad",
                worktree_path=self.tmp / "wt-bad",
            )
        self.assertFalse((self.tmp / "wt-bad").exists())

    def test_apply_patch_sequence_validates_branch_and_unicode_errors(self):
        from core import lenses as lenses_mod

        patch = make_patch_text(
            self.repo, self.base, {"src/branch.txt": "ok\n"}, "branch-check"
        )
        bad_branches = (
            "",
            "-bad",
            "../evil",
            "bad..name",
            "bad name",
            "bad~name",
            "a/.hidden",
            "bad.lock",
        )
        for idx, branch in enumerate(bad_branches):
            wt = self.tmp / f"wt-bad-branch-{idx}"
            with self.assertRaises(ValidationError, msg=repr(branch)) as ctx:
                apply_patch_sequence(
                    self.repo,
                    self.base,
                    [patch],
                    branch=branch,
                    worktree_path=wt,
                )
            self.assertNotIsInstance(ctx.exception, PatchApplyError)
            self.assertFalse(wt.exists())

        with self.assertRaises(PatchApplyError):
            lenses_mod._parse_numstat_z(b"\xff\t1\tsrc/x\0")
        with mock.patch("core.lenses.subprocess.run") as fake_run:
            fake_run.return_value = subprocess.CompletedProcess(
                [], 0, stdout=b"\xff\t1\tsrc/x\0", stderr=b""
            )
            result = validate_patch(
                "diff --git a/src/x b/src/x\n--- a/src/x\n+++ b/src/x\n@@ -1 +1 @@\n-a\n+b\n",
                allowed_patch_globs=["**"],
                frozen_globs=[],
            )
            self.assertTrue(result["errors"])

        wt = self.tmp / "wt-unicode"
        surrogate = "bad" + chr(0xD800)
        with self.assertRaises(PatchApplyError) as ctx:
            apply_patch_sequence(
                self.repo,
                self.base,
                [surrogate],
                branch="collab-patch-unicode",
                worktree_path=wt,
            )
        self.assertEqual(ctx.exception.stage, "validate")
        self.assertFalse(wt.exists())

    def test_merge_patch_back_ff_only_clean_gc_and_cli(self):
        patch = make_patch_text(
            self.repo, self.base, {"src/fix.txt": "fixed\n"}, "merge"
        )
        branch = "collab-patch-test-merge"
        result = apply_patch_sequence(
            self.repo,
            self.base,
            [patch],
            branch=branch,
            worktree_path=self.tmp / "wt-merge",
        )
        # Dirty target worktree rejects without moving HEAD.
        (self.repo / "dirty.txt").write_text("dirty\n", encoding="utf-8")
        with self.assertRaises(PatchMergeError) as ctx:
            merge_patch_back(
                self.repo,
                branch,
                target_branch="main",
                commit_sha=result["commit_sha"],
            )
        self.assertEqual(ctx.exception.stage, "validate")
        self.assertEqual(
            run_git(self.repo, "rev-parse", "HEAD").stdout.decode().strip(),
            self.base,
        )
        (self.repo / "dirty.txt").unlink()

        # Explicit API is ff-only, verifies commit_sha, and never resets.
        with self.assertRaises(PatchMergeError):
            merge_patch_back(
                self.repo,
                branch,
                target_branch="main",
                commit_sha=self.base,
            )
        merged = merge_patch_back(
            self.repo,
            branch,
            target_branch="main",
            commit_sha=result["commit_sha"],
        )
        self.assertFalse(merged["already_merged"])
        self.assertEqual(merged["merged_commit"], result["commit_sha"])
        self.assertEqual(
            run_git(self.repo, "rev-parse", "HEAD").stdout.decode().strip(),
            result["commit_sha"],
        )
        self.assertEqual(
            (self.repo / "src" / "fix.txt").read_text(encoding="utf-8"), "fixed\n"
        )
        again = merge_patch_back(
            self.repo, branch, target_branch="main", commit_sha=result["commit_sha"]
        )
        self.assertTrue(again["already_merged"])

        # GC deletes merged patch branches, keeps unmerged ones, honours dry-run.
        patch2 = make_patch_text(
            self.repo, result["commit_sha"], {"src/other.txt": "other\n"}, "gc"
        )
        unmerged_branch = "collab-patch-test-unmerged"
        apply_patch_sequence(
            self.repo,
            result["commit_sha"],
            [patch2],
            branch=unmerged_branch,
            worktree_path=self.tmp / "wt-gc-unmerged",
        )
        dry = gc_patch_branches(self.repo, target_branch="main", dry_run=True)
        self.assertEqual(dry["deleted"], [])
        self.assertTrue(any(item["branch"] == branch for item in dry["kept"]))
        gc = gc_patch_branches(self.repo, target_branch="main")
        self.assertIn(branch, gc["deleted"])
        self.assertNotIn(unmerged_branch, gc["deleted"])
        self.assertTrue(any(item["branch"] == unmerged_branch for item in gc["kept"]))
        probe = run_git(
            self.repo, "show-ref", "--verify", f"refs/heads/{branch}", check=False
        )
        self.assertNotEqual(probe.returncode, 0)
        cli = subprocess.run(
            [
                sys.executable,
                str(ROOT / "core" / "patch_maintenance.py"),
                "gc-branches",
                "--repo",
                str(self.repo),
                "--target-branch",
                "main",
                "--dry-run",
            ],
            capture_output=True,
            text=True,
            encoding="utf-8",
        )
        self.assertEqual(cli.returncode, 0, cli.stderr)
        self.assertIn(unmerged_branch, cli.stdout)
        bad_cli = subprocess.run(
            [
                sys.executable,
                str(ROOT / "core" / "patch_maintenance.py"),
                "merge-back",
                "--repo",
                str(self.repo),
                "--branch",
                "../bad",
                "--target-branch",
                "main",
            ],
            capture_output=True,
            text=True,
            encoding="utf-8",
        )
        self.assertEqual(bad_cli.returncode, 1)
        self.assertIn("patch_maintenance: error:", bad_cli.stderr)
        self.assertNotIn("Traceback", bad_cli.stderr)

    def test_merge_patch_back_rejects_non_fast_forward(self):
        patch = make_patch_text(
            self.repo, self.base, {"src/fix.txt": "fixed\n"}, "nonff"
        )
        branch = "collab-patch-test-nonff"
        result = apply_patch_sequence(
            self.repo,
            self.base,
            [patch],
            branch=branch,
            worktree_path=self.tmp / "wt-nonff",
        )
        # Advance main independently so the patch branch is not a descendant.
        (self.repo / "main-only.txt").write_text("main\n", encoding="utf-8")
        run_git(self.repo, "add", "main-only.txt")
        run_git(self.repo, "commit", "-qm", "main advance")
        main_head = run_git(self.repo, "rev-parse", "HEAD").stdout.decode().strip()
        with self.assertRaises(PatchMergeError):
            merge_patch_back(
                self.repo,
                branch,
                target_branch="main",
                commit_sha=result["commit_sha"],
            )
        self.assertEqual(
            run_git(self.repo, "rev-parse", "HEAD").stdout.decode().strip(), main_head
        )
        self.assertFalse((self.repo / "src" / "fix.txt").exists())

    def test_patch_ident_helpers(self):
        board = Board(self.tmp / "board2", clock=fixed_clock)
        ident = patch_ident(board.root, self.repo, "task-ident")
        self.assertEqual(len(ident), 16)
        self.assertEqual(
            ident, sha256_hex(f"{board.root.resolve()}|{self.repo.resolve()}|task-ident")[:16]
        )
        self.assertEqual(patch_branch(ident, 2), f"collab-patch-{ident}-r002")
        self.assertEqual(
            patch_worktree_path(ident, 2).name, "r002"
        )
        self.assertEqual(
            revised_artifact_id(ident, 2), f"art-{ident[:12]}-r002-patch"
        )


# ---------------------------------------------------------------------- lens runner


class LensRunnerTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="ab-lens-test-")
        self.tmp = Path(self._tmp.name)
        self.repo = self.tmp / "repo"
        self.base = init_repo(self.repo)
        self.board = Board(self.tmp / "board", clock=fixed_clock)

    def tearDown(self):
        self._tmp.cleanup()

    def prepare_verifying(self, task_id="task-lens", *, commands=None, frozen=None):
        self.board.create_task(
            make_spec(task_id, self.repo, self.base, commands=commands, frozen=frozen)
        )
        self.board.dispatch(task_id)
        commit, changed = make_commit(
            self.repo, self.base, f"dev-{task_id}", {"app.txt": "ok\n"}
        )
        artifact = make_artifact(
            task_id, 1, self.repo, self.base, f"dev-{task_id}", commit, changed
        )
        self.board.submit_artifact(task_id, artifact)
        state = GateRunner(self.board).run(task_id)
        self.assertEqual(state["state"], "VERIFYING")
        spec = self.board.get_spec(task_id)
        return state, spec, artifact

    def test_lens_parallel_sandbox_isolation_and_determinism(self):
        state, spec, artifact = self.prepare_verifying()
        lenses = [
            {
                "id": "lens-1",
                "bot": "lens-1",
                "mode": VERDICT_ONLY,
                "scope_globs": ["**"],
                "allowed_patch_globs": [],
            },
            {
                "id": "lens-2",
                "bot": "lens-2",
                "mode": VERDICT_ONLY,
                "scope_globs": ["src/**"],
                "allowed_patch_globs": [],
            },
        ]

        def lens_cb(ctx):
            time.sleep(0.15)
            return make_lens_output(ctx["state"]["lens"]["role_id"])

        adapter = CollabAdapter(lens=lens_cb)
        runner = LensRunner(self.board, adapter, max_workers=2)
        bundle = runner.run(
            "task-lens", state, spec, artifact, lenses
        )
        self.assertGreaterEqual(adapter.max_active, 2)
        self.assertEqual(
            [entry["role_id"] for entry in bundle["lenses"]],
            ["lens-1", "lens-2"],
        )
        self.assertEqual(bundle["status"], "PASS")
        self.assertEqual(bundle["artifact_id"], artifact["artifact_id"])
        self.assertEqual(bundle["commit_sha"], artifact["workspace"]["commit_sha"])
        self.assertEqual(
            bundle["snapshot_sha256"],
            sha256_hex(
                run_git(
                    self.repo,
                    "archive",
                    "--format=tar",
                    artifact["workspace"]["commit_sha"],
                ).stdout
            ),
        )
        self.assertEqual(len(adapter.lens_observations), 2)
        obs = next(
            item for item in adapter.lens_observations if item["lens"]["role_id"] == "lens-1"
        )
        self.assertTrue(obs["exists"])
        self.assertFalse(obs["git_any"])
        self.assertEqual(obs["board_files"], [])
        self.assertEqual(obs["spec"]["task_id"], "task-lens")
        self.assertIn("app.txt", obs["diff"])
        self.assertEqual(obs["lens"]["role_id"], "lens-1")
        self.assertEqual(obs["lens"]["mode"], VERDICT_ONLY)
        self.assertEqual(obs["state"]["lens"]["role_id"], "lens-1")
        self.assertTrue(obs["state"]["producer_session_id"])
        self.assertNotIn("summary", obs["artifact"])
        self.assertEqual(obs["spec_mode"] & 0o222, 0)
        self.assertEqual(obs["lens_mode"] & 0o222, 0)
        self.assertEqual(obs["diff_mode"] & 0o222, 0)

        # Validate bundle and reuse: second run must not rerun lenses.
        validate_review_bundle(bundle, task_dir=self.board.task_dir("task-lens"))
        wrong_task = copy.deepcopy(bundle)
        wrong_task["task_id"] = "task-other"
        with self.assertRaises(ValidationError):
            validate_review_bundle(
                wrong_task, task_dir=self.board.task_dir("task-lens")
            )
        wrong_round = copy.deepcopy(bundle)
        wrong_round["round"] = 2
        with self.assertRaises(ValidationError):
            validate_review_bundle(
                wrong_round,
                task_dir=self.board.task_dir("task-lens"),
                expected_round=1,
            )
        calls_before = len(adapter.calls)
        bundle2 = runner.run("task-lens", state, spec, artifact, lenses)
        self.assertEqual(len(adapter.calls), calls_before)
        self.assertEqual(bundle2["lenses"], bundle["lenses"])
        self.assertEqual(bundle2["defects"], bundle["defects"])
        loaded = load_review_bundle(self.board.task_dir("task-lens"), 1)
        self.assertEqual(loaded["snapshot_sha256"], bundle["snapshot_sha256"])

    def test_lens_payload_and_lens_json_include_direct_patch_globs_union(self):
        state, spec, artifact = self.prepare_verifying("task-lens-direct-union")
        lenses = [
            {
                "id": "lens-verdict",
                "bot": "lens-verdict",
                "mode": VERDICT_ONLY,
                "scope_globs": ["**"],
                "allowed_patch_globs": [],
            },
            {
                "id": "lens-doc",
                "bot": "lens-doc",
                "mode": DIRECT_PATCH,
                "scope_globs": ["docs/**"],
                "allowed_patch_globs": ["docs/**"],
            },
            {
                "id": "lens-readme",
                "bot": "lens-readme",
                "mode": DIRECT_PATCH,
                "scope_globs": ["**"],
                "allowed_patch_globs": ["README.md"],
            },
        ]
        adapter = CollabAdapter(
            lens=lambda ctx: make_lens_output(ctx["state"]["lens"]["role_id"])
        )
        LensRunner(self.board, adapter, max_workers=3).run(
            "task-lens-direct-union", state, spec, artifact, lenses
        )
        self.assertEqual(len(adapter.lens_observations), 3)
        for obs in adapter.lens_observations:
            self.assertEqual(
                obs["lens"]["direct_patch_globs"], ["docs/**", "README.md"]
            )
            self.assertEqual(
                obs["state"]["lens"]["direct_patch_globs"], ["docs/**", "README.md"]
            )
            self.assertEqual(
                obs["state"]["lens"]["direct_patch_globs"],
                obs["lens"]["direct_patch_globs"],
            )

    def test_lens_direct_patch_output_and_invalid_outputs(self):
        state, spec, artifact = self.prepare_verifying()
        patch = make_patch_text(
            self.repo,
            artifact["workspace"]["commit_sha"],
            {"docs/fix.txt": "fixed\n"},
            "lensdirect",
        )
        lenses = [
            {
                "id": "lens-1",
                "bot": "lens-1",
                "mode": DIRECT_PATCH,
                "scope_globs": ["docs/**"],
                "allowed_patch_globs": ["docs/**"],
            }
        ]

        def lens_cb(ctx):
            return make_lens_output(
                ctx["state"]["lens"]["role_id"], patch_diff=patch
            )

        adapter = CollabAdapter(lens=lens_cb)
        bundle = LensRunner(self.board, adapter, max_workers=1).run(
            "task-lens", state, spec, artifact, lenses
        )
        self.assertEqual(bundle["status"], "PASS")
        entry = bundle["lenses"][0]
        self.assertEqual(entry["mode"], DIRECT_PATCH)
        self.assertIsNotNone(entry["patch"])
        self.assertTrue(entry["patch"]["path"].startswith("patches/round-001/"))
        self.assertIn(entry["patch"]["path"], bundle["applied_patches"])

        # Malformed outputs become synthetic undecidable outputs.
        bad_cases = [
            lambda role_id: {"role_id": role_id},
            lambda role_id: make_lens_output("wrong-role"),
            lambda role_id: make_lens_output(
                role_id, patch_diff="diff --git a/x b/x\n"
            ),
            lambda role_id: make_lens_output(role_id, exit_code=3),
            lambda role_id: {**make_lens_output(role_id), "extra": 1},
        ]
        for idx, bad in enumerate(bad_cases):
            task_id = f"task-lens-bad-{idx}"
            state2, spec2, artifact2 = self.prepare_verifying(task_id)
            lens_cfg = [
                {
                    "id": "lens-bad",
                    "bot": "lens-bad",
                    "mode": VERDICT_ONLY,
                    "scope_globs": ["**"],
                    "allowed_patch_globs": [],
                }
            ]
            adapter2 = CollabAdapter(lens=lambda ctx, b=bad: b("lens-bad"))
            bundle2 = LensRunner(self.board, adapter2).run(
                task_id, state2, spec2, artifact2, lens_cfg
            )
            self.assertEqual(bundle2["status"], "UNDECIDABLE")
            self.assertEqual(bundle2["lenses"][0]["exit_code"], 2)
            self.assertEqual(bundle2["defects"][0]["rule_id"], "lens-invalid-output")
            self.assertEqual(bundle2["lenses"][0]["session_id"], "lens-lens-bad")

        # Lens exception -> lens-error synthetic output.
        task_exc = "task-lens-exc"
        state3, spec3, artifact3 = self.prepare_verifying(task_exc)
        adapter3 = CollabAdapter(lens=lambda ctx: (_ for _ in ()).throw(RuntimeError("boom")))
        bundle3 = LensRunner(self.board, adapter3).run(
            task_exc,
            state3,
            spec3,
            artifact3,
            [
                {
                    "id": "lens-x",
                    "bot": "lens-x",
                    "mode": VERDICT_ONLY,
                    "scope_globs": ["**"],
                    "allowed_patch_globs": [],
                }
            ],
        )
        self.assertEqual(bundle3["status"], "UNDECIDABLE")
        self.assertEqual(bundle3["defects"][0]["rule_id"], "lens-error")
        self.assertEqual(bundle3["defects"][0]["session_id"] if "session_id" in bundle3["defects"][0] else "x", "x")

    def test_lens_self_review_session_bot_and_bundle_validation(self):
        # Runtime self-review: lens session id equal to producer session id.
        task_id = "task-lens-self-session"
        state, spec, artifact = self.prepare_verifying(task_id)
        producer_session = "prod-session-1"
        lenses = [
            {
                "id": "lens-1",
                "bot": "lens-1",
                "mode": VERDICT_ONLY,
                "scope_globs": ["**"],
                "allowed_patch_globs": [],
            }
        ]

        def same_session(ctx):
            return make_lens_output(
                ctx["state"]["lens"]["role_id"], session_id=producer_session
            )

        bundle = LensRunner(
            self.board, CollabAdapter(lens=same_session), max_workers=1
        ).run(
            task_id,
            state,
            spec,
            artifact,
            lenses,
            producer_session_id=producer_session,
        )
        self.assertEqual(bundle["status"], "UNDECIDABLE")
        self.assertEqual(bundle["lenses"][0]["exit_code"], 2)
        self.assertEqual(bundle["defects"][0]["rule_id"], "lens-self-review")
        self.assertNotEqual(bundle["lenses"][0]["session_id"], producer_session)
        tampered = copy.deepcopy(bundle)
        tampered["lenses"][0]["session_id"] = tampered["producer_session_id"]
        with self.assertRaises(ValidationError):
            validate_review_bundle(
                tampered, task_dir=self.board.task_dir(task_id)
            )

        # Runtime self-review: lens bot equal to the artifact producer.
        task_bot = "task-lens-self-bot"
        state2, spec2, artifact2 = self.prepare_verifying(task_bot)
        self.assertEqual(artifact2["producer"], "fake-dev")
        lens_self_bot = [
            {
                "id": "lens-1",
                "bot": "fake-dev",
                "mode": VERDICT_ONLY,
                "scope_globs": ["**"],
                "allowed_patch_globs": [],
            }
        ]
        bundle2 = LensRunner(
            self.board, CollabAdapter(), max_workers=1
        ).run(task_bot, state2, spec2, artifact2, lens_self_bot)
        self.assertEqual(bundle2["status"], "UNDECIDABLE")
        self.assertEqual(bundle2["lenses"][0]["exit_code"], 2)
        self.assertEqual(bundle2["defects"][0]["rule_id"], "lens-self-review")

        # Synthetic self-review session must never collide with producer_session_id.
        task_synth = "task-lens-synth"
        state3, spec3, artifact3 = self.prepare_verifying(task_synth)
        role_id = "lens-synth"
        colliding_id = f"lens-{role_id}"
        adapter3 = CollabAdapter(
            lens=lambda ctx: make_lens_output(
                role_id, session_id=colliding_id
            )
        )
        bundle3 = LensRunner(self.board, adapter3, max_workers=1).run(
            task_synth,
            state3,
            spec3,
            artifact3,
            [
                {
                    "id": role_id,
                    "bot": "lens-1",
                    "mode": VERDICT_ONLY,
                    "scope_globs": ["**"],
                    "allowed_patch_globs": [],
                }
            ],
            producer_session_id=colliding_id,
        )
        self.assertEqual(bundle3["status"], "UNDECIDABLE")
        self.assertEqual(bundle3["defects"][0]["rule_id"], "lens-self-review")
        self.assertNotEqual(
            bundle3["lenses"][0]["session_id"], bundle3["producer_session_id"]
        )

    def test_lens_cached_output_reapplies_self_review_guards(self):
        # Cached output with the producer session is converted to synthetic
        # self-review without spawning the lens adapter again.
        task_id = "task-lens-cached-session"
        state, spec, artifact = self.prepare_verifying(task_id)
        lenses = [
            {
                "id": "lens-1",
                "bot": "lens-1",
                "mode": VERDICT_ONLY,
                "scope_globs": ["**"],
                "allowed_patch_globs": [],
            }
        ]
        reviews_dir = self.board.task_dir(task_id) / "reviews" / "round-001"
        reviews_dir.mkdir(parents=True)
        atomic_write_bytes(
            reviews_dir / "lens-1.json",
            canonical_bytes(make_lens_output("lens-1", session_id="prod-cached")),
        )

        def forbidden(ctx):
            raise AssertionError("lens adapter must not run for cached output")

        bundle = LensRunner(
            self.board, CollabAdapter(lens=forbidden), max_workers=1
        ).run(
            task_id,
            state,
            spec,
            artifact,
            lenses,
            producer_session_id="prod-cached",
        )
        self.assertEqual(bundle["status"], "UNDECIDABLE")
        self.assertEqual(bundle["defects"][0]["rule_id"], "lens-self-review")
        self.assertNotEqual(bundle["lenses"][0]["session_id"], "prod-cached")

        # Cached output from a lens bot equal to the artifact producer is also
        # converted to synthetic self-review.
        task_bot = "task-lens-cached-bot"
        state2, spec2, artifact2 = self.prepare_verifying(task_bot)
        reviews_dir2 = self.board.task_dir(task_bot) / "reviews" / "round-001"
        reviews_dir2.mkdir(parents=True)
        atomic_write_bytes(
            reviews_dir2 / "lens-1.json",
            canonical_bytes(make_lens_output("lens-1", session_id="other-session")),
        )
        bundle2 = LensRunner(
            self.board, CollabAdapter(lens=forbidden), max_workers=1
        ).run(
            task_bot,
            state2,
            spec2,
            artifact2,
            [
                {
                    "id": "lens-1",
                    "bot": "fake-dev",
                    "mode": VERDICT_ONLY,
                    "scope_globs": ["**"],
                    "allowed_patch_globs": [],
                }
            ],
        )
        self.assertEqual(bundle2["status"], "UNDECIDABLE")
        self.assertEqual(bundle2["defects"][0]["rule_id"], "lens-self-review")

    def test_lens_bundle_exit2_precedence_over_exit1(self):
        task_id = "task-lens-mixed"
        state, spec, artifact = self.prepare_verifying(task_id)
        lenses = [
            {
                "id": "lens-1",
                "bot": "lens-1",
                "mode": VERDICT_ONLY,
                "scope_globs": ["**"],
                "allowed_patch_globs": [],
            },
            {
                "id": "lens-2",
                "bot": "lens-2",
                "mode": VERDICT_ONLY,
                "scope_globs": ["**"],
                "allowed_patch_globs": [],
            },
        ]

        def lens_cb(ctx):
            role_id = ctx["state"]["lens"]["role_id"]
            exit_code = 1 if role_id == "lens-1" else 2
            return make_lens_output(
                role_id,
                exit_code=exit_code,
                defects=[make_defect(summary=f"{role_id} exit {exit_code}")],
            )

        adapter = CollabAdapter(lens=lens_cb)
        bundle = LensRunner(self.board, adapter, max_workers=1).run(
            task_id, state, spec, artifact, lenses
        )
        self.assertEqual(bundle["status"], "UNDECIDABLE")
        self.assertEqual(
            [entry["exit_code"] for entry in bundle["lenses"]], [1, 2]
        )
        bad = copy.deepcopy(bundle)
        bad["status"] = "BLOCK"
        with self.assertRaises(ValidationError):
            validate_review_bundle(bad, task_dir=self.board.task_dir(task_id))

    def test_lens_runner_round_dir_escape_fails_closed_before_mkdir(self):
        state, spec, artifact = self.prepare_verifying("task-lens-escape")
        adapter = CollabAdapter()
        runner = LensRunner(self.board, adapter)
        lenses = validate_team_profile(make_profile())["lenses"]
        escaped = self.board.root / "tasks" / "outside"
        with self.assertRaises(ValidationError):
            runner.run(
                "task-lens-escape",
                state,
                spec,
                artifact,
                lenses,
                round_dir="../outside",
            )
        self.assertFalse(escaped.exists())
        abs_outside = self.tmp / "abs-outside"
        with self.assertRaises(ValidationError):
            runner.run(
                "task-lens-escape",
                state,
                spec,
                artifact,
                lenses,
                round_dir=abs_outside,
            )
        self.assertFalse(abs_outside.exists())
        self.assertEqual(adapter.calls, [])

    def test_validate_helpers_reject_unknown_and_bad_shapes(self):
        lens = {
            "id": "lens-1",
            "bot": "lens-1",
            "mode": VERDICT_ONLY,
            "scope_globs": ["**"],
            "allowed_patch_globs": [],
        }
        validate_role_lens(lens)
        for bad in (
            {**lens, "extra": 1},
            {**lens, "scope_globs": []},
            {**lens, "mode": "OTHER"},
            {**lens, "allowed_patch_globs": ["src/**"]},
            {**lens, "id": "../lens"},
            {**lens, "bot": "a/b"},
            {**lens, "id": ".."},
            {**lens, "id": "lens 1"},
            {**lens, "id": "lens	1"},
            {**lens, "id": "lens"},
            {**lens, "bot": "lens 1"},
            {**lens, "bot": "lens"},
        ):
            with self.assertRaises(ValidationError):
                validate_role_lens(bad)
        direct_patch_lens = {
            **lens,
            "mode": DIRECT_PATCH,
            "allowed_patch_globs": ["src/**"],
        }
        with self.assertRaises(ValidationError):
            validate_role_lens(direct_patch_lens)
        validate_role_lens(
            {**direct_patch_lens, "allowed_patch_globs": ["README.md", "docs/**"]}
        )
        defect = make_defect()
        validate_defect(defect)
        for bad in (
            {**defect, "file": "../x"},
            {**defect, "line": 0},
            {**defect, "line": True},
            {**defect, "rule_id": ""},
            {**defect, "summary": ""},
            {**defect, "repro_cmd": 1},
            {**defect, "extra": 1},
        ):
            with self.assertRaises(ValidationError):
                validate_defect(bad)
        output = make_lens_output("lens-1")
        validate_lens_output(output, lens=lens)
        for bad in (
            {**output, "role_id": "lens-2"},
            {**output, "role_id": "../evil"},
            {**output, "role_id": "lens 1"},
            {**output, "exit_code": True},
            {**output, "patch_diff": "diff"},
            {**output, "session_id": ""},
            {**output, "extra": 1},
        ):
            with self.assertRaises(ValidationError):
                validate_lens_output(bad, lens=lens)


# ---------------------------------------------------------------------- high-speed runner


class HighSpeedRunnerTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="ab-hs-test-")
        self.tmp = Path(self._tmp.name)
        self.repo = self.tmp / "repo"
        self.base = init_repo(self.repo)
        self.board = Board(self.tmp / "board", clock=fixed_clock)
        self.store = TaskControlStore(self.board)

    def tearDown(self):
        self._tmp.cleanup()

    def create_task(
        self,
        task_id,
        *,
        commands=None,
        frozen=None,
        max_failed_rounds=None,
        gate_git_metadata=None,
    ):
        return self.board.create_task(
            make_spec(
                task_id,
                self.repo,
                self.base,
                commands=commands,
                frozen=frozen,
                max_failed_rounds=max_failed_rounds,
                gate_git_metadata=gate_git_metadata,
            )
        )

    def test_high_speed_done_quiet_terminal_once_and_control(self):
        task_id = "task-hs-done"
        self.create_task(task_id)
        profile = make_profile(max_brief=40, quiet=True)
        adapter = CollabAdapter()
        runner = HighSpeedRunner(
            self.board, adapter, profile, boss_active=False
        )
        state = runner.run(task_id)
        self.assertEqual(state["state"], "DONE")
        self.assertEqual(len(adapter.notifications), 1)
        self.assertEqual(len(adapter.delivered), 1)
        brief = adapter.delivered[0]["brief"]
        self.assertIn("DONE", brief)
        self.assertLessEqual(len(brief), 40)
        control = self.store.get(task_id)
        self.assertEqual(control["status"], "DONE")
        self.assertTrue(control["terminal_notified"])
        self.assertEqual(
            control["terminal_event_id"], state["notification"]["event_id"]
        )
        self.assertFalse(control["boss_active"])
        # Only developer and lens roles were spawned, no verifier/progress role.
        roles = [call["role"] for call in adapter.calls]
        self.assertEqual(roles, ["developer", "lens"])
        events = [r["event"] for r in self.board.get_history(task_id)]
        self.assertEqual(
            events,
            [
                "CREATE",
                "DISPATCH",
                "SUBMIT_ARTIFACT",
                "GATE_PASS",
                "VERIFY_PASS",
                "NOTIFY_ACK",
            ],
        )
        loaded_bundle = load_review_bundle(self.board.task_dir(task_id), 1)
        self.assertEqual(loaded_bundle["status"], "PASS")
        # Verify verdict checks one per lens with log handles.
        verify_verdict = self.board.get_verdict(task_id, state["last_verdict_id"])
        self.assertEqual(verify_verdict["stage"], "verify")
        self.assertEqual(len(verify_verdict["checks"]), 1)
        self.assertIn("log", verify_verdict["checks"][0])
        # Second run is a no-op, no second notification.
        again = runner.run(task_id)
        self.assertEqual(again["seq"], state["seq"])
        self.assertEqual(len(adapter.notifications), 1)

    def test_high_speed_terminal_brief_includes_title_and_short_sha(self):
        task_id = "task-hs-title-sha"
        spec = make_spec(task_id, self.repo, self.base)
        spec["title"] = "Fix the bug"
        self.board.create_task(spec)
        adapter = CollabAdapter()
        state = HighSpeedRunner(self.board, adapter, make_profile()).run(task_id)
        self.assertEqual(state["state"], "DONE")
        brief = adapter.delivered[0]["brief"]
        short = state["final_artifact"]["commit_sha"][:8]
        self.assertEqual(
            brief,
            f"Task {task_id} DONE [Fix the bug] sha={short}",
        )

    def test_high_speed_done_final_artifact_no_implicit_merge_or_reset(self):
        task_id = "task-hs-final"
        self.create_task(task_id)
        # Dirty/untracked host worktree state must never be reset or cleaned.
        dirty = self.repo / "dirty.txt"
        dirty.write_text("keep\n", encoding="utf-8")
        adapter = CollabAdapter()
        state = HighSpeedRunner(self.board, adapter, make_profile()).run(task_id)
        self.assertEqual(state["state"], "DONE")
        refs = state["final_artifact"]
        self.assertEqual(refs["artifact_id"], "art-task-hs-final-r1")
        artifact = self.board.get_artifact(task_id, refs["artifact_id"])
        self.assertEqual(refs["commit_sha"], artifact["workspace"]["commit_sha"])
        self.assertEqual(refs["branch"], artifact["workspace"]["branch"])
        self.assertEqual(refs["repo_root"], str(self.repo))
        self.assertNotIn("merge_back", state)
        self.assertTrue(dirty.is_file())
        self.assertEqual(
            run_git(self.repo, "rev-parse", "HEAD").stdout.decode().strip(),
            self.base,
        )
        self.assertNotEqual(refs["commit_sha"], self.base)
        probe = run_git(
            self.repo,
            "show-ref",
            "--verify",
            f"refs/heads/{refs['branch']}",
        )
        self.assertEqual(probe.returncode, 0)

    def test_high_speed_auto_merge_back_opt_in_and_contract(self):
        with self.assertRaises(ValidationError):
            HighSpeedRunner(
                self.board,
                CollabAdapter(),
                make_profile(),
                auto_merge_back=True,
            )
        with self.assertRaises(ValidationError):
            HighSpeedRunner(
                self.board,
                CollabAdapter(),
                make_profile(),
                auto_merge_back="yes",
                merge_back_target="main",
            )
        task_id = "task-hs-automerge"
        self.create_task(task_id)
        adapter = CollabAdapter()
        runner = HighSpeedRunner(
            self.board,
            adapter,
            make_profile(),
            auto_merge_back=True,
            merge_back_target="main",
        )
        state = runner.run(task_id)
        self.assertEqual(state["state"], "DONE")
        refs = state["final_artifact"]
        self.assertEqual(state["merge_back"]["merged_commit"], refs["commit_sha"])
        self.assertFalse(state["merge_back"]["already_merged"])
        self.assertEqual(
            run_git(self.repo, "rev-parse", "HEAD").stdout.decode().strip(),
            refs["commit_sha"],
        )
        self.assertEqual(
            (self.repo / "app.txt").read_text(encoding="utf-8"),
            "ok round 1\n",
        )
        again = runner.run(task_id)
        self.assertTrue(again["merge_back"]["already_merged"])
        self.assertEqual(len(adapter.notifications), 1)

    def test_high_speed_retry_feedback_and_block_undecidable(self):
        task_id = "task-hs-retry"
        self.create_task(task_id)
        profile = make_profile()
        seen_feedback: list[dict] = []

        def developer(ctx):
            if ctx["state"]["round"] == 2:
                seen_feedback.append(copy.deepcopy(ctx["state"].get("feedback")))
            repo = Path(ctx["spec"]["workspace"]["repo_root"])
            base = ctx["spec"]["workspace"]["base_commit"]
            round_num = ctx["state"]["round"]
            branch = f"dev-{ctx['task']}-r{round_num}"
            commit, changed = make_commit(
                repo, base, branch, {"app.txt": f"round {round_num}\n"}
            )
            return make_artifact(
                ctx["task"], round_num, repo, base, branch, commit, changed
            )

        def lens(ctx):
            round_num = ctx["state"]["round"]
            if round_num == 1:
                return make_lens_output(
                    ctx["state"]["lens"]["role_id"],
                    exit_code=1,
                    defects=[make_defect(summary="round 1 defect")],
                )
            return make_lens_output(ctx["state"]["lens"]["role_id"])

        adapter = CollabAdapter(developer=developer, lens=lens)
        state = HighSpeedRunner(self.board, adapter, profile).run(task_id)
        self.assertEqual(state["state"], "DONE")
        self.assertEqual(state["round"], 2)
        self.assertEqual(state["failed_rounds"], 0)
        self.assertEqual(len(seen_feedback), 1)
        self.assertIsNotNone(seen_feedback[0])
        self.assertEqual(
            seen_feedback[0]["bundle_path"], "reviews/round-001/bundle.json"
        )
        self.assertEqual(seen_feedback[0]["defects"][0]["summary"], "round 1 defect")
        self.assertEqual(len(adapter.notifications), 1)
        control = self.store.get(task_id)
        self.assertEqual(control["status"], "DONE")
        self.assertTrue(control["terminal_notified"])

        # Undecidable lens -> BLOCKED_FOR_HUMAN without failed_rounds increment.
        task2 = "task-hs-undecidable"
        self.create_task(task2, max_failed_rounds=2)
        adapter2 = CollabAdapter(
            lens=lambda ctx: make_lens_output(
                ctx["state"]["lens"]["role_id"],
                exit_code=2,
                defects=[make_defect(rule_id="ambiguous", summary="cannot decide")],
            )
        )
        state2 = HighSpeedRunner(self.board, adapter2, profile).run(task2)
        self.assertEqual(state2["state"], "BLOCKED_FOR_HUMAN")
        self.assertEqual(state2["failed_rounds"], 0)
        self.assertFalse(state2["notification"]["pending"])
        events2 = [r["event"] for r in self.board.get_history(task2)]
        self.assertIn("VERIFY_UNDECIDABLE", events2)
        self.assertEqual(len(adapter2.notifications), 1)
        control2 = self.store.get(task2)
        self.assertEqual(control2["status"], "BLOCKED_FOR_HUMAN")
        self.assertTrue(control2["terminal_notified"])

        # Malformed output and lens exception also block undecidable.
        for idx, lens_cb in enumerate(
            [
                lambda ctx: {"bad": True},
                lambda ctx: (_ for _ in ()).throw(RuntimeError("lens crashed")),
            ]
        ):
            tid = f"task-hs-lenserr-{idx}"
            self.create_task(tid)
            adapter_err = CollabAdapter(lens=lens_cb)
            state_err = HighSpeedRunner(
                self.board, adapter_err, profile
            ).run(tid)
            self.assertEqual(state_err["state"], "BLOCKED_FOR_HUMAN")
            verdict = self.board.get_verdict(tid, state_err["last_verdict_id"])
            self.assertEqual(verdict["exit_code"], 2)
            self.assertEqual(verdict["checks"][0]["exit_code"], 2)

    def test_high_speed_feedback_rejects_tampered_previous_bundle(self):
        task_id = "task-hs-feedback-tamper"
        self.create_task(task_id)
        profile = make_profile()

        def developer(ctx):
            repo = Path(ctx["spec"]["workspace"]["repo_root"])
            base = ctx["spec"]["workspace"]["base_commit"]
            round_num = ctx["state"]["round"]
            branch = f"dev-{ctx['task']}-r{round_num}"
            commit, changed = make_commit(
                repo, base, branch, {"app.txt": f"round {round_num}\n"}
            )
            return make_artifact(
                ctx["task"], round_num, repo, base, branch, commit, changed
            )

        def lens(ctx):
            round_num = ctx["state"]["round"]
            if round_num == 1:
                return make_lens_output(
                    ctx["state"]["lens"]["role_id"],
                    exit_code=1,
                    defects=[make_defect(summary="round 1 defect")],
                )
            return make_lens_output(ctx["state"]["lens"]["role_id"])

        adapter = CollabAdapter(developer=developer, lens=lens)
        runner = HighSpeedRunner(self.board, adapter, profile)
        state = runner.run(task_id)
        self.assertEqual(state["state"], "DONE")
        bundle_path = (
            self.board.task_dir(task_id) / "reviews" / "round-001" / "bundle.json"
        )
        bundle = json.loads(bundle_path.read_text(encoding="utf-8"))
        original_bundle = copy.deepcopy(bundle)
        bundle["artifact_id"] = "art-tampered-feedback"
        atomic_write_bytes(bundle_path, canonical_bytes(bundle))
        with self.assertRaises(IntegrityError):
            runner._load_feedback(task_id, {"round": 2})
        tampered_commit = copy.deepcopy(original_bundle)
        tampered_commit["commit_sha"] = "0" * 40
        atomic_write_bytes(bundle_path, canonical_bytes(tampered_commit))
        with self.assertRaises(IntegrityError) as ctx:
            runner._load_feedback(task_id, {"round": 2})
        self.assertIn("commit_sha", str(ctx.exception))

    def test_high_speed_direct_patch_and_revised_artifact(self):
        task_id = "task-hs-patch"
        self.create_task(
            task_id,
            commands=[{"id": "has-app", "command": "test -f app.txt"}],
        )
        lenses = [
            {
                "id": "lens-1",
                "bot": "lens-1",
                "mode": DIRECT_PATCH,
                "scope_globs": ["docs/**"],
                "allowed_patch_globs": ["docs/**"],
            }
        ]
        profile = make_profile(lenses=lenses)
        lens_calls: list[str] = []

        def lens(ctx):
            lens_calls.append(ctx["state"]["lens"]["role_id"])
            commit = ctx["artifact"]["workspace"]["commit_sha"]
            patch = make_patch_text(
                self.repo, commit, {"docs/fix.txt": "fixed\n"}, "hs-direct"
            )
            return make_lens_output(ctx["state"]["lens"]["role_id"], patch_diff=patch)

        adapter = CollabAdapter(lens=lens)
        state = HighSpeedRunner(self.board, adapter, profile).run(task_id)
        self.assertEqual(state["state"], "DONE")
        self.assertEqual(len(lens_calls), 1)
        self.assertEqual(len(adapter.notifications), 1)
        history = self.board.get_history(task_id)
        events = [r["event"] for r in history]
        self.assertIn("ARTIFACT_REVISED", events)
        revised_record = next(r for r in history if r["event"] == "ARTIFACT_REVISED")
        payload = revised_record["payload"]
        self.assertEqual(payload["previous_artifact_id"], "art-task-hs-patch-r1")
        self.assertEqual(payload["round"], 1)
        self.assertIn("regate1", payload["attempt_id"])
        self.assertTrue(payload["artifact_id"].startswith("art-"))
        self.assertTrue(payload["artifact_id"].endswith("-r001-patch"))
        self.assertEqual(revised_record["to_state"], "GATE_CHECKING")
        artifact = self.board.get_artifact(task_id, payload["artifact_id"])
        self.assertEqual(
            sorted(entry["path"] for entry in artifact["changed_files"]),
            ["app.txt", "docs/fix.txt"],
        )
        self.assertTrue(artifact["workspace"]["branch"].startswith("collab-patch-"))
        self.assertEqual(artifact["producer"], "collab-lens-patch")
        patch_show = run_git(
            self.repo, "show", f"{artifact['workspace']['commit_sha']}:docs/fix.txt"
        ).stdout.decode()
        self.assertEqual(patch_show, "fixed\n")
        # Revised verify verdict passed with lens-bundle producer session id.
        verify = self.board.get_verdict(task_id, state["last_verdict_id"])
        self.assertEqual(verify["exit_code"], 0)
        self.assertTrue(verify["producer_session_id"].startswith("lens-bundle-"))
        self.assertEqual(verify["artifact_id"], payload["artifact_id"])
        final_refs = state["final_artifact"]
        self.assertEqual(final_refs["artifact_id"], payload["artifact_id"])
        self.assertEqual(
            final_refs["commit_sha"], artifact["workspace"]["commit_sha"]
        )
        self.assertEqual(final_refs["branch"], artifact["workspace"]["branch"])
        self.assertNotIn("merge_back", state)
        self.assertEqual(
            run_git(self.repo, "rev-parse", "HEAD").stdout.decode().strip(),
            self.base,
        )
        # Caller performs an explicit fast-forward merge-back when desired.
        merged = merge_patch_back(
            self.repo,
            final_refs["branch"],
            target_branch="main",
            commit_sha=final_refs["commit_sha"],
        )
        self.assertEqual(merged["merged_commit"], final_refs["commit_sha"])
        self.assertFalse(merged["already_merged"])
        self.assertEqual(
            run_git(self.repo, "rev-parse", "HEAD").stdout.decode().strip(),
            final_refs["commit_sha"],
        )
        # No lingering worktree.
        worktrees = run_git(self.repo, "worktree", "list", "--porcelain").stdout.decode()
        self.assertNotIn("agent-blackboard-collab", worktrees)
        # Re-run does not re-notify or reapply.
        again = HighSpeedRunner(self.board, adapter, profile).run(task_id)
        self.assertEqual(again["seq"], state["seq"])
        self.assertEqual(len(lens_calls), 1)

    def test_high_speed_patch_boundary_and_apply_failure_retry(self):
        # Frozen boundary violation via direct patch.
        task_id = "task-hs-boundary"
        self.create_task(task_id, frozen=["frozen/**"], max_failed_rounds=2)
        lenses = [
            {
                "id": "lens-1",
                "bot": "lens-1",
                "mode": DIRECT_PATCH,
                "scope_globs": ["**"],
                "allowed_patch_globs": ["docs/**"],
            }
        ]
        profile = make_profile(lenses=lenses)
        feedback_seen: list[dict] = []

        def developer(ctx):
            if ctx["state"]["round"] == 2:
                feedback_seen.append(copy.deepcopy(ctx["state"].get("feedback")))
            repo = Path(ctx["spec"]["workspace"]["repo_root"])
            base = ctx["spec"]["workspace"]["base_commit"]
            round_num = ctx["state"]["round"]
            branch = f"dev-{ctx['task']}-r{round_num}"
            commit, changed = make_commit(
                repo, base, branch, {"app.txt": f"r{round_num}\n"}
            )
            return make_artifact(
                ctx["task"], round_num, repo, base, branch, commit, changed
            )

        def lens(ctx):
            commit = ctx["artifact"]["workspace"]["commit_sha"]
            patch = make_patch_text(
                self.repo, commit, {"frozen/source.txt": "evil\n"}, "hs-frozen"
            )
            return make_lens_output(ctx["state"]["lens"]["role_id"], patch_diff=patch)

        adapter = CollabAdapter(developer=developer, lens=lens)
        state = HighSpeedRunner(self.board, adapter, profile).run(task_id)
        self.assertEqual(state["state"], "BLOCKED_FOR_HUMAN")
        self.assertEqual(state["failed_rounds"], 2)
        self.assertEqual(state["round"], 2)
        self.assertIn("patch boundary", state["blocked_reason"])
        self.assertEqual(len(feedback_seen), 1)
        defects = feedback_seen[0]["defects"]
        self.assertTrue(any(d["rule_id"] == "patch-boundary-violation" for d in defects))
        self.assertTrue(any(d["file"] == "frozen/source.txt" for d in defects))
        self.assertEqual(len(adapter.notifications), 1)

        # Patch apply failure: patch parses and passes boundary but does not apply.
        task2 = "task-hs-apply-fail"
        self.create_task(task2, max_failed_rounds=1)
        profile2 = make_profile(
            lenses=[
                {
                    "id": "lens-1",
                    "bot": "lens-1",
                    "mode": DIRECT_PATCH,
                    "scope_globs": ["**"],
                    "allowed_patch_globs": ["docs/**"],
                }
            ]
        )
        bad_patch = (
            "diff --git a/docs/keep.txt b/docs/keep.txt\n"
            "--- a/docs/keep.txt\n"
            "+++ b/docs/keep.txt\n"
            "@@ -1,2 +1,2 @@\n"
            " keep\n"
            "-old line that does not exist\n"
            "+new line\n"
        )
        adapter2 = CollabAdapter(
            lens=lambda ctx: make_lens_output(
                ctx["state"]["lens"]["role_id"], patch_diff=bad_patch
            )
        )
        state2 = HighSpeedRunner(self.board, adapter2, profile2).run(task2)
        self.assertEqual(state2["state"], "BLOCKED_FOR_HUMAN")
        self.assertEqual(state2["failed_rounds"], 1)
        self.assertIn("direct patch apply failed", state2["blocked_reason"])
        bundle2 = load_review_bundle(self.board.task_dir(task2), 1)
        self.assertTrue(any(d["rule_id"] == "patch-apply-error" for d in bundle2["defects"]))
        worktrees = run_git(self.repo, "worktree", "list", "--porcelain").stdout.decode()
        self.assertNotIn("agent-blackboard-collab", worktrees)

    def test_high_speed_recovery_never_reruns_lens_or_reapplies_patches(self):
        # Case 1: phase LENS_DONE + bundle loaded without rerunning lens adapter.
        task_id = "task-hs-recover-bundle"
        self.create_task(task_id)
        self.store.initialize(task_id, profile=make_profile())
        self.board.dispatch(task_id, actor_id="lead-bot")
        commit, changed = make_commit(
            self.repo, self.base, "dev-rec1", {"app.txt": "ok\n"}
        )
        artifact = make_artifact(task_id, 1, self.repo, self.base, "dev-rec1", commit, changed)
        self.board.submit_artifact(task_id, artifact, actor_id="lead-bot")
        state = GateRunner(self.board).run(task_id, actor_id="lead-bot")
        self.assertEqual(state["state"], "VERIFYING")
        lens_cfg = validate_team_profile(make_profile())["lenses"]
        adapter = CollabAdapter()
        bundle = LensRunner(self.board, adapter).run(
            task_id, state, self.board.get_spec(task_id), artifact, lens_cfg
        )
        phase_dir = self.board.task_dir(task_id) / "collab" / "round-001"
        phase = {
            "schema_version": "1.0.0",
            "task_id": task_id,
            "round": 1,
            "artifact_id": artifact["artifact_id"],
            "phase": "LENS_DONE",
            "bundle_path": "reviews/round-001/bundle.json",
            "bundle_sha256": sha256_hex(
                (self.board.task_dir(task_id) / "reviews" / "round-001" / "bundle.json").read_bytes()
            ),
            "revised_artifact_id": None,
            "revise_reason": None,
            "created_at": FIXED_TS,
            "updated_at": FIXED_TS,
        }
        atomic_write_bytes(phase_dir / "phase.json", canonical_bytes(phase))
        calls_before = len(adapter.calls)

        def fail_if_called(ctx):
            raise AssertionError("lens adapter must not rerun on restart")

        adapter.lens = fail_if_called
        new_runner = HighSpeedRunner(
            self.board, adapter, make_profile(), actor_id="lead-bot"
        )
        done = new_runner.run(task_id)
        self.assertEqual(done["state"], "DONE")
        self.assertEqual(len(adapter.calls), calls_before)
        self.assertEqual(len(adapter.notifications), 1)

        # Case 2: phase LENS_STARTED with one completed output file reused.
        task2 = "task-hs-recover-partial"
        self.create_task(task2)
        self.store.initialize(task2, profile=make_profile())
        self.board.dispatch(task2, actor_id="lead-bot")
        commit, changed = make_commit(
            self.repo, self.base, "dev-rec2", {"app.txt": "ok\n"}
        )
        artifact2 = make_artifact(task2, 1, self.repo, self.base, "dev-rec2", commit, changed)
        self.board.submit_artifact(task2, artifact2, actor_id="lead-bot")
        state2 = GateRunner(self.board).run(task2, actor_id="lead-bot")
        lenses2 = [
            {
                "id": "lens-1",
                "bot": "lens-1",
                "mode": VERDICT_ONLY,
                "scope_globs": ["**"],
                "allowed_patch_globs": [],
            },
            {
                "id": "lens-2",
                "bot": "lens-2",
                "mode": VERDICT_ONLY,
                "scope_globs": ["**"],
                "allowed_patch_globs": [],
            },
        ]
        profile2 = make_profile(lenses=lenses2)
        phase_dir2 = self.board.task_dir(task2) / "collab" / "round-001"
        atomic_write_bytes(
            phase_dir2 / "phase.json",
            canonical_bytes(
                {
                    "schema_version": "1.0.0",
                    "task_id": task2,
                    "round": 1,
                    "artifact_id": artifact2["artifact_id"],
                    "phase": "LENS_STARTED",
                    "bundle_path": None,
                    "bundle_sha256": None,
                    "revised_artifact_id": None,
                    "revise_reason": None,
                    "created_at": FIXED_TS,
                    "updated_at": FIXED_TS,
                }
            ),
        )
        reviews_dir = self.board.task_dir(task2) / "reviews" / "round-001"
        reviews_dir.mkdir(parents=True, exist_ok=True)
        completed = make_lens_output("lens-1", session_id="reused-sess")
        atomic_write_bytes(reviews_dir / "lens-1.json", canonical_bytes(completed))
        called_roles: list[str] = []

        def lens_cb(ctx):
            role_id = ctx["state"]["lens"]["role_id"]
            called_roles.append(role_id)
            return make_lens_output(role_id)

        adapter2 = CollabAdapter(lens=lens_cb)
        done2 = HighSpeedRunner(
            self.board, adapter2, profile2, actor_id="lead-bot"
        ).run(task2)
        self.assertEqual(done2["state"], "DONE")
        self.assertEqual(called_roles, ["lens-2"])
        bundle2 = load_review_bundle(self.board.task_dir(task2), 1)
        self.assertEqual(bundle2["lenses"][0]["session_id"], "reused-sess")

        # Case 3: crash after revised-artifact.json + PATCHED_WAITING_REGATE wrote
        # but before board.revise_artifact; restart retries revise without reapplying.
        task3 = "task-hs-recover-revise"
        self.create_task(
            task3,
            commands=[{"id": "has-app", "command": "test -f app.txt"}],
        )
        lenses3 = [
            {
                "id": "lens-1",
                "bot": "lens-1",
                "mode": DIRECT_PATCH,
                "scope_globs": ["docs/**"],
                "allowed_patch_globs": ["docs/**"],
            }
        ]
        profile3 = make_profile(lenses=lenses3)

        def lens3(ctx):
            patch = make_patch_text(
                self.repo,
                ctx["artifact"]["workspace"]["commit_sha"],
                {"docs/fix.txt": "fixed\n"},
                "hs-rec3",
            )
            return make_lens_output(ctx["state"]["lens"]["role_id"], patch_diff=patch)

        adapter3 = CollabAdapter(lens=lens3)
        real_revise = self.board.revise_artifact
        crash_once = {"raised": False}

        def crash_revise(*args, **kwargs):
            if not crash_once["raised"]:
                crash_once["raised"] = True
                raise RuntimeError("simulated crash before revise")
            return real_revise(*args, **kwargs)

        with mock.patch.object(self.board, "revise_artifact", side_effect=crash_revise):
            with self.assertRaises(RuntimeError):
                HighSpeedRunner(
                    self.board, adapter3, profile3, actor_id="lead-bot"
                ).run(task3)
        state3 = self.board.get_task(task3)
        self.assertEqual(state3["state"], "VERIFYING")
        self.assertEqual(state3["active_artifact_id"], "art-task-hs-recover-revise-r1")
        phase3_dir = self.board.task_dir(task3) / "collab" / "round-001"
        self.assertTrue((phase3_dir / "phase.json").is_file())
        self.assertTrue((phase3_dir / "revised-artifact.json").is_file())
        calls_before3 = len(adapter3.calls)

        def forbid_apply(*args, **kwargs):
            raise AssertionError("patches must not be reapplied on recovery")

        with mock.patch("core.collaboration.apply_patch_sequence", side_effect=forbid_apply):
            done3 = HighSpeedRunner(
                self.board, adapter3, profile3, actor_id="lead-bot"
            ).run(task3)
        self.assertEqual(done3["state"], "DONE")
        self.assertEqual(len(adapter3.calls), calls_before3)
        self.assertEqual(len(adapter3.notifications), 1)

        # Case 4: crash after revise + re-gate passed, before verify verdict is
        # recorded. Restart records verify pass from the bundle without lens rerun.
        task4 = "task-hs-recover-verify"
        self.create_task(
            task4,
            commands=[{"id": "has-app", "command": "test -f app.txt"}],
        )
        profile4 = make_profile(
            lenses=[
                {
                    "id": "lens-1",
                    "bot": "lens-1",
                    "mode": DIRECT_PATCH,
                    "scope_globs": ["docs/**"],
                    "allowed_patch_globs": ["docs/**"],
                }
            ]
        )

        def lens4(ctx):
            patch = make_patch_text(
                self.repo,
                ctx["artifact"]["workspace"]["commit_sha"],
                {"docs/fix.txt": "fixed\n"},
                "hs-rec4",
            )
            return make_lens_output(ctx["state"]["lens"]["role_id"], patch_diff=patch)

        adapter4 = CollabAdapter(lens=lens4)
        runner4 = HighSpeedRunner(
            self.board, adapter4, profile4, actor_id="lead-bot"
        )
        real_verify = runner4._verify_verdict_with_lens_checks
        crash_verify_once = {"raised": False}

        def crash_verify(*args, **kwargs):
            if not crash_verify_once["raised"]:
                crash_verify_once["raised"] = True
                raise RuntimeError("simulated crash before verify verdict")
            return real_verify(*args, **kwargs)

        runner4._verify_verdict_with_lens_checks = crash_verify
        with self.assertRaises(RuntimeError):
            runner4.run(task4)
        state4 = self.board.get_task(task4)
        self.assertEqual(state4["state"], "VERIFYING")
        self.assertTrue(state4["active_artifact_id"].startswith("art-"))
        self.assertTrue(state4["active_artifact_id"].endswith("-r001-patch"))
        phase4 = json.loads(
            (
                self.board.task_dir(task4)
                / "collab"
                / "round-001"
                / "phase.json"
            ).read_text(encoding="utf-8")
        )
        self.assertEqual(phase4["phase"], "PATCHED_WAITING_REGATE")
        calls_before4 = len(adapter4.calls)

        def fail_if_called4(ctx):
            raise AssertionError("lens must not rerun after revised verify crash")

        adapter4.lens = fail_if_called4
        with mock.patch(
            "core.collaboration.apply_patch_sequence", side_effect=forbid_apply
        ):
            done4 = HighSpeedRunner(
                self.board, adapter4, profile4, actor_id="lead-bot"
            ).run(task4)
        self.assertEqual(done4["state"], "DONE")
        self.assertEqual(len(adapter4.calls), calls_before4)
        self.assertEqual(len(adapter4.notifications), 1)

    def test_high_speed_mixed_lens_exit2_precedence(self):
        task_id = "task-hs-mixed"
        self.create_task(task_id)
        lenses = [
            {
                "id": "lens-1",
                "bot": "lens-1",
                "mode": VERDICT_ONLY,
                "scope_globs": ["**"],
                "allowed_patch_globs": [],
            },
            {
                "id": "lens-2",
                "bot": "lens-2",
                "mode": VERDICT_ONLY,
                "scope_globs": ["**"],
                "allowed_patch_globs": [],
            },
        ]

        def lens(ctx):
            role_id = ctx["state"]["lens"]["role_id"]
            exit_code = 1 if role_id == "lens-1" else 2
            return make_lens_output(
                role_id,
                exit_code=exit_code,
                defects=[make_defect(summary=f"{role_id} exit {exit_code}")],
            )

        profile = make_profile(lenses=lenses)
        adapter = CollabAdapter(lens=lens)
        state = HighSpeedRunner(self.board, adapter, profile).run(task_id)
        self.assertEqual(state["state"], "BLOCKED_FOR_HUMAN")
        verdict = self.board.get_verdict(task_id, state["last_verdict_id"])
        self.assertEqual(verdict["exit_code"], 2)
        self.assertEqual(verdict["checks"][0]["exit_code"], 2)
        self.assertEqual(len(adapter.notifications), 1)

    def test_runner_injects_tracker_into_adapter_without_attribute(self):
        class MinimalAdapter:
            def spawn_subagent(self, *args, **kwargs):
                raise NotImplementedError

            def notify_human(self, *args, **kwargs):
                return None

        adapter = MinimalAdapter()
        self.assertFalse(hasattr(adapter, "process_tracker"))
        runner = HighSpeedRunner(self.board, adapter, make_profile())
        self.assertIs(adapter.process_tracker, runner.control_store)

        existing = object()
        adapter2 = MinimalAdapter()
        adapter2.process_tracker = existing
        HighSpeedRunner(self.board, adapter2, make_profile())
        self.assertIs(adapter2.process_tracker, existing)

    def test_terminal_notify_retry_and_boss_active_false_quiet(self):
        task_id = "task-hs-notify-retry"
        self.create_task(task_id)
        profile = make_profile(max_brief=32, quiet=True)
        adapter = CollabAdapter()
        adapter.fail_notify_remaining = 1
        runner = HighSpeedRunner(self.board, adapter, profile, boss_active=False)
        state = runner.run(task_id)
        self.assertEqual(state["state"], "DONE")
        self.assertTrue(state["notification"]["pending"])
        self.assertEqual(len(adapter.notifications), 1)
        self.assertEqual(len(adapter.delivered), 0)
        event_id = state["notification"]["event_id"]
        control = self.store.get(task_id)
        self.assertFalse(control["terminal_notified"])

        # Restart with fresh adapter/board: terminal notification retried once.
        fresh_board = Board(self.board.root, clock=fixed_clock)
        adapter2 = CollabAdapter()
        runner2 = HighSpeedRunner(fresh_board, adapter2, profile, actor_id="lead-bot")
        final_state = runner2.run(task_id)
        self.assertEqual(final_state["state"], "DONE")
        self.assertFalse(final_state["notification"]["pending"])
        self.assertEqual(len(adapter2.delivered), 1)
        self.assertEqual(adapter2.delivered[0]["event_id"], event_id)
        self.assertLessEqual(len(adapter2.delivered[0]["brief"]), 32)
        control2 = TaskControlStore(fresh_board).get(task_id)
        self.assertTrue(control2["terminal_notified"])
        # Subsequent run does not notify again.
        runner2.run(task_id)
        self.assertEqual(len(adapter2.delivered), 1)
        # Post-terminal handoff/supersede rejected.
        with self.assertRaises(InvalidTransition):
            TaskControlStore(fresh_board).handoff_commander(
                task_id,
                "lead-bot",
                "admin-bot",
                profile=profile,
            )
        with self.assertRaises(InvalidTransition):
            TaskControlStore(fresh_board).supersede_task(
                task_id, "task-other-target", profile=profile
            )

    def test_run_high_speed_task_convenience_and_legacy_dispatcher_cancel(self):
        task_id = "task-hs-convenience"
        adapter = CollabAdapter()
        state = run_high_speed_task(
            self.board,
            adapter,
            profile=make_profile(),
            task_id=None,
            spec=make_spec(task_id, self.repo, self.base),
        )
        self.assertEqual(state["state"], "DONE")

        # Legacy dispatcher honours cancellation fence without dispatch/notify.
        from core.dispatcher import Dispatcher

        legacy = "task-legacy-cancel"
        self.create_task(legacy)
        self.board._write_cancel_fence_locked(
            self.board.task_dir(legacy), "manual", None, FIXED_TS
        )
        legacy_adapter = CollabAdapter()
        state = Dispatcher(self.board, legacy_adapter).run(legacy)
        self.assertEqual(state["state"], "SPEC_READY")
        self.assertEqual(legacy_adapter.calls, [])
        self.assertEqual(legacy_adapter.notifications, [])


    def test_high_speed_phase_bundle_uses_verified_candidate_path(self):
        task_id = "task-hs-custom-bundle"
        self.create_task(task_id)
        profile = make_profile()
        self.store.initialize(task_id, profile=profile)
        self.board.dispatch(task_id, actor_id="lead-bot")
        commit, changed = make_commit(
            self.repo, self.base, "dev-custom-bundle", {"app.txt": "ok\n"}
        )
        artifact = make_artifact(
            task_id,
            1,
            self.repo,
            self.base,
            "dev-custom-bundle",
            commit,
            changed,
        )
        self.board.submit_artifact(task_id, artifact, actor_id="lead-bot")
        state = GateRunner(self.board).run(task_id, actor_id="lead-bot")
        self.assertEqual(state["state"], "VERIFYING")
        adapter = CollabAdapter()
        LensRunner(self.board, adapter).run(
            task_id,
            state,
            self.board.get_spec(task_id),
            artifact,
            validate_team_profile(profile)["lenses"],
        )
        task_dir = self.board.task_dir(task_id)
        default_bundle = task_dir / "reviews" / "round-001" / "bundle.json"
        custom_bundle = task_dir / "reviews" / "round-001" / "custom.json"
        custom_bundle.write_bytes(default_bundle.read_bytes())
        default_bundle.unlink()
        phase_dir = task_dir / "collab" / "round-001"
        phase_dir.mkdir(parents=True, exist_ok=True)
        phase = {
            "schema_version": "1.0.0",
            "task_id": task_id,
            "round": 1,
            "artifact_id": artifact["artifact_id"],
            "phase": "LENS_DONE",
            "bundle_path": "reviews/round-001/custom.json",
            "bundle_sha256": sha256_hex(custom_bundle.read_bytes()),
            "revised_artifact_id": None,
            "revise_reason": None,
            "created_at": FIXED_TS,
            "updated_at": FIXED_TS,
        }
        atomic_write_bytes(phase_dir / "phase.json", canonical_bytes(phase))
        calls_before = len(adapter.calls)
        done = HighSpeedRunner(
            self.board, adapter, profile, actor_id="lead-bot"
        ).run(task_id)
        self.assertEqual(done["state"], "DONE")
        self.assertEqual(len(adapter.calls), calls_before)
        self.assertEqual(len(adapter.notifications), 1)

    def test_high_speed_rejects_bundle_self_review_lens_bot(self):
        task_id = "task-hs-self-bot-bundle"
        self.create_task(task_id)
        profile = make_profile(
            lenses=[
                {
                    "id": "lens-1",
                    "bot": "fake-dev",
                    "mode": VERDICT_ONLY,
                    "scope_globs": ["**"],
                    "allowed_patch_globs": [],
                }
            ]
        )
        self.store.initialize(task_id, profile=profile)
        self.board.dispatch(task_id, actor_id="lead-bot")
        commit, changed = make_commit(
            self.repo, self.base, "dev-self-bot", {"app.txt": "ok\n"}
        )
        artifact = make_artifact(
            task_id,
            1,
            self.repo,
            self.base,
            "dev-self-bot",
            commit,
            changed,
        )
        self.assertEqual(artifact["producer"], "fake-dev")
        self.board.submit_artifact(task_id, artifact, actor_id="lead-bot")
        runner = HighSpeedRunner(
            self.board, CollabAdapter(), profile, actor_id="lead-bot"
        )
        bundle = {
            "artifact_id": artifact["artifact_id"],
            "commit_sha": commit,
            "snapshot_sha256": sha256_hex(
                LensRunner._archive(
                    artifact["workspace"]["repo_root"],
                    artifact["workspace"]["commit_sha"],
                )
            ),
            "lenses": [{"role_id": "lens-1", "exit_code": 0}],
        }
        with self.assertRaises(IntegrityError):
            runner._validate_bundle_artifact(
                task_id, bundle, artifact["artifact_id"]
            )
        # Only a runtime synthetic abstention (exit 2) carrying the explicit
        # lens-self-review marker is accepted for a self-review bot.
        task_dir = Path(runner.board.task_dir(task_id))
        out_rel = "reviews/round-001/lens-1.json"
        out_path = task_dir / out_rel
        marker_output = {
            "role_id": "lens-1",
            "exit_code": 2,
            "defects": [
                {
                    "file": "spec.json",
                    "line": 1,
                    "rule_id": "lens-self-review",
                    "summary": "self-review forbidden: lens bot equals artifact producer",
                    "repro_cmd": "",
                }
            ],
            "patch_diff": "",
            "session_id": "lens-1-synthetic",
        }
        atomic_write_bytes(out_path, canonical_bytes(marker_output))
        bundle["lenses"][0]["exit_code"] = 2
        bundle["lenses"][0]["output"] = {
            "path": out_rel,
            "sha256": sha256_hex(out_path.read_bytes()),
        }
        runner._validate_bundle_artifact(
            task_id, bundle, artifact["artifact_id"]
        )
        # Exit 2 without the synthetic marker is still rejected.
        forged = copy.deepcopy(marker_output)
        forged["defects"][0]["rule_id"] = "lens-verdict"
        atomic_write_bytes(out_path, canonical_bytes(forged))
        bundle["lenses"][0]["output"]["sha256"] = sha256_hex(
            out_path.read_bytes()
        )
        with self.assertRaises(IntegrityError):
            runner._validate_bundle_artifact(
                task_id, bundle, artifact["artifact_id"]
            )

    def test_high_speed_rejects_bundle_lens_profile_mismatch(self):
        task_id = "task-hs-lens-mismatch"
        self.create_task(task_id)
        profile = make_profile()
        self.store.initialize(task_id, profile=profile)
        self.board.dispatch(task_id, actor_id="lead-bot")
        commit, changed = make_commit(
            self.repo, self.base, "dev-lens-mismatch", {"app.txt": "ok\n"}
        )
        artifact = make_artifact(
            task_id,
            1,
            self.repo,
            self.base,
            "dev-lens-mismatch",
            commit,
            changed,
        )
        self.board.submit_artifact(task_id, artifact, actor_id="lead-bot")
        state = GateRunner(self.board).run(task_id, actor_id="lead-bot")
        adapter = CollabAdapter()
        bundle = LensRunner(self.board, adapter).run(
            task_id,
            state,
            self.board.get_spec(task_id),
            artifact,
            validate_team_profile(profile)["lenses"],
        )
        bundle["lenses"][0]["role_id"] = "lens-other"
        task_dir = self.board.task_dir(task_id)
        bundle_path = task_dir / "reviews" / "round-001" / "bundle.json"
        atomic_write_bytes(bundle_path, canonical_bytes(bundle))
        phase_dir = task_dir / "collab" / "round-001"
        phase_dir.mkdir(parents=True, exist_ok=True)
        phase = {
            "schema_version": "1.0.0",
            "task_id": task_id,
            "round": 1,
            "artifact_id": artifact["artifact_id"],
            "phase": "LENS_DONE",
            "bundle_path": "reviews/round-001/bundle.json",
            "bundle_sha256": sha256_hex(bundle_path.read_bytes()),
            "revised_artifact_id": None,
            "revise_reason": None,
            "created_at": FIXED_TS,
            "updated_at": FIXED_TS,
        }
        atomic_write_bytes(phase_dir / "phase.json", canonical_bytes(phase))
        with self.assertRaises(IntegrityError):
            HighSpeedRunner(
                self.board, adapter, profile, actor_id="lead-bot"
            ).run(task_id)
        self.assertEqual(self.board.get_task(task_id)["state"], "VERIFYING")
        events = [r["event"] for r in self.board.get_history(task_id)]
        self.assertNotIn("VERIFY_PASS", events)

    def test_high_speed_revised_branch_rejects_tampered_bundle(self):
        task_id = "task-hs-tamper-revised"
        self.create_task(
            task_id,
            commands=[{"id": "has-app", "command": "test -f app.txt"}],
        )
        profile = make_profile(
            lenses=[
                {
                    "id": "lens-1",
                    "bot": "lens-1",
                    "mode": DIRECT_PATCH,
                    "scope_globs": ["docs/**"],
                    "allowed_patch_globs": ["docs/**"],
                }
            ]
        )

        def lens(ctx):
            patch = make_patch_text(
                self.repo,
                ctx["artifact"]["workspace"]["commit_sha"],
                {"docs/fix.txt": "fixed\n"},
                "hs-tamper",
            )
            return make_lens_output(
                ctx["state"]["lens"]["role_id"], patch_diff=patch
            )

        adapter = CollabAdapter(lens=lens)
        runner = HighSpeedRunner(
            self.board, adapter, profile, actor_id="lead-bot"
        )
        real_verify = runner._verify_verdict_with_lens_checks
        crashed = {"done": False}

        def crash_once(*args, **kwargs):
            if not crashed["done"]:
                crashed["done"] = True
                raise RuntimeError("simulated crash before revised verify")
            return real_verify(*args, **kwargs)

        runner._verify_verdict_with_lens_checks = crash_once
        with self.assertRaises(RuntimeError):
            runner.run(task_id)
        state = self.board.get_task(task_id)
        self.assertEqual(state["state"], "VERIFYING")
        self.assertTrue(state["active_artifact_id"].endswith("-r001-patch"))
        task_dir = self.board.task_dir(task_id)
        phase_path = task_dir / "collab" / "round-001" / "phase.json"
        bundle_path = task_dir / "reviews" / "round-001" / "bundle.json"
        phase = json.loads(phase_path.read_text(encoding="utf-8"))
        self.assertEqual(phase["phase"], "PATCHED_WAITING_REGATE")
        original_bundle = bundle_path.read_bytes()
        bundle = json.loads(original_bundle.decode("utf-8"))
        bundle["artifact_id"] = "art-tampered-r1"
        atomic_write_bytes(bundle_path, canonical_bytes(bundle))
        phase["bundle_sha256"] = sha256_hex(bundle_path.read_bytes())
        atomic_write_bytes(phase_path, canonical_bytes(phase))
        with self.assertRaises(IntegrityError):
            HighSpeedRunner(
                self.board, adapter, profile, actor_id="lead-bot"
            ).run(task_id)

        bundle_path.write_bytes(original_bundle)
        bundle = json.loads(original_bundle.decode("utf-8"))
        bundle["lenses"][0]["role_id"] = "lens-other"
        atomic_write_bytes(bundle_path, canonical_bytes(bundle))
        phase["bundle_sha256"] = sha256_hex(bundle_path.read_bytes())
        atomic_write_bytes(phase_path, canonical_bytes(phase))
        with self.assertRaises(IntegrityError):
            HighSpeedRunner(
                self.board, adapter, profile, actor_id="lead-bot"
            ).run(task_id)

        bundle_path.write_bytes(original_bundle)
        phase["bundle_sha256"] = None
        atomic_write_bytes(phase_path, canonical_bytes(phase))
        with self.assertRaises(IntegrityError):
            HighSpeedRunner(
                self.board, adapter, profile, actor_id="lead-bot"
            ).run(task_id)

        for field, bad_value in (
            ("commit_sha", "0" * 40),
            ("snapshot_sha256", "0" * 64),
        ):
            bundle_path.write_bytes(original_bundle)
            bundle = json.loads(original_bundle.decode("utf-8"))
            bundle[field] = bad_value
            atomic_write_bytes(bundle_path, canonical_bytes(bundle))
            phase["bundle_sha256"] = sha256_hex(bundle_path.read_bytes())
            atomic_write_bytes(phase_path, canonical_bytes(phase))
            with self.assertRaises(IntegrityError):
                HighSpeedRunner(
                    self.board, adapter, profile, actor_id="lead-bot"
                ).run(task_id)
        self.assertEqual(self.board.get_task(task_id)["state"], "VERIFYING")
        events = [r["event"] for r in self.board.get_history(task_id)]
        self.assertNotIn("VERIFY_PASS", events)

    def test_high_speed_retry_feedback_contains_verdict_logs_and_hash(self):
        task_id = "task-hs-feedback-rich"
        self.create_task(task_id)
        profile = make_profile()
        seen_feedback: list[dict] = []

        def developer(ctx):
            round_num = ctx["state"]["round"]
            if round_num == 2:
                seen_feedback.append(copy.deepcopy(ctx["state"].get("feedback")))
            repo = Path(ctx["spec"]["workspace"]["repo_root"])
            base = ctx["spec"]["workspace"]["base_commit"]
            branch = f"dev-{ctx['task']}-r{round_num}"
            commit, changed = make_commit(
                repo, base, branch, {"app.txt": f"round {round_num}\n"}
            )
            return make_artifact(
                ctx["task"], round_num, repo, base, branch, commit, changed
            )

        def lens(ctx):
            if ctx["state"]["round"] == 1:
                return make_lens_output(
                    ctx["state"]["lens"]["role_id"],
                    exit_code=1,
                    defects=[make_defect(summary="round 1 defect")],
                )
            return make_lens_output(ctx["state"]["lens"]["role_id"])

        adapter = CollabAdapter(developer=developer, lens=lens)
        runner = HighSpeedRunner(self.board, adapter, profile)
        state = runner.run(task_id)
        self.assertEqual(state["state"], "DONE")
        self.assertEqual(len(seen_feedback), 1)
        feedback = seen_feedback[0]
        task_dir = self.board.task_dir(task_id)
        bundle_file = task_dir / "reviews" / "round-001" / "bundle.json"
        self.assertEqual(
            feedback["defects"][0]["summary"], "round 1 defect"
        )
        self.assertEqual(
            feedback["bundle_path"], "reviews/round-001/bundle.json"
        )
        self.assertEqual(
            feedback["bundle_sha256"], sha256_hex(bundle_file.read_bytes())
        )
        history = self.board.get_history(task_id)
        r1_id = next(
            record["payload"]["artifact_id"]
            for record in history
            if record["event"] == "SUBMIT_ARTIFACT"
            and record["payload"].get("round") == 1
        )
        r1_artifact = self.board.get_artifact(task_id, r1_id)
        self.assertEqual(
            feedback["previous_artifact"],
            {
                "artifact_id": r1_id,
                "branch": r1_artifact["workspace"]["branch"],
                "commit_sha": r1_artifact["workspace"]["commit_sha"],
                "repo_root": str(self.repo),
                "base_commit": self.base,
            },
        )
        verdict = feedback["verdict"]
        self.assertIsNotNone(verdict)
        self.assertEqual(verdict["stage"], "verify")
        self.assertEqual(verdict["exit_code"], 1)
        self.assertEqual(verdict["result"], "BLOCK")
        self.assertIn("lens lens-1 blocked", verdict["reason"])
        self.assertTrue(verdict["checks"])
        gate_logs = feedback["gate_logs"]
        self.assertEqual(len(gate_logs), 1)
        log_entry = gate_logs[0]
        self.assertEqual(log_entry["check_id"], "lens-1")
        self.assertEqual(log_entry["exit_code"], 1)
        self.assertEqual(log_entry["path"], "reviews/round-001/lens-1.json")
        log_file = task_dir / log_entry["path"]
        self.assertEqual(
            log_entry["sha256"], sha256_hex(log_file.read_bytes())
        )
        self.assertIn("round 1 defect", log_entry["tail"])
        feedback_file = task_dir / feedback["feedback_path"]
        self.assertEqual(
            feedback["feedback_path"], "collab/round-002/feedback.json"
        )
        self.assertTrue(feedback_file.is_file())
        feedback_bytes = feedback_file.read_bytes()
        self.assertEqual(
            feedback["feedback_bundle_sha256"], sha256_hex(feedback_bytes)
        )
        serialized = json.loads(feedback_bytes.decode("utf-8"))
        self.assertNotIn("feedback_bundle_sha256", serialized)
        self.assertEqual(serialized["feedback_path"], feedback["feedback_path"])
        self.assertEqual(serialized["previous_artifact"], feedback["previous_artifact"])
        submit_events = [
            record for record in history if record["event"] == "SUBMIT_ARTIFACT"
        ]
        r1_submit = next(
            r for r in submit_events if r["payload"].get("round") == 1
        )
        r2_submit = next(
            r for r in submit_events if r["payload"].get("round") == 2
        )
        self.assertNotIn("feedback_bundle_sha256", r1_submit["payload"])
        self.assertEqual(
            r2_submit["payload"]["feedback_bundle_sha256"],
            sha256_hex(feedback_bytes),
        )
        # State and artifact schemas remain valid without new fields.
        current = self.board.get_task(task_id)
        self.assertNotIn("feedback", current)
        validate_state(current)
        artifact = self.board.get_artifact(
            task_id, state["active_artifact_id"]
        )
        self.assertNotIn("feedback", artifact)
        validate_artifact(artifact)
        self.assertNotIn("feedback_bundle_sha256", artifact)

    def test_high_speed_feedback_revised_artifact_stale_bundle_with_gate_failure(self):
        task_id = "task-hs-feedback-stale-bundle"
        self.create_task(
            task_id,
            commands=[
                {
                    "id": "no-bad-patch",
                    "command": (
                        "test -f app.txt && "
                        "{ test ! -f docs/bad.txt || "
                        "{ echo STALE_BUNDLE_GATE_FAIL; exit 1; }; }"
                    ),
                }
            ],
        )
        profile = make_profile(
            lenses=[
                {
                    "id": "lens-1",
                    "bot": "lens-1",
                    "mode": DIRECT_PATCH,
                    "scope_globs": ["docs/**"],
                    "allowed_patch_globs": ["docs/**"],
                }
            ]
        )
        seen_feedback: list[dict] = []

        def developer(ctx):
            round_num = ctx["state"]["round"]
            if round_num == 2:
                seen_feedback.append(copy.deepcopy(ctx["state"].get("feedback")))
            repo = Path(ctx["spec"]["workspace"]["repo_root"])
            base = ctx["spec"]["workspace"]["base_commit"]
            branch = f"dev-{ctx['task']}-r{round_num}"
            commit, changed = make_commit(
                repo, base, branch, {"app.txt": f"round {round_num}\n"}
            )
            return make_artifact(
                ctx["task"], round_num, repo, base, branch, commit, changed
            )

        def lens(ctx):
            if ctx["state"]["round"] == 1:
                patch = make_patch_text(
                    self.repo,
                    ctx["artifact"]["workspace"]["commit_sha"],
                    {"docs/bad.txt": "bad\n"},
                    "hs-stale",
                )
                return make_lens_output(
                    ctx["state"]["lens"]["role_id"], patch_diff=patch
                )
            return make_lens_output(ctx["state"]["lens"]["role_id"])

        adapter = CollabAdapter(developer=developer, lens=lens)
        runner = HighSpeedRunner(self.board, adapter, profile)
        state = runner.run(task_id)
        self.assertEqual(state["state"], "DONE")
        self.assertEqual(len(seen_feedback), 1)
        feedback = seen_feedback[0]
        task_dir = self.board.task_dir(task_id)
        history = self.board.get_history(task_id)
        revised_id = next(
            record["payload"]["artifact_id"]
            for record in history
            if record["event"] == "ARTIFACT_REVISED"
            and record["payload"].get("round") == 1
        )
        revised_artifact = self.board.get_artifact(task_id, revised_id)
        self.assertEqual(
            feedback["previous_artifact"]["artifact_id"], revised_id
        )
        self.assertEqual(
            feedback["previous_artifact"]["commit_sha"],
            revised_artifact["workspace"]["commit_sha"],
        )
        # The old round-1 bundle reviewed the pre-patch artifact, so it is stale.
        self.assertEqual(feedback["defects"], [])
        self.assertIsNone(feedback["bundle_path"])
        self.assertIsNone(feedback["bundle_sha256"])
        verdict = feedback["verdict"]
        self.assertIsNotNone(verdict)
        self.assertEqual(verdict["stage"], "gate")
        self.assertEqual(verdict["exit_code"], 1)
        self.assertEqual(verdict["result"], "BLOCK")
        self.assertIn("check no-bad-patch failed", verdict["reason"])
        gate_logs = feedback["gate_logs"]
        self.assertEqual(len(gate_logs), 1)
        log_entry = gate_logs[0]
        self.assertEqual(log_entry["check_id"], "no-bad-patch")
        self.assertIn("STALE_BUNDLE_GATE_FAIL", log_entry["tail"])
        log_file = task_dir / log_entry["path"]
        self.assertTrue(log_file.resolve().is_relative_to(task_dir.resolve()))
        self.assertEqual(
            log_entry["sha256"], sha256_hex(log_file.read_bytes())
        )
        feedback_file = task_dir / feedback["feedback_path"]
        feedback_bytes = feedback_file.read_bytes()
        self.assertEqual(
            feedback["feedback_bundle_sha256"], sha256_hex(feedback_bytes)
        )
        r2_submit = next(
            record
            for record in history
            if record["event"] == "SUBMIT_ARTIFACT"
            and record["payload"].get("round") == 2
        )
        self.assertEqual(
            r2_submit["payload"]["feedback_bundle_sha256"],
            sha256_hex(feedback_bytes),
        )

    def test_high_speed_gate_failure_no_bundle_feedback(self):
        task_id = "task-hs-feedback-gate"
        self.create_task(
            task_id,
            commands=[
                {
                    "id": "need-app",
                    "command": (
                        "test -f app.txt || "
                        "{ echo GATE_FAIL_MARKER; exit 1; }"
                    ),
                }
            ],
        )
        profile = make_profile()
        seen_feedback: list[dict] = []

        def developer(ctx):
            round_num = ctx["state"]["round"]
            if round_num == 2:
                seen_feedback.append(copy.deepcopy(ctx["state"].get("feedback")))
            repo = Path(ctx["spec"]["workspace"]["repo_root"])
            base = ctx["spec"]["workspace"]["base_commit"]
            branch = f"dev-{ctx['task']}-r{round_num}"
            files = (
                {"app.txt": "fixed\n"}
                if round_num == 2
                else {"other.txt": "no app yet\n"}
            )
            commit, changed = make_commit(repo, base, branch, files)
            return make_artifact(
                ctx["task"], round_num, repo, base, branch, commit, changed
            )

        adapter = CollabAdapter(developer=developer)
        runner = HighSpeedRunner(self.board, adapter, profile)
        state = runner.run(task_id)
        self.assertEqual(state["state"], "DONE")
        self.assertEqual(len(seen_feedback), 1)
        feedback = seen_feedback[0]
        task_dir = self.board.task_dir(task_id)
        self.assertEqual(feedback["defects"], [])
        self.assertIsNone(feedback["bundle_path"])
        self.assertIsNone(feedback["bundle_sha256"])
        verdict = feedback["verdict"]
        self.assertIsNotNone(verdict)
        self.assertEqual(verdict["stage"], "gate")
        self.assertEqual(verdict["exit_code"], 1)
        self.assertEqual(verdict["result"], "BLOCK")
        self.assertIn("check need-app failed", verdict["reason"])
        gate_logs = feedback["gate_logs"]
        self.assertEqual(len(gate_logs), 1)
        log_entry = gate_logs[0]
        self.assertEqual(log_entry["check_id"], "need-app")
        self.assertEqual(log_entry["exit_code"], 1)
        self.assertIn("GATE_FAIL_MARKER", log_entry["tail"])
        log_file = task_dir / log_entry["path"]
        self.assertTrue(log_file.resolve().is_relative_to(task_dir.resolve()))
        self.assertEqual(
            log_entry["sha256"], sha256_hex(log_file.read_bytes())
        )
        history = self.board.get_history(task_id)
        r1_submit = next(
            record
            for record in history
            if record["event"] == "SUBMIT_ARTIFACT"
            and record["payload"].get("round") == 1
        )
        self.assertEqual(
            feedback["previous_artifact"]["artifact_id"],
            r1_submit["payload"]["artifact_id"],
        )
        self.assertEqual(
            feedback["previous_artifact"]["commit_sha"],
            self.board.get_artifact(
                task_id, r1_submit["payload"]["artifact_id"]
            )["workspace"]["commit_sha"],
        )
        feedback_file = task_dir / feedback["feedback_path"]
        feedback_bytes = feedback_file.read_bytes()
        self.assertEqual(
            feedback["feedback_bundle_sha256"], sha256_hex(feedback_bytes)
        )
        r2_submit = next(
            record
            for record in history
            if record["event"] == "SUBMIT_ARTIFACT"
            and record["payload"].get("round") == 2
        )
        self.assertEqual(
            r2_submit["payload"]["feedback_bundle_sha256"],
            sha256_hex(feedback_bytes),
        )

    def test_high_speed_feedback_missing_verdict_backcompat_and_tamper(self):
        task_id = "task-hs-feedback-compat"
        self.create_task(task_id)
        adapter = CollabAdapter()
        runner = HighSpeedRunner(self.board, adapter, make_profile())
        state = runner.run(task_id)
        self.assertEqual(state["state"], "DONE")
        task_dir = self.board.task_dir(task_id)
        feedback = runner._load_feedback(task_id, {"round": 2})
        self.assertIsNotNone(feedback)
        # Missing last_verdict_id in the supplied state: skip verdict/logs.
        self.assertIsNone(feedback["verdict"])
        self.assertEqual(feedback["gate_logs"], [])
        self.assertEqual(feedback["defects"], [])
        self.assertEqual(
            feedback["bundle_path"], "reviews/round-001/bundle.json"
        )
        bundle_file = task_dir / "reviews" / "round-001" / "bundle.json"
        self.assertEqual(
            feedback["bundle_sha256"], sha256_hex(bundle_file.read_bytes())
        )
        self.assertEqual(
            feedback["previous_artifact"]["artifact_id"],
            "art-task-hs-feedback-compat-r1",
        )
        feedback_file = task_dir / feedback["feedback_path"]
        self.assertEqual(
            feedback["feedback_bundle_sha256"],
            sha256_hex(feedback_file.read_bytes()),
        )
        # A tampered bundle still raises IntegrityError with no last_verdict_id.
        bundle = json.loads(bundle_file.read_text(encoding="utf-8"))
        bundle["artifact_id"] = "art-tampered-feedback"
        atomic_write_bytes(bundle_file, canonical_bytes(bundle))
        with self.assertRaises(IntegrityError):
            runner._load_feedback(task_id, {"round": 2})

# ---------------------------------------------------------------------- adapter/brief/misc


class AdapterBriefTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="ab-adapter-test-")
        self.tmp = Path(self._tmp.name)

    def tearDown(self):
        self._tmp.cleanup()

    def test_brief_max_chars_small_and_default_identical(self):
        long_text = format_brief("BLOCKED_FOR_HUMAN", "task-abc", "reason " * 50)
        self.assertEqual(len(long_text), 148)
        self.assertTrue(long_text.endswith("…"))
        for max_chars in (1, 2, 3, 5, 10, 50, 149, 150):
            text = format_brief(
                "BLOCKED_FOR_HUMAN", "task-abc", "reason " * 50, max_chars=max_chars
            )
            self.assertLessEqual(len(text), max_chars)
            if max_chars == 1:
                self.assertFalse(text.endswith("…"))
            elif len(text) == max_chars:
                self.assertTrue(text.endswith("…"))
        for bad in (0, -1, 151, True, "10", 10.0):
            with self.assertRaises(ValidationError):
                format_brief("DONE", "task-abc", None, max_chars=bad)

    def test_cli_adapter_lens_process_tracker_and_dedupe(self):
        outbox = self.tmp / "outbox.jsonl"
        script = self.tmp / "lens_probe.py"
        result_file = self.tmp / "lens_payload.json"
        script.write_text(
            "import json, os, sys\n"
            "payload = json.load(sys.stdin)\n"
            f"open({str(result_file)!r}, 'w', encoding='utf-8').write(json.dumps({{'payload': payload, 'cwd': os.getcwd(), 'token': os.environ.get('AGENT_BLACKBOARD_PROCESS_TOKEN')}}))\n"
            "print(json.dumps({'ok': True}))\n",
            encoding="utf-8",
        )
        task_id = "task-cli-lens"
        board = Board(self.tmp / "board", clock=fixed_clock)
        repo = self.tmp / "repo"
        base = init_repo(repo)
        board.create_task(make_spec(task_id, repo, base))

        class Tracker:
            def __init__(self):
                self.registered = []
                self.unregistered = []

            def register_process(self, task_id, pid, *, pgid=None, start_time=None, token=None):
                self.registered.append((task_id, pid, pgid, start_time, token))

            def unregister_process(self, task_id, pid):
                self.unregistered.append((task_id, pid))

        tracker = Tracker()
        sandbox = self.tmp / "sandbox"
        sandbox.mkdir()
        adapter = CLIAdapter(
            lens_cmd=[sys.executable, str(script)],
            outbox_path=outbox,
            process_tracker=tracker,
            timeout=30,
        )
        state = {
            "round": 1,
            "state": "VERIFYING",
            "lens": {"role_id": "lens-1", "mode": VERDICT_ONLY},
            "producer_session_id": "sess",
        }
        spec = {"workspace": {"repo_root": str(repo)}}
        artifact = make_artifact(
            task_id, 1, repo, base, "dev", "2" * 40, [], summary="secret summary"
        )
        result = adapter.spawn_subagent(
            "lens",
            task=task_id,
            state=state,
            attempt_id="att-x",
            sandbox_dir=str(sandbox),
            spec=spec,
            artifact=artifact,
        )
        self.assertEqual(result, {"ok": True})
        recorded = json.loads(result_file.read_text(encoding="utf-8"))
        self.assertEqual(recorded["payload"]["role"], "lens")
        self.assertEqual(Path(recorded["cwd"]).resolve(), sandbox.resolve())
        self.assertNotIn("summary", recorded["payload"]["artifact"])
        self.assertEqual(recorded["payload"]["state"]["lens"]["role_id"], "lens-1")
        self.assertTrue(recorded["token"])
        self.assertEqual(len(tracker.registered), 1)
        self.assertEqual(tracker.registered[0][0], task_id)
        self.assertIsNotNone(tracker.registered[0][3])
        self.assertEqual(len(tracker.unregistered), 1)

        # Outbox dedupe by event_id.
        notify_state = {"task_id": task_id, "state": "DONE"}
        adapter.notify_human("evt-1", task_id, notify_state, "brief 1")
        adapter.notify_human("evt-1", task_id, notify_state, "brief 1")
        adapter.notify_human("evt-2", task_id, notify_state, "brief 2")
        lines = outbox.read_text(encoding="utf-8").splitlines()
        self.assertEqual(len(lines), 2)
        self.assertEqual(
            [json.loads(line)["event_id"] for line in lines], ["evt-1", "evt-2"]
        )

        # notify_cmd durable ledger dedupes across adapters/restarts.
        counter_file = self.tmp / "notify_calls.txt"
        notify_script = self.tmp / "notify_count.py"
        notify_script.write_text(
            "import sys\n"
            "sys.stdin.read()\n"
            f"open({str(counter_file)!r}, 'a', encoding='utf-8').write('call\\n')\n",
            encoding="utf-8",
        )
        cmd_outbox = self.tmp / "cmd-outbox.jsonl"
        adapter_cmd = CLIAdapter(
            notify_cmd=[sys.executable, str(notify_script)],
            outbox_path=cmd_outbox,
        )
        adapter_cmd.notify_human("evt-cmd", task_id, notify_state, "b")
        adapter_cmd.notify_human("evt-cmd", task_id, notify_state, "b")
        adapter_cmd2 = CLIAdapter(
            notify_cmd=[sys.executable, str(notify_script)],
            outbox_path=cmd_outbox,
        )
        adapter_cmd2.notify_human("evt-cmd", task_id, notify_state, "b")
        adapter_cmd2.notify_human("evt-other", task_id, notify_state, "b")
        self.assertEqual(
            counter_file.read_text(encoding="utf-8").splitlines(),
            ["call", "call"],
        )
        self.assertTrue(adapter_cmd.ledger_path.is_file())

    def test_cli_notify_ledger_after_success_and_process_tracking(self):
        counter_file = self.tmp / "notify_attempts.txt"
        result_file = self.tmp / "notify_result.json"
        script = self.tmp / "notify_fail_once.py"
        script.write_text(
            "import json, os, sys\n"
            "payload = json.load(sys.stdin)\n"
            f"counter = {str(counter_file)!r}\n"
            "n = int(open(counter, encoding='utf-8').read()) if os.path.exists(counter) else 0\n"
            "open(counter, 'w', encoding='utf-8').write(str(n + 1))\n"
            "if n == 0:\n"
            "    sys.stderr.write('first failure\\n')\n"
            "    sys.exit(1)\n"
            f"open({str(result_file)!r}, 'w', encoding='utf-8').write(json.dumps({{'token': os.environ.get('AGENT_BLACKBOARD_PROCESS_TOKEN'), 'task_id': payload.get('task_id')}}))\n",
            encoding="utf-8",
        )

        class Tracker:
            def __init__(self):
                self.registered = []
                self.unregistered = []

            def register_process(
                self, task_id, pid, *, pgid=None, start_time=None, token=None
            ):
                self.registered.append((task_id, pid, pgid, start_time, token))

            def unregister_process(self, task_id, pid):
                self.unregistered.append((task_id, pid))

        tracker = Tracker()
        adapter = CLIAdapter(
            notify_cmd=[sys.executable, str(script)],
            outbox_path=self.tmp / "notify-outbox.jsonl",
            process_tracker=tracker,
            timeout=30,
        )
        state = {"task_id": "task-notify", "state": "DONE"}
        with self.assertRaises(RuntimeError):
            adapter.notify_human("evt-fail", "task-notify", state, "brief")
        if adapter.ledger_path.exists():
            self.assertEqual(
                adapter.ledger_path.read_text(encoding="utf-8").strip(), ""
            )
        adapter.notify_human("evt-fail", "task-notify", state, "brief")
        adapter.notify_human("evt-fail", "task-notify", state, "brief")
        self.assertEqual(
            counter_file.read_text(encoding="utf-8").strip(), "2"
        )
        recorded = json.loads(result_file.read_text(encoding="utf-8"))
        self.assertEqual(recorded["task_id"], "task-notify")
        self.assertTrue(recorded["token"])
        self.assertEqual(len(tracker.registered), 2)
        self.assertEqual(tracker.registered[-1][0], "task-notify")
        self.assertEqual(tracker.registered[-1][4], recorded["token"])
        self.assertEqual(len(tracker.unregistered), 2)
        rows = [
            json.loads(line)
            for line in adapter.ledger_path.read_text(encoding="utf-8").splitlines()
        ]
        self.assertEqual([row["event_id"] for row in rows], ["evt-fail"])

    def test_source_files_lf_no_bom(self):
        extensions_root = ROOT
        allowed_suffixes = {".py", ".sh", ".json", ".jsonl", ".md", ".yaml", ".yml", ".txt"}
        problems = []
        for path in sorted(extensions_root.rglob("*")):
            if not path.is_file() or ".git" in path.parts or "__pycache__" in path.parts:
                continue
            if path.suffix not in allowed_suffixes and path.name not in {".gitattributes", ".gitignore", "LICENSE"}:
                continue
            data = path.read_bytes()
            if data.startswith(b"\xef\xbb\xbf"):
                problems.append(f"{path}: BOM")
            if b"\r" in data:
                problems.append(f"{path}: CRLF/CR")
            try:
                data.decode("utf-8")
            except UnicodeDecodeError:
                problems.append(f"{path}: not UTF-8")
        self.assertEqual(problems, [])


if __name__ == "__main__":
    unittest.main()
