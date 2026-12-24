#!/usr/bin/env python3
"""Mutation check: every seeded core/projection fault must fail the tests.

Each mutation edits one target file in a temporary repository copy, runs the
focused test that covers the behavior, and expects a nonzero test exit code.
The unmutated root suite (and the focused mirror test) must be green first.

    python3 tests/mutation-core.py
"""

from __future__ import annotations

import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
MIRROR_TEST = "test_check_live_validates_active_group_mirrors"

# (name, test suite dir, unittest -k pattern, target relative path, old, new)
MUTANTS = [
    (
        "resource root falls back to filesystem parents[1]",
        "tests",
        "test_packaged_resources_resolve_from_zip_without_checkout",
        "core/projection.py",
        '        root = resources.files("core").parent',
        "        root = Path(__file__).resolve().parents[1]",
    ),
    (
        "deleted group mirrors included in active check",
        "extensions/bpc.manage/tests",
        MIRROR_TEST,
        "core/host.py",
        '        if not row["deleted"] and _is_group_mirror_row(row, bot_id)',
        "        if _is_group_mirror_row(row, bot_id)",
    ),
    (
        "malformed active group mirror accepted",
        "extensions/bpc.manage/tests",
        MIRROR_TEST,
        "core/host.py",
        '        if mirror["malformed"]:',
        "        if False:",
    ),
    (
        "active group mirror field drift ignored",
        "extensions/bpc.manage/tests",
        MIRROR_TEST,
        "core/host.py",
        "        if fields:",
        "        if False:",
    ),
    (
        "doctor treats untracked manifests as drift",
        "tests",
        "test_doctor_ok_and_untracked_vs_drift",
        "core/projection.py",
        """        if not isinstance(recorded, dict):
            lines.append(
                f"[untracked] manifest-hash:{name}: not recorded in state "
                f"(run codync-diy sync)"
            )
            untracked.append(name)""",
        """        if not isinstance(recorded, dict):
            record(
                1,
                f"manifest-hash:{name}",
                "untracked manifest treated as drift",
            )""",
    ),
    (
        "self-review marker path containment skipped",
        "tests",
        "test_protocol_exit_codes_and_self_review_marker",
        "core/protocol.py",
        """    try:
        target = (base / rel_path).resolve()
        target.relative_to(base)
    except (OSError, ValueError):
        return False""",
        """    try:
        target = (base / rel_path).resolve()
    except (OSError, ValueError):
        return False""",
    ),
    (
        "self-review marker sha mismatch accepted",
        "tests",
        "test_protocol_exit_codes_and_self_review_marker",
        "core/protocol.py",
        "    if hashlib.sha256(raw).hexdigest() != expected_sha.lower():",
        "    if False:",
    ),
    (
        "self-review entry exit_code check skipped",
        "tests",
        "test_protocol_exit_codes_and_self_review_marker",
        "core/protocol.py",
        '    if not isinstance(entry, dict) or entry.get("exit_code") != EXIT_UNDECIDABLE:',
        "    if not isinstance(entry, dict):",
    ),
    (
        "self-review marker full-schema validation skipped",
        "tests",
        "test_protocol_exit_codes_and_self_review_marker",
        "core/protocol.py",
        """    try:
        validate_lens_output(output)
    except ProtocolError:
        return False""",
        "    pass",
    ),
    (
        "sync lock acquisition skipped",
        "tests",
        "test_sync_lock_timeout_controlled_exit2_and_dry_run_no_lock",
        "core/projection.py",
        """    try:
        with file_lock(lock_path, timeout=SYNC_LOCK_TIMEOUT, name="codync sync"):
            return _command_sync_locked(args, codync_home)""",
        """    try:
        if True:
            return _command_sync_locked(args, codync_home)""",
    ),
    (
        "exclusive backup collision overwrites existing backup",
        "tests",
        "test_atomic_exclusive_backup_collision_mode_and_projection_wrapper",
        "core/storage.py",
        "                os.link(tmp_name, candidate)",
        "                Path(candidate).write_bytes(data)",
    ),
    (
        "projections state written before outputs",
        "tests",
        "test_sync_commit_order_state_last",
        "core/projection.py",
        """    state_path = codync_home / "diy" / "projections.json"
    state_bytes = pretty_json_bytes(state)

    if outreach_changed:""",
        """    state_path = codync_home / "diy" / "projections.json"
    state_bytes = pretty_json_bytes(state)
    atomic_write_bytes(state_path, state_bytes, 0o600)

    if outreach_changed:""",
    ),
    (
        "require-blackboard flag ignored",
        "tests",
        "test_blackboard_require_skip_and_v050_state_compatibility",
        "core/projection.py",
        '    effective = bool(require_blackboard) or ("blackboard" in data)',
        '    effective = "blackboard" in data',
    ),
    (
        "absent blackboard block treated as configured",
        "tests",
        "test_blackboard_require_skip_and_v050_state_compatibility",
        "core/projection.py",
        '    blackboard_configured = "blackboard" in profile',
        "    blackboard_configured = True",
    ),
    (
        "malformed blackboard transport accepted",
        "tests",
        "test_blackboard_require_skip_and_v050_state_compatibility",
        "core/profile.py",
        "        if value is True:",
        "        if False:",
    ),
    (
        "governance mode derivation ignores lead presence",
        "tests",
        "test_governance_mode_derivation",
        "core/profile.py",
        '    return "mbe_with_lead" if lead_ids else "single_admin"',
        '    return "single_admin"',
    ),
    (
        "audit admin hot-path ratio threshold disabled",
        "tests",
        "test_audit_io_admin_hot_path_warns_each_signal",
        "core/projection.py",
        "AUDIT_ADMIN_HOT_PATH_SHARE_THRESHOLD = 0.30",
        "AUDIT_ADMIN_HOT_PATH_SHARE_THRESHOLD = 0.99",
    ),
    (
        "audit private admin receipt warning disabled",
        "tests",
        "test_audit_io_private_receipt_warns_with_seq",
        "core/projection.py",
        '''    if seqs:
        return "WARN", f"count={len(seqs)} seqs={_audit_seqs(seqs)}", True''',
        '''    if False:
        return "WARN", f"count={len(seqs)} seqs={_audit_seqs(seqs)}", True''',
    ),
    (
        "audit main-chat heavy execute threshold disabled",
        "tests",
        "test_audit_io_main_chat_heavy_exec_and_write_ops",
        "core/projection.py",
        "AUDIT_MAIN_CHAT_EXEC_WARN_THRESHOLD = 5",
        "AUDIT_MAIN_CHAT_EXEC_WARN_THRESHOLD = 1000",
    ),
    (
        "audit main-chat write-op detection disabled",
        "tests",
        "test_audit_io_main_chat_heavy_exec_and_write_ops",
        "core/projection.py",
        "        if _command_is_write_op(command):",
        "        if False:",
    ),
    (
        "audit truncated group task detection disabled",
        "tests",
        "test_audit_io_group_task_truncated_artifact",
        "core/projection.py",
        """        is_truncated = (
            stripped.endswith("…")
            or stripped.endswith("...")
            or len(summary) >= AUDIT_TRUNCATED_SUMMARY_CHARS
        )""",
        "        is_truncated = False",
    ),
    (
        "audit group bot message byte threshold disabled",
        "tests",
        "test_audit_io_group_bot_msg_over_byte_limit",
        "core/projection.py",
        "AUDIT_GROUP_BOT_MSG_BYTES_THRESHOLD = 1800",
        "AUDIT_GROUP_BOT_MSG_BYTES_THRESHOLD = 2000",
    ),
    (
        "intake default non-human filter disabled",
        "tests",
        "test_intake_save_default_skips_tool_prefixes_and_malformed",
        "core/projection.py",
        """        if _intake_nonce_is_tool(nonce):
            return False""",
        """        if False:
            return False""",
    ),
    (
        "intake explicit tool post fail-closed check disabled",
        "tests",
        "test_intake_save_explicit_group_seq_and_failures",
        "core/projection.py",
        "    if isinstance(nonce, str) and _intake_nonce_is_tool(nonce):",
        "    if False:",
    ),
    (
        "intake byte-exact output adds a trailing newline",
        "tests",
        "test_intake_save_default_byte_exact_read_only_and_uuid_human",
        "core/projection.py",
        """    try:
        encoded = text.encode("utf-8")
    except UnicodeEncodeError as error:""",
        """    try:
        encoded = (text + "\\n").encode("utf-8")
    except UnicodeEncodeError as error:""",
    ),
    (
        "intake overwrite mismatch refusal disabled",
        "tests",
        "test_intake_save_out_path_relative_mode_idempotent_mismatch",
        "core/projection.py",
        """    if existing != data:
        raise CliError(2, "intake: target already exists with different content")""",
        """    if False:
        raise CliError(2, "intake: target already exists with different content")""",
    ),
    (
        "intake default host filter disabled",
        "tests",
        "test_intake_save_default_batch_after_completed_agent",
        "core/projection.py",
        """    if data.get("from") == "host":
        return False""",
        """    if False:
        return False""",
    ),
    (
        "intake explicit host fail-closed check disabled",
        "tests",
        "test_intake_save_explicit_group_seq_and_failures",
        "core/projection.py",
        """    if data.get("from") == "host":
        raise CliError(2, "intake: message is from host (refused)")""",
        """    if False:
        raise CliError(2, "intake: message is from host (refused)")""",
    ),
    (
        "intake completed-agent reset boundary disabled",
        "tests",
        "test_intake_save_default_batch_after_completed_agent",
        "core/projection.py",
        """                if _intake_is_completed_agent(data):
                    candidates = []""",
        """                if _intake_is_completed_agent(data):
                    pass""",
    ),
    (
        "intake pass agent treated as completed boundary",
        "tests",
        "test_intake_save_default_batch_after_completed_agent",
        "core/projection.py",
        """    if isinstance(text, str) and text.strip() == "(pass)":
        return False""",
        """    if False:
        return False""",
    ),
    (
        "intake heartbeat and stuck tool prefix filters disabled",
        "tests",
        "test_intake_save_default_batch_after_completed_agent",
        "core/projection.py",
        """    "outreach-heartbeat-",
    "outreach-stuck-",""",
        """    "outreach-heartbeat-disabled-",
    "outreach-stuck-disabled-",""",
    ),
    (
        "intake close tool prefix filter disabled",
        "tests",
        "test_intake_save_default_batch_after_completed_agent",
        "core/projection.py",
        '    "outreach-close-",',
        '    "outreach-close-disabled-",',
    ),
    (
        "intake default inbox 0700 tightening disabled",
        "tests",
        "test_intake_save_default_inbox_modes_and_refusals",
        "core/projection.py",
        """    if os.name == "posix":
        try:
            os.chmod(str(inbox), 0o700)""",
        """    if False:
        try:
            os.chmod(str(inbox), 0o700)""",
    ),
    (
        "audit thread lane prefix exclusion disabled",
        "tests",
        "test_audit_io_group_bot_msg_covers_all_active_groups",
        "core/projection.py",
        """    if isinstance(group_id, str) and group_id.startswith(
        AUDIT_THREAD_GROUP_PREFIXES
    ):
        return True""",
        """    if False:
        return True""",
    ),
    (
        "audit threadOf lane exclusion disabled",
        "tests",
        "test_audit_io_group_bot_msg_covers_all_active_groups",
        "core/projection.py",
        '    return isinstance(config, dict) and bool(config.get("threadOf"))',
        "    return False",
    ),
    (
        "audit group bot metric limited to first active group",
        "tests",
        "test_audit_io_group_bot_msg_covers_all_active_groups",
        "core/projection.py",
        """    group_ids = {
        group["id"]
        for group in groups
        if not _audit_is_thread_lane_group(group)
    }""",
        """    group_ids = {groups[0]["id"]}""",
    ),
    (
        "audit unanswered mention wave window disabled",
        "tests",
        "test_audit_io_unanswered_agent_mentions_report_precedence_and_target_windows",
        "core/projection.py",
        "AUDIT_UNANSWERED_WAVE_WINDOW_MS = 10 * 60 * 1000",
        "AUDIT_UNANSWERED_WAVE_WINDOW_MS = 10**12",
    ),
    (
        "audit unanswered mention target window disabled",
        "tests",
        "test_audit_io_unanswered_agent_mentions_comma_split_and_cc_word",
        "core/projection.py",
        "AUDIT_UNANSWERED_TARGET_WINDOW_MS = 10 * 60 * 1000",
        "AUDIT_UNANSWERED_TARGET_WINDOW_MS = 0",
    ),
    (
        "audit unanswered mention thanks/cc guard disabled",
        "tests",
        "test_audit_io_unanswered_agent_mentions_report_wave",
        "core/projection.py",
        "            if guarded and not _audit_direct_request_to_mention(",
        "            if False and not _audit_direct_request_to_mention(",
    ),
    (
        "audit unanswered mention thread-linked report disabled",
        "tests",
        "test_audit_io_unanswered_agent_mentions_thread_linked_and_dispatch",
        "core/projection.py",
        '                if entry.get("seq") in linked_reports or text.startswith("Finished:"):',
        '                if text.startswith("Finished:"):',
    ),
    (
        "audit unanswered mention target thread-lane activity disabled",
        "tests",
        "test_audit_io_unanswered_agent_mentions_target_thread_lane_activity",
        "core/projection.py",
        "    for thread_id in thread_ids:",
        "    for thread_id in ():",
    ),
    (
        "audit unanswered mention reply membership gate disabled",
        "tests",
        "test_audit_io_unanswered_agent_mentions_reply_wave_membership_and_target_time",
        "core/projection.py",
        '        if author not in current["mentions"]:',
        "        if False:",
    ),
    (
        "audit unanswered mention target seq gate disabled",
        "tests",
        "test_audit_io_unanswered_agent_mentions_reply_wave_membership_and_target_time",
        "core/projection.py",
        '''        if (
            not isinstance(seq, int)
            or seq <= mention_seq
            or created is None
            or created < mention_ms
            or created > end_ms
        ):
            continue
        data = entry.get("data")''',
        '''        if (
            not isinstance(seq, int)
            or False
            or created is None
            or created < mention_ms
            or created > end_ms
        ):
            continue
        data = entry.get("data")''',
    ),
    (
        "audit unanswered mention human-between-thread-and-report check disabled",
        "tests",
        "test_audit_io_unanswered_agent_mentions_reply_wave_membership_and_target_time",
        "core/projection.py",
        "                if any(c_seq < user_seq < seq for user_seq in group_user_seqs):",
        "                if False:",
    ),
    (
        "audit unanswered mention report-author exclusion disabled",
        "tests",
        "test_audit_io_unanswered_agent_mentions_reply_wave_membership_and_target_time",
        "core/projection.py",
        '''                or target == current["author"]
                or target in current["mentions"]''',
        '''                target in current["mentions"]''',
    ),
    (
        "sanitization scanner match detection disabled",
        "tests",
        "test_public_repo_clean_and_decoy_detected",
        "tools/sanitization.py",
        "        if regex.search(line):",
        "        if False:",
    ),
    (
        "intake sync archive threshold includes 1600 boundary",
        "tests",
        "test_intake_sync_threshold_watermarks_and_merge_followups",
        "core/projection.py",
        "def _intake_sync_should_archive(raw_bytes: int) -> bool:\n"
        "    return raw_bytes > INTAKE_SYNC_ARCHIVE_THRESHOLD",
        "def _intake_sync_should_archive(raw_bytes: int) -> bool:\n"
        "    return raw_bytes >= INTAKE_SYNC_ARCHIVE_THRESHOLD",
    ),
    (
        "intake sync trailing short open batch advances watermark",
        "tests",
        "test_intake_sync_threshold_watermarks_and_merge_followups",
        "core/projection.py",
        "        else:\n"
        "            skipped += 1\n"
        "    else:\n"
        "        watermark = last_scanned_seq",
        "        else:\n"
        "            skipped += 1\n"
        "            watermark = last_scanned_seq\n"
        "    else:\n"
        "        watermark = last_scanned_seq",
    ),
    (
        "intake sync completed agent watermark advance disabled",
        "tests",
        "test_intake_sync_threshold_watermarks_and_merge_followups",
        "core/projection.py",
        "                        watermark = row_seq",
        "                        watermark = start_seq",
    ),
    (
        "intake sync default host filter disabled",
        "tests",
        "test_intake_sync_filters_malformed_host_tools_and_fails_closed",
        "core/projection.py",
        '    if data.get("from") == "host":\n        return False',
        '    if False:\n        return False',
    ),
    (
        "intake sync LATEST unchanged archive list rewrite disabled",
        "tests",
        "test_intake_sync_latest_not_rewritten_when_list_unchanged",
        "core/projection.py",
        "        if updated_archives != existing_archives:",
        "        if True:",
    ),
    (
        "intake sync LATEST trim to newest 50 disabled",
        "tests",
        "test_intake_sync_latest_trims_to_newest_fifty",
        "core/projection.py",
        "    if len(ordered) > INTAKE_SYNC_LATEST_LIMIT:\n"
        "        ordered = ordered[-INTAKE_SYNC_LATEST_LIMIT:]",
        "    if False:\n"
        "        ordered = ordered[-INTAKE_SYNC_LATEST_LIMIT:]",
    ),
    (
        "intake sync LATEST path dedupe disabled",
        "tests",
        "test_intake_sync_latest_merge_dedupe_sort_and_preview",
        "core/projection.py",
        "    by_path: dict[str, dict] = {}\n"
        "    for item in list(existing) + list(new_items):\n"
        '        by_path[item["path"]] = item\n'
        "    ordered = sorted(\n"
        "        by_path.values(),\n"
        '        key=lambda item: (item["last_seq"], item["first_seq"], item["path"]),\n'
        "    )",
        "    by_path: dict[str, dict] = {}\n"
        "    for item in list(existing) + list(new_items):\n"
        '        by_path[item["path"]] = item\n'
        "    ordered = sorted(\n"
        "        list(existing) + list(new_items),\n"
        '        key=lambda item: (item["last_seq"], item["first_seq"], item["path"]),\n'
        "    )",
    ),
    (
        "intake sync state rewrite on no-op enabled",
        "tests",
        "test_intake_sync_noop_preserves_bytes_and_mtimes",
        "core/projection.py",
        "    if previous_last_seq is None or watermark != previous_last_seq:",
        "    if True:",
    ),
    (
        "intake sync exclusive lock acquisition skipped",
        "tests",
        "test_intake_sync_lock_exclusivity_redaction_and_no_host_api",
        "core/projection.py",
        "        with file_lock(\n"
        "            lock_path,\n"
        "            timeout=INTAKE_SYNC_LOCK_TIMEOUT,\n"
        '            name="intake sync",\n'
        "            mode=0o600,\n"
        "        ):\n"
        "            return _intake_sync_run_locked(\n"
        "                codync_home=codync_home,\n"
        "                home_real=home_real,\n"
        "                db_path=db_path,\n"
        "                group=group,\n"
        "                state_path=state_path,\n"
        "                latest_path=latest_path,\n"
        "                bootstrap=bootstrap,\n"
        "            )",
        "        if True:\n"
        "            return _intake_sync_run_locked(\n"
        "                codync_home=codync_home,\n"
        "                home_real=home_real,\n"
        "                db_path=db_path,\n"
        "                group=group,\n"
        "                state_path=state_path,\n"
        "                latest_path=latest_path,\n"
        "                bootstrap=bootstrap,\n"
        "            )",
    ),
    (
        "intake sync preview includes later lines",
        "tests",
        "test_intake_sync_latest_merge_dedupe_sort_and_preview",
        "core/projection.py",
        "def _intake_sync_preview(entry: dict) -> str:\n"
        '    lines = entry["text"].splitlines()\n'
        '    first_line = lines[0] if lines else ""\n'
        "    return first_line.strip()[:INTAKE_SYNC_PREVIEW_MAX_CHARS]",
        "def _intake_sync_preview(entry: dict) -> str:\n"
        '    return entry["text"].strip()[:INTAKE_SYNC_PREVIEW_MAX_CHARS]',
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
            "*.pyo",
            ".pytest_cache",
            ".mypy_cache",
            ".venv",
            "build",
            "*.egg-info",
        ),
    )


