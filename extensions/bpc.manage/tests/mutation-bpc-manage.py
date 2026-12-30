#!/usr/bin/env python3
"""Mutation check: every seeded compiler fault must make the tests fail.

Each mutation edits a copy of the compiler in a temporary repository copy and
runs the focused test pattern that covers the rule.  A surviving mutation
means a rule can be removed without any test noticing.

    python3 extensions/bpc.manage/tests/mutation-bpc-manage.py
"""

from __future__ import annotations

import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[2]
SCRIPT_REL = Path("extensions") / "bpc.manage" / "scripts" / "bpc_manage.py"

MUTANTS = [
    (
        "locked override target check disabled",
        "test_override_locked_section_exit1",
        """        if any(definition.locked for definition in target_defs):
            raise BpcError(1, f"override target '{target}' is locked")""",
        """        if False:
            raise BpcError(1, f"override target '{target}' is locked")""",
    ),
    (
        "whole-fragment override locked-section guard disabled",
        "test_whole_fragment_override_cannot_drop_locked_sections",
        """                if fragment_has_locked_section(definition.fragment):
                    raise BpcError(""",
        """                if False:
                    raise BpcError(""",
    ),
    (
        "undeclared duplicate address allowed",
        "test_undeclared_duplicate_conflict_and_override_resolution",
        """            if address not in overrides:
                raise BpcError(""",
        """            if False:
                raise BpcError(""",
    ),
    (
        "unknown variable silently ignored",
        "test_unpaired_braces_and_lead_variable_fail_closed",
        """            if name not in WHITELIST:
                raise BpcError(
                    1, f"{ref}:{lineno}: unknown variable '{name}'"
                )
            value = values.get(name)""",
        """            if name not in WHITELIST:
                i = end + 2
                continue
            value = values.get(name)""",
    ),
    (
        "interaction mix sum validation disabled",
        "test_interaction_mode_resolution_priority_and_mix",
        """    total = sum(mix.values())
    if total != 100:
        raise BpcError(
            1, f"interaction mix percentages must sum to 100 (got {total})"
        )""",
        """    total = sum(mix.values())
    if False:
        raise BpcError(
            1, f"interaction mix percentages must sum to 100 (got {total})"
        )""",
    ),
    (
        "override replacement address collision check disabled",
        "test_override_replacement_colliding_address_exit1",
        """        if other_collisions:
            raise BpcError(
                1,
                f"override replacement '{entry['with']}' redefines address(es) without an override: {', '.join(other_collisions)}",
            )""",
        """        if False:
            raise BpcError(
                1,
                f"override replacement '{entry['with']}' redefines address(es) without an override: {', '.join(other_collisions)}",
            )""",
    ),
    (
        "missing readback row accepted as empty",
        "test_apply_readback_db_failure_fails_closed_exit2",
        """    if config is None:
        raise HostError(
            f"{label}: cannot read back instructions for bot {bot_id} from host database"
        )""",
        """    if config is None:
        config = {"description": ""}""",
        "core/host.py",
    ),
    (
        "max_chars boundary off by one",
        "test_build_warn_only_and_exact_boundaries",
        """    if chars > max_chars:
        raise BpcError(
            1,
            f"compiled output is {chars} characters, exceeding max_chars {max_chars}",
        )""",
        """    if chars > max_chars + 1:
        raise BpcError(
            1,
            f"compiled output is {chars} characters, exceeding max_chars {max_chars}",
        )""",
    ),
    (
        "warn_chars threshold off by one",
        "test_build_warn_only_and_exact_boundaries",
        """    if chars > warn_chars:
        warnings.append(""",
        """    if chars >= warn_chars:
        warnings.append(""",
    ),
    (
        "missing lead synthesized from admin",
        "test_missing_optional_lead_fails_only_for_lead_manifest",
        '''            entry = member_for("lead")
            if entry is None:
                raise BpcError(
                    1, "optional role 'lead' is not configured in team_profile"
                )
            role_key, role_entry, inferred = manifest_id, entry, "lead"''',
        '''            entry = member_for("lead")
            if entry is None:
                role_key, role_entry, inferred = "admin", profile["admin"], "lead"
            else:
                role_key, role_entry, inferred = manifest_id, entry, "lead"''',
    ),
    (
        "duplicate section id allowed",
        "test_duplicate_section_id_and_malformed_metadata",
        """            if section_id in sections:
                raise BpcError(
                    2, f"{ref}:{lineno}: duplicate section id '{section_id}' in fragment '{fragment_id}'"
                )""",
        """            if False:
                raise BpcError(
                    2, f"{ref}:{lineno}: duplicate section id '{section_id}' in fragment '{fragment_id}'"
                )""",
    ),
    (
        "source value brace scan disabled",
        "test_source_value_with_braces_rejected",
        """        if isinstance(value, str) and ("{{" in value or "}}" in value):
            raise BpcError(
                1, f"{where}: source value must not contain '{{{{' or '}}}}'"
            )""",
        """        if False:
            raise BpcError(
                1, f"{where}: source value must not contain '{{{{' or '}}}}'"
            )""",
    ),
    (
        "readback hash verification disabled",
        "test_apply_readback_mismatch_exit1",
        """    if observed != result.text:
        raise BpcError(""",
        """    if False:
        raise BpcError(""",
    ),
    (
        "dry-run performs deployment",
        "test_apply_dry_run_no_request_no_snapshot",
        '''    if args.dry_run:
        print(
            f"apply: dry-run target={result.target} bot_id={bot_id} "''',
        '''    if False:
        print(
            f"apply: dry-run target={result.target} bot_id={bot_id} "''',
    ),
    (
        "token redaction disabled",
        "test_apply_token_echo_is_redacted",
        """        return value.replace(token, "[REDACTED]") if token else value""",
        """        return value""",
        "core/host.py",
    ),
    (
        "path resolve error guard disabled",
        "test_symlink_loop_paths_fail_controlled_no_traceback",
        """    except (RuntimeError, OSError) as error:
        raise StoragePathError(
            f"cannot resolve {label} path ({candidate}): {error}"
        ) from error
    return Path(resolved)""",
        """    except (RuntimeError, OSError) as error:
        raise error
    return Path(resolved)""",
        "core/storage.py",
    ),
    (
        "lone surrogate UTF-8 check disabled",
        "test_lone_surrogate_rejected_in_validate_and_build",
        """    try:
        value.encode("utf-8")
    except UnicodeEncodeError:
        raise BpcError(
            1,
            f"{where}: string contains an unpaired surrogate and is not valid UTF-8",
        )""",
        """    pass""",
    ),
    (
        "on_demand compiled pointer falls back to symbolic ref",
        "test_compiled_output_has_no_dangling_pointers",
        '''            line = f"- {entry['id']}: WHEN {triggers} -> Read {installed}"''',
        '''            line = f"- {entry['id']}: WHEN {triggers} -> Read {entry['ref']}"''',
    ),
    (
        "on_demand install writes writable mode",
        "test_install_on_demand_read_only_hash_drift",
        """            atomic_write_file(target, item["source_bytes"], 0o444)""",
        """            atomic_write_file(target, item["source_bytes"], 0o644)""",
    ),
    (
        "on_demand installed hash verification disabled",
        "test_install_on_demand_read_only_hash_drift",
        """    if observed != source_sha:
        raise BpcError(""",
        """    if False:
        raise BpcError(""",
    ),
    (
        "rollback snapshot schema check disabled",
        "test_rollback_rejects_invalid_snapshot",
        """    if data.get("schema") != "bpc.manage/rollback/v1":""",
        """    if False:""",
    ),
    (
        "rollback snapshot previous hash check disabled",
        "test_rollback_rejects_invalid_snapshot",
        """    if data["previous_sha256"] != computed_sha:""",
        """    if False:""",
    ),
    (
        "rollback dry-run performs deployment",
        "test_rollback_dry_run_no_request_no_snapshot",
        '''    if args.dry_run:
        print(
            f"rollback: dry-run target={target} bot_id={bot_id} "''',
        '''    if False:
        print(
            f"rollback: dry-run target={target} bot_id={bot_id} "''',
    ),
    (
        "rollback readback verification disabled",
        "test_rollback_readback_mismatch_exit1",
        """    if observed != restore:""",
        """    if False:""",
    ),
    (
        "policy locked requirement disabled",
        "test_policy_replacement_requires_locked_fragment",
        """        if not policy_fragment.locked:""",
        """        if False:""",
    ),
    (
        "member default template selection wrong",
        "test_member_profile_compiles_and_selects_templates",
        '''            default_template = "worker" if "worker" in allowed_templates else "lens"''',
        '''            default_template = "lens"''',
    ),
    (
        "capability tag validation disabled",
        "test_profile_and_capability_validation",
        """            if not isinstance(tag, str) or not CAPABILITY_RE.fullmatch(tag):""",
        """            if False:""",
        "core/profile.py",
    ),
    (
        "governance_role validation disabled",
        "test_profile_and_capability_validation",
        """        if role not in GOVERNANCE_ROLES:""",
        """        if False:""",
        "core/profile.py",
    ),
    (
        "active company presence check disabled",
        "test_profile_and_capability_validation",
        """        if not active_match:""",
        """        if False:""",
        "core/profile.py",
    ),
    (
        "default warn_chars reverted to 2200",
        "test_warn_chars_default_2000_and_max_3800",
        """DEFAULT_WARN_CHARS = 2000""",
        """DEFAULT_WARN_CHARS = 2200""",
    ),
    (
        "strict-layers forbidden term hit check disabled",
        "test_strict_layers_rejects_forbidden_terms",
        '''    def fail(source_label: str, term_text: str) -> None:
        raise BpcError(
            1,
            f"strict-layers: forbidden term '{term_text}' found in {source_label}; "
            "move company- or org-specific content to the local org layer",
        )''',
        '''    def fail(source_label: str, term_text: str) -> None:
        return
        raise BpcError(
            1,
            f"strict-layers: forbidden term '{term_text}' found in {source_label}; "
            "move company- or org-specific content to the local org layer",
        )''',
    ),
    (
        "duplicate normalized rule line check disabled",
        "test_duplicate_rule_detection_and_normalization",
        """        if previous is not None:""",
        """        if False:""",
    ),
    (
        "non-resident pointer filter disabled",
        "test_non_resident_on_demand_installed_but_not_pointed",
        """    return entry.get("resident", True)""",
        """    return True""",
    ),
    (
        "resident on_demand source path validation disabled",
        "test_org_index_path_validation_pass_and_fail",
        """            if any(
                path_token_present(installed, source_text)
                for source_text in resident_on_demand_sources
            ):
                continue""",
        """            if False:
                continue""",
    ),
    (
        "deleted group mirrors included in active check",
        "test_check_live_validates_active_group_mirrors",
        """        if not row["deleted"] and _is_group_mirror_row(row, bot_id)""",
        """        if _is_group_mirror_row(row, bot_id)""",
        "core/host.py",
    ),
    (
        "malformed active group mirror accepted",
        "test_check_live_validates_active_group_mirrors",
        """        if mirror["malformed"]:""",
        """        if False:""",
        "core/host.py",
    ),
    (
        "active group mirror drift check disabled",
        "test_check_live_validates_active_group_mirrors",
        """        if fields:""",
        """        if False:""",
        "core/host.py",
    ),
    (
        "multi-company declared selection disabled",
        "test_multi_company_selection_and_organization_variables",
        """    company_id = manifest["company"]
    if company_id not in declared:""",
        """    company_id = manifest["company"]
    if company_id != active["id"]:""",
    ),
    (
        "rule id local precedence over builtin disabled",
        "test_local_replaces_builtin_regardless_of_include_order",
        """        if builtin and local:
            if builtin[0]["_key"] != local[0]["_key"]:
                chosen[rule_id] = local[0]["body"]""",
        """        if builtin and local:
            if builtin[0]["_key"] != local[0]["_key"]:
                chosen[rule_id] = builtin[0]["body"]""",
    ),
    (
        "locked prohibition differing rule bodies allowed",
        "test_locked_prohibition_replacement_rejected",
        """        if section_id == "hard-prohibitions":
            keys = {entry["_key"] for entry in group}
            if len(keys) > 1:""",
        """        if section_id == "hard-prohibitions":
            keys = {entry["_key"] for entry in group}
            if False:""",
    ),
    (
        "strict-layers auto default disabled",
        "test_strict_layers_path_scan_patterns",
        """    effective_strict = (
        strict_layers
        if strict_layers is not None
        else any(plan.reserved.values())
    )""",
        """    effective_strict = (
        strict_layers
        if strict_layers is not None
        else False
    )""",
    ),
    (
        "strict-layers no-strict escape disabled",
        "test_strict_layers_path_scan_patterns",
        """    effective_strict = (
        strict_layers
        if strict_layers is not None
        else any(plan.reserved.values())
    )""",
        """    effective_strict = bool(strict_layers) or any(plan.reserved.values())""",
    ),
    (
        "non-resident orphan path validation disabled",
        "test_non_resident_on_demand_installed_but_not_pointed",
        """            if path_token_present(installed, text):
                continue""",
        """            if True:
                continue""",
    ),
    (
        "strict-layers /opt and /srv path scan disabled",
        "test_strict_layers_path_scan_patterns",
        """STRICT_PATH_SUBSTRINGS = ("/home/", "/Users/", "/root/", "/opt/", "/srv/")""",
        """STRICT_PATH_SUBSTRINGS = ("/home/", "/Users/", "/root/")""",
    ),
    (
        "strict-layers UNC and tilde path scan disabled",
        "test_strict_layers_path_scan_patterns",
        """        for path_re in (
            STRICT_UNC_BACKSLASH_RE,
            STRICT_UNC_SLASH_RE,
            STRICT_TILDE_PATH_RE,
        ):""",
        """        for path_re in ():""",
    ),
    (
        "repair-mirrors main description precondition disabled",
        "test_repair_non_description_drift_and_main_drift_fail_closed",
        '''    if main_description != result.text:
        raise BpcError(
            1,
            f"repair-mirrors: main bot '{bot_id}' description does not match compiled "''',
        '''    if False:
        raise BpcError(
            1,
            f"repair-mirrors: main bot '{bot_id}' description does not match compiled "''',
    ),
    (
        "repair-mirrors dry-run performs updates",
        "test_repair_dry_run_and_already_clean",
        """    if not args.apply:
        for item in drifted:""",
        """    if False:
        for item in drifted:""",
    ),
    (
        "repair-mirrors post readback verification disabled",
        "test_repair_post_readback_mismatch_and_mirror_rollback",
        '''        if observed != result.text:
            raise BpcError(
                1,
                f"repair-mirrors: readback mismatch after updateBot for mirror "''',
        '''        if False:
            raise BpcError(
                1,
                f"repair-mirrors: readback mismatch after updateBot for mirror "''',
    ),
    (
        "prune ownership sha256 proof disabled",
        "test_prune_preserves_unowned_and_modified_files",
        """        if sha256_bytes(data) != record["sha256"]:""",
        """        if False:""",
    ),
    (
        "prune candidate symlink traversal refusal disabled",
        "test_prune_refuses_symlink_and_escape",
        """        if os.path.islink(current):
            raise BpcError(
                2,
                f"prune: recorded path for '{entry_id}' contains a symlink (refused): {current}",
            )""",
        """        if False:
            raise BpcError(
                2,
                f"prune: recorded path for '{entry_id}' contains a symlink (refused): {current}",
            )""",
    ),
    (
        "resolve_live_target group mirror exclusion disabled",
        "test_repair_name_resolution_ignores_group_mirrors",
        """        if _is_group_mirror_target_row(row):
            continue
        config = row["config"]
        if config.get("kind") == "group" or config.get("hidden"):""",
        """        if False:
            continue
        config = row["config"]
        if config.get("kind") == "group" or config.get("hidden"):""",
    ),
    (
        "governance mode variable value broken",
        "test_governance_mode_variables_and_role_templates",
        '        "governance.mode": mode,',
        '        "governance.mode": "single_admin",',
    ),
    (
        "admin template governance scope variable broken",
        "test_governance_mode_variables_and_role_templates",
        "{{governance.admin_scope}}",
        "{{governance.lead_scope}}",
        "extensions/bpc.manage/templates/roles/admin.md",
    ),
    (
        "governance scopes reverted to retired message_bot",
        "test_governance_mode_variables_and_role_templates",
        '''        "worker": (
            "report routine results and closeout to lead in origin group; "
            "NEVER send private-chat ledger receipts to admin"
        ),''',
        '''        "worker": (
            "report routine results and closeout to lead in origin group; "
            "NEVER send message_bot ledger receipts to admin"
        ),''',
    ),
    (
        "governance send_message rule reverted to mention wording",
        "test_governance_mode_variables_and_role_templates",
        "DO call native send_message with concise structured payload",
        "DO call message_bot with concise structured payload",
        "extensions/bpc.manage/templates/roles/worker.md",
    ),
    (
        "governance collab native add_task contract dropped",
        "test_governance_mode_variables_and_role_templates",
        "DO run codync-diy wt open + collab run inside native add_task thread",
        "DO run codync-diy wt open inside native add_task thread",
        "extensions/bpc.manage/templates/roles/worker.md",
    ),
    (
        "governance last_tagged synthesis rule dropped",
        "test_governance_mode_variables_and_role_templates",
        "WHEN acting as the last-tagged member in a multi-tagged group round -> DO synthesize prior members' answers into one concise conclusion.",
        "WHEN acting as the last-tagged member -> DO answer.",
        "extensions/bpc.manage/templates/roles/worker.md",
    ),
    (
        "governance closeout private-chat wording reverted",
        "test_governance_mode_variables_and_role_templates",
        "NEVER use private chat.",
        "NEVER use message_bot.",
        "extensions/bpc.manage/templates/roles/worker.md",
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
        "extensions/bpc.manage/tests",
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
    with tempfile.TemporaryDirectory(prefix="bpc-manage-control-") as td:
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
            target_rel = SCRIPT_REL
        with tempfile.TemporaryDirectory(prefix="bpc-manage-mutant-") as td:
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
