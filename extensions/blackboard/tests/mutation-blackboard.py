"""Mutation check: every seeded source fault must make the test suite fail."""

from __future__ import annotations

import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
REPO_ROOT = ROOT.parents[1]

MUTANTS = [
    (
        "circuit breaker threshold off by one",
        "core/circuit_breaker.py",
        "if failed_rounds < max_failed_rounds:",
        "if failed_rounds <= max_failed_rounds:",
    ),
    (
        "gate failure does not increment failed_rounds",
        "core/board.py",
        '                    event = "GATE_FAIL"\n'
        '                    new_state["failed_rounds"] = old_state["failed_rounds"] + 1',
        '                    event = "GATE_FAIL"\n'
        '                    new_state["failed_rounds"] = old_state["failed_rounds"] + 0',
    ),
    (
        "update_spec guard disabled",
        "core/board.py",
        '            if old_state["state"] != "SPEC_READY":',
        "            if False:",
    ),
    (
        "history prev_hash always zeros",
        "core/board.py",
        '            "prev_hash": loaded["head"],',
        '            "prev_hash": ZERO_HASH,',
    ),
    (
        "frozen boundary check skipped",
        "core/gate_runner.py",
        "            if hits:",
        "            if False:",
    ),
    (
        "non-standard gate exit normalized to PASS",
        "core/gate_runner.py",
        "            else:\n"
        '                check["exit_code"] = 1\n'
        "                if return_code is None:",
        "            else:\n"
        '                check["exit_code"] = 0\n'
        "                if return_code is None:",
    ),
    (
        "repository path validation skipped",
        "core/validation.py",
        "def validate_repo_path(path: Any, field: str = \"path\", *, allow_dot: bool = False) -> str:\n"
        "    return _validate_relative_path(path, field, allow_dot=allow_dot)",
        "def validate_repo_path(path: Any, field: str = \"path\", *, allow_dot: bool = False) -> str:\n"
        "    return path",
    ),
    (
        "brief truncation disabled",
        "core/brief.py",
        "if len(text) > max_chars:",
        "if False:",
    ),
    (
        "child blocked propagation disabled",
        "core/board.py",
        '            if child_state["state"] == "BLOCKED_FOR_HUMAN":',
        "            if False:",
    ),
    (
        "notification pending not cleared",
        "core/board.py",
        '            new_state["notification"] = {**notification, "pending": False}',
        '            new_state["notification"] = {**notification, "pending": True}',
    ),
    (
        "outreach ledger duplicate check skipped",
        "adapters/codync_outreach_adapter.py",
        "                if event_id in seen:",
        "                if False:",
    ),
    (
        "fan-in merge conflict ignored",
        "core/dispatcher.py",
        "                if merge.returncode != 0:",
        "                if False:",
    ),
    (
        "parent task locks skip existing child locks",
        "core/board.py",
        "                child_ids = self._existing_child_lock_targets_locked(task_id)\n"
        "                with self._acquire_locks(child_ids):",
        "                child_ids = self._existing_child_lock_targets_locked(task_id)\n"
        "                with self._acquire_locks([]):",
    ),
    (
        "forged synthetic gate pass accepted",
        "core/validation.py",
        '            if checks[0]["exit_code"] not in (1, 2):',
        "            if False:",
    ),
    (
        "team profile transport true accepted",
        "core/team_profile.py",
        "        if value is True:",
        "        if False:",
    ),
    (
        "lens patch frozen boundary skipped",
        "core/lenses.py",
        "            if glob_match(pattern, path):",
        "            if False:",
    ),
    (
        "handoff from commander mismatch guard skipped",
        "core/task_control.py",
        '            if control["commander_id"] != from_id:',
        "            if False:",
    ),
    (
        "supersede cancellation fence skipped",
        "core/task_control.py",
        '                self.board._write_cancel_fence_locked(\n'
        '                    old_dir, "superseded", new_id, now_str\n'
        "                )",
        "                pass",
    ),
    (
        "lens review forced serial",
        "core/lenses.py",
        "        worker_count = min(len(validated_lenses), self.max_workers)",
        "        worker_count = 1",
    ),
    (
        "control task_id directory check skipped",
        "core/task_control.py",
        '    if control["task_id"] != tdir.name:\n'
        "        raise IntegrityError(\n"
        '            "control.json task_id does not match the task directory"\n'
        "        )",
        "    if False:\n"
        "        raise IntegrityError(\n"
        '            "control.json task_id does not match the task directory"\n'
        "        )",
    ),
    (
        "marker task_id directory check skipped",
        "core/task_control.py",
        '    if marker["task_id"] != task_dir.name:\n'
        "        raise IntegrityError(\n"
        '            "collab marker task_id does not match the task directory"\n'
        "        )",
        "    if False:\n"
        "        raise IntegrityError(\n"
        '            "collab marker task_id does not match the task directory"\n'
        "        )",
    ),
    (
        "history ahead reconciliation skipped",
        "core/task_control.py",
        '    if last_seq == control["history_seq"] + 1:\n'
        "        if reconcile:\n"
        "            control = _reconcile_control_history_ahead_locked(\n"
        "                tdir, control, last_seq, last_at\n"
        "            )",
        '    if last_seq == control["history_seq"] + 1:\n'
        "        if False:\n"
        "            control = _reconcile_control_history_ahead_locked(\n"
        "                tdir, control, last_seq, last_at\n"
        "            )",
    ),
    (
        "control history written before control document",
        "core/task_control.py",
        "        atomic_write_bytes(cpath, canonical_bytes(control))\n"
        "        _append_control_history_locked(\n"
        "            task_dir, seq, prev_hash, event, payload, now_str\n"
        "        )",
        "        _append_control_history_locked(\n"
        "            task_dir, seq, prev_hash, event, payload, now_str\n"
        "        )\n"
        "        atomic_write_bytes(cpath, canonical_bytes(control))",
    ),
    (
        "create_task parent cancellation fence skipped",
        "core/board.py",
        "                with self._acquire_locks([parent_id]):\n"
        "                    from . import task_control as tc\n"
        "\n"
        "                    parent_control = tc.load_control_optional(\n"
        "                        parent_dir, reconcile=True\n"
        "                    )\n"
        "                    self._check_cancel_fence_locked(parent_dir)",
        "                with self._acquire_locks([parent_id]):\n"
        "                    from . import task_control as tc\n"
        "\n"
        "                    parent_control = tc.load_control_optional(\n"
        "                        parent_dir, reconcile=True\n"
        "                    )\n"
        "                    pass",
    ),
    (
        "read-only parent reconcile bypass skipped",
        "core/board.py",
        "            if read_only and actor_id is None:",
        "            if False:",
    ),
    (
        "commit rollback skipped on mirror failure",
        "core/board.py",
        "        except Exception:\n"
        "            for path, data in snapshots.items():",
        "        except Exception:\n"
        "            for path, data in []:",
    ),
    (
        "review bundle exit2 precedence inverted",
        "core/lenses.py",
        "    expected_exit = 2 if has_exit2 else (1 if has_exit1 else 0)\n"
        "    expected_status = EXIT_RESULT_MAP[expected_exit]",
        "    expected_exit = 1 if has_exit1 else (2 if has_exit2 else 0)\n"
        "    expected_status = EXIT_RESULT_MAP[expected_exit]",
    ),
    (
        "branch name validation skipped",
        "core/lenses.py",
        "    branch = _validate_branch_name(branch)\n"
        "    if not isinstance(patches, list) or not patches:",
        "    pass\n"
        "    if not isinstance(patches, list) or not patches:",
    ),
    (
        "notify ledger written before command success",
        "adapters/cli_adapter.py",
        "                    self._run_notify_command(command, payload)\n"
        "                    self._append_ledger_row_locked(fd, event_id)",
        "                    self._append_ledger_row_locked(fd, event_id)\n"
        "                    self._run_notify_command(command, payload)",
    ),
    (
        "adapter tracker injection sentinel regression",
        "core/collaboration.py",
        '        if getattr(adapter, "process_tracker", None) is None:\n'
        "            adapter.process_tracker = self.control_store",
        '        if getattr(adapter, "process_tracker", "__missing__") is None:\n'
        "            adapter.process_tracker = self.control_store",
    ),
    (
        "lock ordering ignores parent-first constraint",
        "core/board.py",
        "        for tid in sorted(universe):\n"
        "            parent = parent_of.get(tid)\n"
        "            if parent is None:\n"
        "                ready.append(tid)\n"
        "            else:\n"
        "                children_of[parent].append(tid)",
        "        for tid in sorted(universe):\n"
        "            parent = parent_of.get(tid)\n"
        "            if parent is None:\n"
        "                ready.append(tid)\n"
        "            else:\n"
        "                ready.append(tid)",
    ),
    (
        "stale lead commander hard check skipped after handoff",
        "core/team_profile.py",
        '        if control is not None:\n'
        '            commander = control.get("commander_id") if isinstance(control, dict) else None\n'
        "            if not isinstance(control, dict) or commander != actor_id:",
        '        if control is not None:\n'
        '            commander = control.get("commander_id") if isinstance(control, dict) else None\n'
        "            if not isinstance(control, dict):",
    ),
    (
        "terminal_brief admin bypasses commander hard check",
        "core/team_profile.py",
        "    if action in LEAD_ACTIONS:\n"
        "        if control is not None:",
        '    if action in LEAD_ACTIONS and action != "terminal_brief":\n'
        "        if control is not None:",
    ),
    (
        "emergency admin actions allowed for lead",
        "core/team_profile.py",
        '    if role == "admin":\n'
        "        return True",
        '    if role == "admin" or action in EMERGENCY_ADMIN_ACTIONS:\n'
        "        return True",
    ),
    (
        "duplicate role identifier accepted",
        "core/team_profile.py",
        "        if ident in seen_identifiers:",
        "        if False:",
    ),
    (
        "lens bundle self-review session accepted",
        "core/lenses.py",
        '        if entry["session_id"] == bundle["producer_session_id"]:',
        "        if False:",
    ),
    (
        "lens runtime self-review session accepted",
        "core/lenses.py",
        '            if candidate["session_id"] == producer_session_id:',
        "            if False:",
    ),
    (
        "lens runtime self-review bot accepted",
        "core/lenses.py",
        '            if lens["bot"] == artifact["producer"]:',
        "            if False:",
    ),
    (
        "lens cached self-review guard skipped",
        "core/lenses.py",
        "                    output = self_review_guard(role_id, lens, copy.deepcopy(existing))",
        "                    output = copy.deepcopy(existing)",
    ),
    (
        "legacy lens bot skipped when also worker",
        "core/team_profile.py",
        "            if not any(existing == key for _, existing in lens_bots):",
        "            if key not in workers_by_id:",
    ),
    (
        "bundle self-review lens bot accepted",
        "core/collaboration.py",
        "            if isinstance(bot, str) and bot == producer:",
        "            if False:",
    ),
    (
        "bundle self-review synthetic marker check skipped",
        "core/collaboration.py",
        """                if entry.get("exit_code") != 2 or not verify_lens_self_review_exit2(
                    entry, task_dir
                ):""",
        """                if entry.get("exit_code") != 2:""",
    ),
    (
        "gate synthetic git add honors gitignore",
        "core/gate_runner.py",
        '        git("add", "-A", "-f")',
        '        git("add", "-A")',
    ),
    (
        "lens synthetic self-review session collision unguarded",
        "core/lenses.py",
        "            if session_id == producer_session_id:\n                digest = sha256_hex",
        "            if False:\n                digest = sha256_hex",
    ),
    (
        "gate git metadata opt-in ignored",
        "core/gate_runner.py",
        '                    git_metadata=bool(spec.get("gate_git_metadata", False)),',
        "                    git_metadata=False,",
    ),
    (
        "merge-back dirty worktree check skipped",
        "core/lenses.py",
        "    if dirty.stdout.strip():",
        "    if False:",
    ),
    (
        "merge-back commit_sha mismatch check skipped",
        "core/lenses.py",
        "    if commit_sha is not None and source_sha != commit_sha:",
        "    if False:",
    ),
    (
        "merge-back auto merge enabled implicitly",
        "core/collaboration.py",
        "        self.auto_merge_back = auto_merge_back",
        "        self.auto_merge_back = True",
    ),
    (
        "high-speed auto merge-back guard disabled",
        "core/collaboration.py",
        '        if self.auto_merge_back and refs and refs.get("branch"):',
        "        if False:",
    ),
    (
        "terminal notify skips commander fallback",
        "core/board.py",
        '            terminal_commander = (\n'
        '                control.get("terminal_commander_id") or control["commander_id"]\n'
        "            )",
        '            terminal_commander = control.get("terminal_commander_id")',
    ),
    (
        "pure control loader reconciles by default",
        "core/task_control.py",
        "    if not reconcile:\n"
        "        _read_fence_optional(tdir)\n"
        "        return control",
        "    if False:\n"
        "        _read_fence_optional(tdir)\n"
        "        return control",
    ),
    (
        "orphan control history ignored",
        "core/task_control.py",
        '    if marker is None and not cpath.is_file():\n'
        '        if hpath.is_file():\n'
        '            raise IntegrityError("control history exists without control.json")\n'
        "        return None",
        '    if marker is None and not cpath.is_file():\n'
        "        if False:\n"
        '            raise IntegrityError("control history exists without control.json")\n'
        "        return None",
    ),
    (
        "phase bundle loader ignores verified candidate path",
        "core/collaboration.py",
        "        bundle = load_review_bundle(\n"
        "            task_dir,\n"
        "            round_num,\n"
        "            verify_files=True,\n"
        "            bundle_path=bundle_file,\n"
        "        )",
        "        bundle = load_review_bundle(\n"
        "            task_dir,\n"
        "            round_num,\n"
        "            verify_files=True,\n"
        "        )",
    ),
    (
        "lens identifier whitespace accepted",
        "core/lenses.py",
        "            ch.isspace() or ord(ch) < 32 or ord(ch) == 0x7F",
        "            ord(ch) < 32 or ord(ch) == 0x7F",
    ),
    (
        "killpg trusts recorded pgid without pgrp check",
        "core/task_control.py",
        '            if stat is not None and safe_pgid(pgid) and stat["pgrp"] == pgid:\n'
        "                group_pgid = pgid\n"
        "                targets |= set(process_group_members(pgid))",
        "            if stat is not None and safe_pgid(pgid):\n"
        "                group_pgid = pgid\n"
        "                targets |= set(process_group_members(pgid))",
    ),
    (
        "bundle commit sha validation skipped",
        "core/collaboration.py",
        '        if bundle.get("commit_sha") != workspace["commit_sha"]:',
        "        if False:",
    ),
    (
        "bundle snapshot sha validation skipped",
        "core/collaboration.py",
        '        if bundle.get("snapshot_sha256") != sha256_hex(archive):',
        "        if False:",
    ),
    (
        "feedback skips previous artifact bundle validation",
        "core/collaboration.py",
        "        self._validate_bundle_artifact(task_id, bundle, prev_artifact_id)\n"
        "        return {",
        "        pass\n"
        "        return {",
    ),
    (
        "phase bundle missing checksum accepted",
        "core/collaboration.py",
        '        if not phase.get("bundle_sha256"):\n'
        '            raise IntegrityError("phase bundle sha256 binding is missing")\n'
        '        if sha256_hex(bundle_file.read_bytes()) != phase["bundle_sha256"]:\n'
        '            raise IntegrityError("phase bundle sha256 mismatch")',
        '        if phase.get("bundle_sha256") and (\n'
        '            sha256_hex(bundle_file.read_bytes()) != phase["bundle_sha256"]\n'
        '        ):\n'
        '            raise IntegrityError("phase bundle sha256 mismatch")',
    ),
    (
        "runtime profile shortcut trusted on disk load",
        "core/team_profile.py",
        "    return validate_team_profile(profile, allow_runtime=False)",
        "    return validate_team_profile(profile)",
    ),
    (
        "dead leader signals untrusted process group",
        "core/task_control.py",
        "                targets |= set(process_group_members(pgid)) & token_pids",
        "                targets |= set(process_group_members(pgid))",
    ),
    (
        "patch maintenance CLI misses validation error",
        "core/patch_maintenance.py",
        "    except ValidationError as exc:",
        "    except LookupError as exc:",
    ),
]


