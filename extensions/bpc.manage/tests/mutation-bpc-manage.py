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
OPS_REL = Path("ops") / "codync-diy.py"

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
        raise BpcError(
            2, f"{label}: cannot read back instructions for bot {bot_id} from host database"
        )""",
        """    if config is None:
        config = {"description": ""}""",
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
    ),
    (
        "path resolve error guard disabled",
        "test_symlink_loop_paths_fail_controlled_no_traceback",
        """    try:
        return candidate.resolve()
    except (RuntimeError, OSError) as error:
        raise BpcError(2, f"cannot resolve {label} path ({candidate}): {error}")""",
        """    return candidate.resolve()""",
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
        '''            line = f"- {entry['id']}: triggers [{triggers}] -> {installed}"''',
        '''            line = f"- {entry['id']}: triggers [{triggers}] -> {entry['ref']}"''',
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
        """    if not isinstance(value, str) or not CAPABILITY_RE.fullmatch(value):""",
        """    if False:""",
    ),
    (
        "governance_role validation disabled",
        "test_profile_and_capability_validation",
        """        if role not in GOVERNANCE_ROLES:""",
        """        if False:""",
    ),
    (
        "active company presence check disabled",
        "test_profile_and_capability_validation",
        """        if not active_match:""",
        """        if False:""",
    ),
    (
        "default warn_chars reverted to 2200",
        "test_warn_chars_default_2600_and_max_3800",
        """DEFAULT_WARN_CHARS = 2600""",
        """DEFAULT_WARN_CHARS = 2200""",
    ),
    (
        "rollback snapshot lone surrogate validation disabled",
        "test_rollback_snapshot_target_lone_surrogate_controlled_exit1",
        (
            """    for field in ("target", "bot_id", "previous_sha256", "previous_description"):
        try:
            data[field].encode("utf-8")
        except UnicodeEncodeError:
            raise BpcError(
                1,
                f"rollback snapshot.{field}: string contains an unpaired surrogate and is not valid UTF-8",
            )""",
            """    except UnicodeEncodeError:
        raise BpcError(
            1, "rollback snapshot contains an unpaired surrogate and is not valid UTF-8"
        )""",
        ),
        (
            """    pass""",
            """    except LookupError:
        raise BpcError(
            1, "rollback snapshot contains an unpaired surrogate and is not valid UTF-8"
        )""",
        ),
    ),
    (
        "rollback target bot_id cross-check disabled",
        "test_rollback_target_bot_id_cross_check_and_unknown_target",
        """    if matched_target_id is not None and matched_target_id != bot_id:""",
        """    if False:""",
    ),
    (
        "on_demand missing source classified as dangling fragment exit 1",
        "test_on_demand_source_error_classification",
        """    path, section_id = resolve_fragment_path(
        ref, local_root, builtin_root, missing_code=2, not_file_code=2
    )""",
        """    path, section_id = resolve_fragment_path(ref, local_root, builtin_root)""",
    ),
    (
        "on_demand invalid UTF-8 source classified as undecidable exit 2",
        "test_on_demand_source_error_classification",
        """    except UnicodeDecodeError as error:
        raise BpcError(1, f"{ref}: on_demand source is not valid UTF-8: {error}")""",
        """    except UnicodeDecodeError as error:
        raise BpcError(2, f"{ref}: on_demand source is not valid UTF-8: {error}")""",
    ),
    (
        "ops missing-db on_demand install root silently falls back",
        "test_check_undecidable_when_db_missing_after_db_cwd_install",
        """    status, bot_id, cwd, detail = lookup_bot_cwd(codync_home, target)
    if cwd is not None:
        return cwd
    if has_on_demand and status != "ok":
        raise CliError(
            2,
            f"cannot determine on_demand install root: {detail}",
        )
    if has_on_demand and bot_id is None:
        raise CliError(
            2,
            f"cannot determine on_demand install root: deploy.target '{target}' "
            "does not resolve to a single live bot in the host database",
        )""",
        """    status, bot_id, cwd, detail = lookup_bot_cwd(codync_home, target)
    if cwd is not None:
        return cwd""",
        OPS_REL,
    ),
    (
        "ops sync projection preflight disabled",
        "test_sync_blackboard_parent_file_fails_controlled_without_partial_projection",
        '''def preflight_projection_target(path: Path, label: str, require_writable: bool) -> None:
    """Validate a projection target path type and permissions before any write."""
    if path.is_symlink():''',
        '''def preflight_projection_target(path: Path, label: str, require_writable: bool) -> None:
    """Validate a projection target path type and permissions before any write."""
    return
    if path.is_symlink():''',
        OPS_REL,
    ),
    (
        "ops sync dry-run would_install parsing reverted",
        "test_sync_dry_run_writes_nothing_and_apply_uses_public_update_bot",
        '''        installed = 0
        for line in out.splitlines():
            if not line.startswith("install-on-demand:"):
                continue
            match = re.search(r"(?:would_install|installed)=(\\d+)", line)
            if match:
                installed = int(match.group(1))''',
        '''        installed = 0
        for line in out.splitlines():
            match = re.search(r"installed=(\\d+)", line)
            if match and line.startswith("install-on-demand: ok"):
                installed = int(match.group(1))''',
        OPS_REL,
    ),
    (
        "ops sync backup symlink rejection disabled",
        "test_sync_rejects_symlink_backup_target_outside_home",
        (
            """        if candidate.is_symlink():
            raise CliError(
                2,
                f"cannot back up {path}: backup target must not be a symlink: {candidate}",
            )
        if not candidate.exists():""",
            """    if path.is_symlink():
        raise CliError(2, f"{label} backup target must not be a symlink: {path}")""",
        ),
        (
            """        if False:
            raise CliError(
                2,
                f"cannot back up {path}: backup target must not be a symlink: {candidate}",
            )
        if not candidate.exists():""",
            """    if False:
        raise CliError(2, f"{label} backup target must not be a symlink: {path}")""",
        ),
        OPS_REL,
    ),
    (
        "ops sync projection target readability preflight disabled",
        "test_sync_unreadable_state_file_fails_before_on_demand_install",
        """    if path.exists():
        try:
            with path.open("rb") as handle:
                handle.read(1)
        except OSError as error:
            raise CliError(2, f"{label} target is not readable: {path}: {error}")""",
        """    if False:
        try:
            with path.open("rb") as handle:
                handle.read(1)
        except OSError as error:
            raise CliError(2, f"{label} target is not readable: {path}: {error}")""",
        OPS_REL,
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


def _run_tests(
    repo: Path, pattern: str | None, suite: str = "bpc"
) -> subprocess.CompletedProcess:
    start = "tests" if suite == "root" else "extensions/bpc.manage/tests"
    command = [
        sys.executable,
        "-m",
        "unittest",
        "discover",
        "-s",
        start,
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
    for entry in MUTANTS:
        name, pattern, old, new = entry[:4]
        target_rel = entry[4] if len(entry) > 4 else SCRIPT_REL
        suite = "root" if Path(target_rel).as_posix() == OPS_REL.as_posix() else "bpc"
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
                proc = _run_tests(repo, pattern, suite)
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
