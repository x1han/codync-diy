#!/usr/bin/env python3
"""Mutation check: every seeded comm.manage guard fault must make tests fail.

Each mutation edits a copy of extensions/comm.manage/comm_manage.py in a
temporary repository copy and runs the focused test pattern that covers the
rule.  A surviving mutation means a guard rule can be removed without any test
noticing.

    python3 extensions/comm.manage/tests/mutation-comm-manage.py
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
TARGET_REL = Path("extensions") / "comm.manage" / "comm_manage.py"

MUTANTS = [
    (
        "length gate over-limit bypassed",
        "test_length_gate_boundaries",
        '''    over_limit = chars > MAX_MESSAGE_CHARS or nbytes > MAX_MESSAGE_BYTES''',
        '''    over_limit = False''',
    ),
    (
        "UTF-8 byte limit disabled",
        "test_length_gate_boundaries",
        '''    over_limit = chars > MAX_MESSAGE_CHARS or nbytes > MAX_MESSAGE_BYTES''',
        '''    over_limit = chars > MAX_MESSAGE_CHARS''',
    ),
    (
        "fallback file sha verification disabled",
        "test_length_gate_rejects_unverified_fallback",
        '''    if not matched:
        raise Blocked(
            "byte_limit",
            reason + " Fallback verification failed: " + "; ".join(errors),
        )''',
        '''    if False:
        raise Blocked(
            "byte_limit",
            reason + " Fallback verification failed: " + "; ".join(errors),
        )''',
    ),
    (
        "fallback marker validation disabled",
        "test_length_gate_rejects_unverified_fallback",
        '''    if not over_limit and not has_marker:
        return''',
        '''    if not over_limit:
        return''',
    ),
    (
        "fallback summary requirement disabled",
        "test_length_gate_rejects_unverified_fallback",
        '''    if not _meaningful(summary):''',
        '''    if False:''',
    ),
    (
        "fallback summary length limit disabled",
        "test_length_gate_rejects_unverified_fallback",
        '''    if len(summary) > MAX_SUMMARY_CHARS:''',
        '''    if False:''',
    ),
    (
        "MBE admin role routing disabled",
        "test_role_routing_mbe_with_lead",
        '''    if lead is not None and recipient == admin and caller != admin:''',
        '''    if False:''',
    ),
    (
        "escalation marker requirement disabled",
        "test_role_routing_mbe_with_lead",
        '''    return bool(ESCALATION_MARKER_RE.search(text))''',
        '''    return True''',
    ),
    (
        "escalation marker bypass disabled",
        "test_role_routing_mbe_with_lead",
        '''    return bool(ESCALATION_MARKER_RE.search(text))''',
        '''    return False''',
    ),
    (
        "cross-group isolation disabled",
        "test_cross_group_and_target_isolation",
        '''            if not primary or group_id != primary:''',
        '''            if False:''',
    ),
    (
        "unknown bot target isolation disabled",
        "test_cross_group_and_target_isolation",
        '''            if bot_id not in by_target:''',
        '''            if False:''',
    ),
    (
        "self target check disabled",
        "test_cross_group_and_target_isolation",
        '''            if caller_target is not None and bot_id == caller_target:''',
        '''            if False:''',
    ),
    (
        "thread group cross-group isolation disabled",
        "test_thread_group_ownership_and_cross_group",
        '''                if not primary or owner_group_id != primary:''',
        '''                if False:''',
    ),
    (
        "thread ownership fail-closed disabled",
        "test_thread_ownership_fail_closed_cases",
        '''            if _has_escalation_marker(text):
                continue
            raise Blocked(
                "thread_ownership",''',
        '''            if True:
                continue
            raise Blocked(
                "thread_ownership",''',
    ),
    (
        "thread bot ownership ignored",
        "test_thread_bot_ownership_and_role_routing",
        '''            if isinstance(owner, dict) and owner.get("kind") == "bot":''',
        '''            if False:''',
    ),
    (
        "thread role routing disabled",
        "test_thread_bot_ownership_and_role_routing",
        '''                _check_admin_routing(
                    caller, recipient, admin, lead, text, f"thread {target}"
                )''',
        '''                pass''',
    ),
    (
        "thread unknown target isolation disabled",
        "test_thread_bot_ownership_and_role_routing",
        '''                if owner_id not in by_target:''',
        '''                if False:''',
    ),
    (
        "escaped JSON task_id probe disabled",
        "test_structured_send_json_and_quoted_task_id",
        '''    raw_task_like = bool(
        TASK_ID_KEY_RE.search(text) or TASK_ID_KEY_RE.search(probe)
    )''',
        '''    raw_task_like = bool(TASK_ID_KEY_RE.search(text))''',
    ),
    (
        "nested JSON task_id parsing disabled",
        "test_structured_send_json_and_quoted_task_id",
        '''        elif isinstance(node, str) and depth < 5:''',
        '''        elif False:''',
    ),
    (
        "quoted Rule3 task_id key detection disabled",
        "test_structured_send_json_and_quoted_task_id",
        '''_TASK_KEY_PATTERN = (
    rf"""(?:["']{_TASK_KEY_CORE}["']|(?<![A-Za-z0-9_]){_TASK_KEY_CORE}(?![A-Za-z0-9_]))"""
)''',
        '''_TASK_KEY_PATTERN = rf"""(?<![A-Za-z0-9_]){_TASK_KEY_CORE}(?![A-Za-z0-9_])"""''',
    ),
    (
        "malformed JSON task_id fails open",
        "test_structured_send_json_and_quoted_task_id",
        '''    if json_like or nested_task_like:''',
        '''    if False:''',
    ),
    (
        "JSON task_id key extraction disabled",
        "test_structured_send_json_and_quoted_task_id",
        '''                if normalized == "taskid" and not has_task:''',
        '''                if False:''',
    ),
    (
        "JSON parsed handle decoding disabled",
        "test_structured_send_json_and_quoted_task_id",
        '''        return _check_handle(text, decoded_strings)''',
        '''        return _check_handle(text)''',
    ),
    (
        "structured send task_id validation disabled",
        "test_structured_send_json_and_quoted_task_id",
        '''    if not task_value or task_value.lower() in TASK_ID_PLACEHOLDERS:''',
        '''    if False:''',
    ),
    (
        "structured send goal validation disabled",
        "test_structured_send_json_and_quoted_task_id",
        '''    if not _meaningful(goal_value) or goal_value.lower() in TASK_ID_PLACEHOLDERS:''',
        '''    if False:''',
    ),
    (
        "structured send handle validation disabled",
        "test_structured_send_json_and_quoted_task_id",
        '''    if not has_handle:''',
        '''    if False:''',
    ),
    (
        "add_task handle validation disabled",
        "test_add_task_minimal_handle",
        '''    if not _extract_abs_paths(brief) and not SHA_ANCHOR_RE.search(brief):''',
        '''    if False:''',
    ),
    (
        "add_task folder absolute validation disabled",
        "test_add_task_minimal_handle",
        '''        if not folder.startswith("/"):''',
        '''        if False:''',
    ),
    (
        "add_task folder dotdot validation disabled",
        "test_add_task_minimal_handle",
        '''        if ".." in folder.split("/"):''',
        '''        if False:''',
    ),
    (
        "add_task folder control-character validation disabled",
        "test_add_task_minimal_handle",
        '''        if len(folder) > MAX_FOLDER_CHARS or "\\x00" in folder or _has_control(folder):''',
        '''        if len(folder) > MAX_FOLDER_CHARS or "\\x00" in folder:''',
    ),
    (
        "duplicate loop guard disabled",
        "test_loop_cooldown_and_rate_evaluation",
        '''        if (
            event["caller"] == caller
            and event["tool"] == tool
            and event["hash"] == signature
            and event["targets"] == sorted_targets
        ):''',
        '''        if False:''',
    ),
    (
        "per-target cooldown disabled",
        "test_loop_cooldown_and_rate_evaluation",
        '''    if tool == SEND_MESSAGE_TOOL:
        for event in reversed(kept):''',
        '''    if False:
        for event in reversed(kept):''',
    ),
    (
        "rate limit disabled",
        "test_loop_cooldown_and_rate_evaluation",
        '''    if len(recent) >= config["max_calls_per_window"]:''',
        '''    if False:''',
    ),
    (
        "guard state schema fail-closed disabled",
        "test_malformed_state_fails_closed",
        '''    if data.get("schema") != STATE_SCHEMA:
        raise CommError(2, f"guard state has unknown schema in {path}")''',
        '''    if False:
        raise CommError(2, f"guard state has unknown schema in {path}")''',
    ),
    (
        "profile comm override disabled",
        "test_defaults_profile_override_and_cli_precedence",
        '''        if name in profile_comm:
            return profile_comm[name]''',
        '''        if False:
            return profile_comm[name]''',
    ),
    (
        "CLI guard flag precedence disabled",
        "test_defaults_profile_override_and_cli_precedence",
        '''        if cli is not None:
            return cli''',
        '''        if False:
            return cli''',
    ),
    (
        "default cooldown changed",
        "test_defaults_profile_override_and_cli_precedence",
        '''DEFAULT_COOLDOWN_SECONDS = 0.0''',
        '''DEFAULT_COOLDOWN_SECONDS = 5.0''',
    ),
    (
        "default dedupe window changed",
        "test_defaults_profile_override_and_cli_precedence",
        '''DEFAULT_DEDUPE_WINDOW_SECONDS = 60.0''',
        '''DEFAULT_DEDUPE_WINDOW_SECONDS = 120.0''',
    ),
    (
        "hook install drops existing PreToolUse hooks",
        "test_hook_install_status_preserves_settings_and_is_idempotent",
        '''    kept = _strip_comm_entries(hooks.get("PreToolUse"))''',
        '''    kept = []''',
    ),
    (
        "hook install malformed PreToolUse check disabled",
        "test_hook_install_error_cases",
        '''    if "PreToolUse" in hooks and not isinstance(hooks["PreToolUse"], list):''',
        '''    if False:''',
    ),
    (
        "hook write error wrapping disabled",
        "test_hook_write_errors_are_controlled_and_handler_detection_is_token_based",
        '''        except (OSError, StoragePathError) as error:
            raise CommError(1, f"cannot update Claude settings {path}: {error}") from error
        status = "updated" if existed else "created"''',
        '''        except (OSError, StoragePathError):
            raise
        status = "updated" if existed else "created"''',
    ),
    (
        "handler detection whitespace tokenization disabled",
        "test_hook_write_errors_are_controlled_and_handler_detection_is_token_based",
        '''    return has_script and "hook" in tokens''',
        '''    return has_script and " hook " in command''',
    ),
    (
        "hook install change detection disabled",
        "test_hook_install_status_preserves_settings_and_is_idempotent",
        '''    changed = (not existed) or before != after''',
        '''    changed = not existed''',
    ),
    (
        "hook status installed detection disabled",
        "test_hook_install_status_preserves_settings_and_is_idempotent",
        '''    found = bool(handlers)''',
        '''    found = False''',
    ),
    (
        "hook status problems validation disabled",
        "test_hook_status_validates_installed_command_and_is_read_only",
        '''                elif detail["problems"]:''',
        '''                elif False:''',
    ),
    (
        "hook status codync-home check disabled",
        "test_hook_status_validates_installed_command_and_is_read_only",
        '''            if Path(home_arg).resolve() != resolved_home:''',
        '''            if False:''',
    ),
    (
        "hook status bot check disabled",
        "test_hook_status_validates_installed_command_and_is_read_only",
        '''        elif bot != expected_bot:''',
        '''        elif False:''',
    ),
    (
        "hook status script check disabled",
        "test_hook_status_validates_installed_command_and_is_read_only",
        '''        if not script_path.is_file():''',
        '''        if False:''',
    ),
    (
        "hook command wrong bot key",
        "test_hook_install_status_preserves_settings_and_is_idempotent",
        '''        "--bot",
        bot_key,''',
        '''        "--bot",
        "wrong-bot",''',
    ),
    (
        "hook command codync-home flag missing",
        "test_hook_install_status_preserves_settings_and_is_idempotent",
        '''        "--codync-home",
        str(home.resolve()),''',
        '''        "--wrong-home",
        str(home.resolve()),''',
    ),
    (
        "hook install backup before write disabled",
        "test_hook_install_status_preserves_settings_and_is_idempotent",
        '''            backup_path = atomic_exclusive_backup(path, original_bytes, mode=0o600)''',
        '''            backup_path = None''',
    ),
    (
        "hook uninstall backup before write disabled",
        "test_hook_uninstall_preserves_other_hooks_and_backs_up",
        '''        backup_path = atomic_exclusive_backup(path, original_bytes, mode=0o600)
        hooks["PreToolUse"] = remaining''',
        '''        backup_path = None
        hooks["PreToolUse"] = remaining''',
    ),
    (
        "hook uninstall preserves other hooks disabled",
        "test_hook_uninstall_preserves_other_hooks_and_backs_up",
        '''    remaining = _strip_comm_entries(entries)''',
        '''    remaining = []''',
    ),
    (
        "hook uninstall idempotence change detection disabled",
        "test_hook_uninstall_preserves_other_hooks_and_backs_up",
        '''    if before == after:
        return "unchanged", _comm_status(path, expected_bot, expected_home)''',
        '''    if False:
        return "unchanged", _comm_status(path, expected_bot, expected_home)''',
    ),
    (
        "hook run unexpected exception catch-all disabled",
        "test_hook_run_subprocess_probes_exit2_without_traceback",
        '''        print(
            "comm.manage error: unexpected hook failure "
            f"({type(error).__name__})",
            file=sys.stderr,
        )
        return 2''',
        '''        raise error''',
    ),
    (
        "hook run CommError exit 2 disabled",
        "test_hook_run_subprocess_probes_exit2_without_traceback",
        '''        if hook_run:
            return 2
        return error.code''',
        '''        if hook_run:
            return error.code
        return error.code''',
    ),
    (
        "audit record write disabled",
        "test_audit_records_allowed_blocked_and_errors",
        '''            os.write(fd, line.encode("utf-8"))''',
        '''            pass''',
    ),
    (
        "audit append failure swallowing disabled",
        "test_audit_failure_does_not_change_decision",
        '''    except Exception:
        return


def _run_hook_decision(''',
        '''    except Exception:
        raise


def _run_hook_decision(''',
    ),
    (
        "audit caller failure swallowing disabled",
        "test_audit_failure_does_not_change_decision",
        '''            try:
                _append_audit(home, state["caller"], state["rule"], state["blocked"])
            except Exception:
                pass''',
        '''            try:
                _append_audit(home, state["caller"], state["rule"], state["blocked"])
            except Exception:
                raise''',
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
            "benchmarks",
            "docs",
        ),
    )


def _run_tests(repo: Path, pattern: str | None) -> subprocess.CompletedProcess:
    command = [
        sys.executable,
        "-m",
        "unittest",
        "discover",
        "-s",
        "extensions/comm.manage/tests",
    ]
    if pattern:
        command += ["-k", pattern]
    command += ["-v"]
    return subprocess.run(
        command,
        cwd=str(repo),
        capture_output=True,
        text=True,
        timeout=120,
    )


def main() -> int:
    if os.name != "posix":
        print("mutation-comm-manage: skipped on non-POSIX host")
        return 0
    with tempfile.TemporaryDirectory(prefix="comm-control-") as td:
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
        name, pattern, old, new = item
        with tempfile.TemporaryDirectory(prefix="comm-mutant-") as td:
            repo = Path(td) / "repo"
            _copy_repo(repo)
            target = repo / TARGET_REL
            text = target.read_text(encoding="utf-8")
            occurrences = text.count(old)
            if occurrences != 1:
                print(
                    f"[SETUP-ERROR] {name}: expected 1 occurrence, found {occurrences}"
                )
                continue
            target.write_text(text.replace(old, new, 1), encoding="utf-8")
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