def _run_suite(repo_root: Path) -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, "-m", "unittest", "discover", "-s", "tests"],
        cwd=str(repo_root),
        capture_output=True,
        text=True,
        timeout=240,
    )


def main() -> int:
    baseline = _run_suite(ROOT)
    if baseline.returncode != 0:
        print("[BASELINE-FAILED] unmutated suite must pass before mutation run")
        print((baseline.stdout + baseline.stderr)[-4000:])
        return 2
    caught = 0
    total = len(MUTANTS)
    for name, rel_path, old, new in MUTANTS:
        with tempfile.TemporaryDirectory(prefix="agent-blackboard-mutant-") as td:
            dest = Path(td) / "repo"
            shutil.copytree(
                REPO_ROOT,
                dest,
                ignore=shutil.ignore_patterns(
                    ".git",
                    "__pycache__",
                    "*.pyc",
                    ".pytest_cache",
                    ".mypy_cache",
                    ".venv",
                ),
            )
            moved = {
                "core/team_profile.py": "core/profile.py",
                "core/brief.py": "core/protocol.py",
            }
            if rel_path in moved:
                target = dest / moved[rel_path]
            else:
                target = dest / "extensions" / "blackboard" / rel_path
            text = target.read_text(encoding="utf-8")
            occurrences = text.count(old)
            if occurrences != 1:
                print(
                    f"[SETUP-ERROR] {name}: expected 1 occurrence in {rel_path}, "
                    f"found {occurrences}"
                )
                continue
            mutated = text.replace(old, new, 1)
            target.write_bytes(mutated.encode("utf-8"))
            try:
                proc = _run_suite(dest / "extensions" / "blackboard")
            except subprocess.TimeoutExpired:
                print(f"[CAUGHT] {name} (timeout)")
                caught += 1
                continue
            if proc.returncode != 0:
                print(f"[CAUGHT] {name} (rc={proc.returncode})")
                caught += 1
            else:
                print(f"[SURVIVED] {name}")
                tail = (proc.stdout + proc.stderr)[-2000:]
                print(tail)
    print(f"mutants caught: {caught}/{total}")
    return 0 if caught == total else 1


if __name__ == "__main__":
    raise SystemExit(main())