def _run_tests(repo: Path, suite: str, pattern: str | None) -> subprocess.CompletedProcess:
    command = [
        sys.executable,
        "-m",
        "unittest",
        "discover",
        "-s",
        suite,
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
    with tempfile.TemporaryDirectory(prefix="codync-core-control-") as td:
        control_repo = Path(td) / "repo"
        _copy_repo(control_repo)
        control = _run_tests(control_repo, "tests", None)
        if control.returncode != 0:
            print("[CONTROL-ERROR] unmutated root suite is not green")
            print((control.stdout + control.stderr)[-3000:])
            return 1
        mirror_control = _run_tests(
            control_repo, "extensions/bpc.manage/tests", MIRROR_TEST
        )
        if mirror_control.returncode != 0:
            print("[CONTROL-ERROR] unmutated mirror test is not green")
            print((mirror_control.stdout + mirror_control.stderr)[-3000:])
            return 1
        print("== control: unmutated suite is green")

    caught = 0
    total = len(MUTANTS)
    for name, suite, pattern, target_rel, old, new in MUTANTS:
        with tempfile.TemporaryDirectory(prefix="codync-core-mutant-") as td:
            repo = Path(td) / "repo"
            _copy_repo(repo)
            target = repo / target_rel
            text = target.read_text(encoding="utf-8")
            occurrences = text.count(old)
            if occurrences != 1:
                print(
                    f"[SETUP-ERROR] {name}: expected 1 occurrence in {target_rel}, "
                    f"found {occurrences}"
                )
                continue
            target.write_text(text.replace(old, new, 1), encoding="utf-8")
            try:
                proc = _run_tests(repo, suite, pattern)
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
