#!/usr/bin/env python3
"""Mutation check: every seeded worktree safety fault must make tests fail.

Each mutation edits a copy of extensions/wt.manage/wt_manage.py in a temporary
repository copy and runs the focused test pattern that covers the rule.  A
surviving mutation means a safety rule can be removed without any test
noticing.

    python3 extensions/wt.manage/tests/mutation-wt-manage.py
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[2]
TARGET_REL = Path("extensions") / "wt.manage" / "wt_manage.py"

MUTANTS = [
    (
        "close clean check disabled",
        "test_close_rejects_dirty_and_unmerged",
        '''    if not proc.stdout.strip():
        return''',
        '''    if True:
        return''',
    ),
    (
        "close ancestry check disabled",
        "test_close_rejects_dirty_and_unmerged",
        '''    if not merged:
        raise WtError(
            1,
            f"worktree HEAD is not merged into {default_branch}; "
            "merge first or use --abort",
        )''',
        '''    if False:
        raise WtError(
            1,
            f"worktree HEAD is not merged into {default_branch}; "
            "merge first or use --abort",
        )''',
    ),
    (
        "main checkout dirty guard disabled",
        "test_open_rejects_dirty_or_wrong_branch_main",
        '''    if status.stdout.strip():
        raise WtError(1, f"main checkout is dirty: {default_branch} working tree must be clean")''',
        '''    if False:
        raise WtError(1, f"main checkout is dirty: {default_branch} working tree must be clean")''',
    ),
    (
        "AM doctor non-zero exit accepted",
        "test_am_no_attach_fallback_calls_doctor",
        '''    if proc.returncode != 0:
        code = 1 if proc.returncode == 1 else 2
        raise WtError(
            code,
            f"am {label} failed (exit {proc.returncode}): {_detail(proc)}",
        )''',
        '''    if False:
        code = 1 if proc.returncode == 1 else 2
        raise WtError(
            code,
            f"am {label} failed (exit {proc.returncode}): {_detail(proc)}",
        )''',
    ),
    (
        "bootstrap link ignore check disabled",
        "test_bootstrap_links_reject_unignored_and_cleanup",
        '''        ignored = _git(["check-ignore", "-q", "--", target], cwd=dest)
        if ignored.returncode != 0:
            raise WtError(
                1, f"bootstrap link target is not ignored by git: {target}"
            )''',
        '''        ignored = _git(["check-ignore", "-q", "--", target], cwd=dest)
        if False:
            raise WtError(
                1, f"bootstrap link target is not ignored by git: {target}"
            )''',
    ),
    (
        "close deterministic lease path validation disabled",
        "test_close_rejects_tampered_foreign_lease_path",
        '''            if _norm_path(lease["path"]) != _norm_path(expected_path):
                raise WtError(
                    1,
                    f"lease path does not match deterministic path {expected_path}: "
                    f"{lease['path']}",
                )''',
        '''            if False:
                raise WtError(
                    1,
                    f"lease path does not match deterministic path {expected_path}: "
                    f"{lease['path']}",
                )''',
    ),
    (
        "doctor wild worktree detection disabled",
        "test_doctor_clean_and_wild_detection",
        '''            if matched is None:
                issues.append(
                    f"wild_worktree: project={project} path={entry['path']}"
                )''',
        '''            if False:
                issues.append(
                    f"wild_worktree: project={project} path={entry['path']}"
                )''',
    ),
    (
        "main refresh dirty guard disabled",
        "test_refresh_main_diverged_and_dirty_skips",
        '''    if status.returncode != 0 or status.stdout.strip():
        warnings.append("main checkout is dirty; skipped refresh")
        return "skipped", warnings''',
        '''    if False:
        warnings.append("main checkout is dirty; skipped refresh")
        return "skipped", warnings''',
    ),
    (
        "main refresh strict ancestor guard disabled",
        "test_refresh_main_diverged_and_dirty_skips",
        '''    if not head_is_ancestor:
        warnings.append(
            f"main checkout has diverged from {remote_ref}; skipped refresh"
        )
        return "skipped", warnings''',
        '''    if False:
        warnings.append(
            f"main checkout has diverged from {remote_ref}; skipped refresh"
        )
        return "skipped", warnings''',
    ),
    (
        "AM 0.6.2 attach --local call skipped",
        "test_am_062_open_attach_only_and_rollback_on_failure",
        '''        proc = _am_exec(
            am_bin,
            ["attach", "--repo", str(dest), "--local", "--json"],
            label="attach",
        )
        return _am_attach_check_json(proc)''',
        '''        return []''',
    ),
    (
        "AM attach mount failure predicate disabled",
        "test_am_attach_process_json_mismatch_and_mount_failures",
        '''            if host_status == "error" or host_exit != 0:''',
        '''            if False:''',
    ),
    (
        "AM attach exit code non-weakening disabled",
        "test_am_attach_process_json_mismatch_and_mount_failures",
        '''        json_exit = exit_code
    reported_exit = max(proc.returncode, json_exit)

    git_hook = parsed.get("git_hook")''',
        '''        json_exit = exit_code
    reported_exit = json_exit

    git_hook = parsed.get("git_hook")''',
    ),
    (
        "AM status topology blocking flags disabled",
        "test_am_062_close_status_fallback",
        '''    if (
        flags["bare"] is True
        or flags["prunable"] is True
        or flags["clean"] is False
        or flags["unlanded"] is True
    ):''',
        '''    if False:''',
    ),
    (
        "AM status malformed topology fail-closed disabled",
        "test_am_062_close_status_fallback",
        '''    topology = parsed.get("topology")
    if not isinstance(topology, dict):
        raise WtError(2, "am status payload is missing a topology object")''',
        '''    topology = parsed.get("topology")
    if not isinstance(topology, dict):
        topology = {
            "worktrees": [
                {
                    "path": str(path),
                    "bare": False,
                    "prunable": False,
                    "clean": True,
                    "unlanded": False,
                }
            ]
        }''',
    ),
    (
        "verify close base_sha guard disabled",
        "test_close_verify_head_guard_requires_abort",
        '''            head = _rev_parse(path, "HEAD")
            if head is None or head != lease["base_sha"]:
                raise WtError(
                    1,
                    "verify worktree HEAD differs from lease base_sha; "
                    "detached commits would be lost; pass --abort to "
                    "explicitly discard them",
                )''',
        '''            head = _rev_parse(path, "HEAD")
            if False:
                raise WtError(
                    1,
                    "verify worktree HEAD differs from lease base_sha; "
                    "detached commits would be lost; pass --abort to "
                    "explicitly discard them",
                )''',
    ),
    (
        "verify mode mapped to dev instead of readonly",
        "test_am_070_attach_flags_and_close_check_close",
        '''            am_mode = "readonly" if mode == "verify" else "dev"''',
        '''            am_mode = "dev"''',
    ),
    (
        "AM worktree check-close nonzero exit ignored",
        "test_am_070_attach_flags_and_close_check_close",
        '''        _am_check_json(proc, "worktree check-close")''',
        '''        pass''',
    ),
    (
        "refresh local ahead misreported as merge failure",
        "test_refresh_main_safe_remote_ff_local_ahead_and_diverged",
        '''    if target_is_ancestor:
        warnings.append(
            f"main checkout is ahead of {remote_ref}; skipped refresh"
        )
        return "skipped_local_ahead", warnings''',
        '''    if target_is_ancestor:
        warnings.append(
            f"main checkout is ahead of {remote_ref}; skipped refresh"
        )
        return "merge_failed", warnings''',
    ),
    (
        "Claude hook install change detection disabled",
        "test_hook_install_status_preserves_settings_and_is_idempotent",
        '''        if before != after:
            changed = True''',
        '''        if False:
            changed = True''',
    ),
    (
        "Claude hook install drops existing hooks",
        "test_hook_install_status_preserves_settings_and_is_idempotent",
        '''        kept.append(entry)
        after = json.dumps(kept, sort_keys=True)''',
        '''        kept = [entry]
        after = json.dumps(kept, sort_keys=True)''',
    ),
]


def _copy_repo(destination: Path) -> None:
    shutil.copytree(
        ROOT,
        destination,
        ignore=shutil.ignore_patterns(
            ".git",
            "__pycache__",
            "*.pyc",
            ".pytest_cache",
            ".mypy_cache",
            ".venv",
        ),
    )


def _run_tests(repo: Path, pattern: str | None) -> subprocess.CompletedProcess:
    command = [
        sys.executable,
        "-m",
        "unittest",
        "discover",
        "-s",
        "extensions/wt.manage/tests",
    ]
    if pattern:
        command += ["-k", pattern]
    command += ["-v"]
    return subprocess.run(
        command,
        cwd=str(repo),
        capture_output=True,
        text=True,
        timeout=300,
    )


def main() -> int:
    if os.name != "posix":
        print("mutation-wt-manage: skipped on non-POSIX host")
        return 0
    with tempfile.TemporaryDirectory(prefix="worktree-control-") as td:
        control_repo = Path(td) / "repo"
        _copy_repo(control_repo)
        control = _run_tests(control_repo, None)
        if control.returncode != 0:
            print("[CONTROL-ERROR] unmutated test suite is not green")
            print((control.stdout + control.stderr)[-3000:])
            return 1
        print("== control: unmutated suite is green")

    caught = 0
    total = len(MUTANTS)
    for item in MUTANTS:
        if len(item) == 5:
            name, pattern, old, new, target_rel = item
        else:
            name, pattern, old, new = item
            target_rel = TARGET_REL
        with tempfile.TemporaryDirectory(prefix="worktree-mutant-") as td:
            repo = Path(td) / "repo"
            _copy_repo(repo)
            target = repo / target_rel
            text = target.read_text(encoding="utf-8")
            if isinstance(old, tuple):
                pairs = list(zip(old, new))
            else:
                pairs = [(old, new)]
            setup_error = False
            for old_piece, new_piece in pairs:
                occurrences = text.count(old_piece)
                if occurrences != 1:
                    print(
                        f"[SETUP-ERROR] {name}: expected 1 occurrence, found {occurrences}"
                    )
                    setup_error = True
                    break
                text = text.replace(old_piece, new_piece, 1)
            if setup_error:
                continue
            target.write_text(text, encoding="utf-8")
            try:
                proc = _run_tests(repo, pattern)
            except subprocess.TimeoutExpired:
                print(f"[CAUGHT] {name} (timeout)")
                caught += 1
                continue
            if proc.returncode != 0:
                print(f"[CAUGHT] {name} (rc={proc.returncode}, pattern={pattern})")
                caught += 1
            else:
                print(f"[SURVIVED] {name} (pattern={pattern})")
                tail = (proc.stdout + proc.stderr)[-1500:]
                print(tail)
    print(f"mutants caught: {caught}/{total}")
    return 0 if caught == total else 1


if __name__ == "__main__":
    raise SystemExit(main())
