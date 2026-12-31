#!/usr/bin/env python3
"""Unified codync-diy CLI (stdlib only, Python 3.12+).

Verbs: init, doctor, sync, check, status, run, rollback, gc, collab, intake, wt, comm.
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from core import projection  # noqa: E402
from core.projection import (  # noqa: E402
    CliError,
    command_check,
    command_collab,
    command_doctor,
    command_gc,
    command_init,
    command_intake_save,
    command_intake_sync,
    command_rollback,
    command_run,
    command_status,
    command_sync,
    redact,
    resolve_codync_home,
)

VERSION = projection.VERSION


def add_common_options(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--profile",
        help="team_profile.json path (default: $CODYNC_HOME/diy/team_profile.json)",
    )
    parser.add_argument(
        "--manifests-dir",
        help="directory of bpc.manage manifest JSON files (default: <profile dir>/manifests)",
    )
    parser.add_argument("--local-root", help="override bpc.manage --local-root")
    parser.add_argument("--builtin-root", help="override bpc.manage --builtin-root")
    parser.add_argument(
        "--codync-home",
        help="Codync home directory (default: CODYNC_HOME or ~/.codync)",
    )


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="codync-diy",
        description=(
            "Codync DIY unified CLI: project one team_profile.json to standing "
            "instructions and blackboard bindings (legacy outreach projection retired); "
            "inspect health; manage snapshots."
        ),
    )
    parser.add_argument("--version", action="store_true", help="print version and exit")
    sub = parser.add_subparsers(
        dest="command",
        metavar="{init,doctor,sync,check,status,run,rollback,gc,collab,intake,wt,comm}",
    )

    init_parser = sub.add_parser(
        "init", help="create CODYNC_HOME directories and a starter team_profile.json"
    )
    add_common_options(init_parser)

    doctor_parser = sub.add_parser(
        "doctor",
        help="diagnose host connectivity, DB schema, projection drift, on-demand docs, and timer state",
    )
    add_common_options(doctor_parser)
    doctor_parser.add_argument(
        "--audit-io",
        action="store_true",
        help="run the read-only group I/O audit metrics only (no preflight, HTTP, sync, rollback, or timer checks)",
    )
    doctor_parser.add_argument(
        "--hours",
        type=int,
        default=24,
        help="audit window in hours for --audit-io (1-720, default 24)",
    )
    doctor_parser.add_argument(
        "--strict-wt",
        action="store_true",
        help=(
            "treat wt.manage external-project findings as blocking failures "
            "(default: advisory WARN; wt.manage tool errors stay blocking)"
        ),
    )

    sync_parser = sub.add_parser(
        "sync",
        help="validate team_profile and project instructions and blackboard bindings (outreach retired/skipped)",
    )
    add_common_options(sync_parser)
    sync_parser.add_argument(
        "--dry-run", action="store_true", help="print planned changes without writing"
    )
    sync_parser.add_argument(
        "--apply",
        action="store_true",
        help="also apply compiled instructions to live bots via host API",
    )
    sync_parser.add_argument(
        "--require-blackboard",
        action="store_true",
        help="require the team profile blackboard block and full blackboard validation",
    )

    check_parser = sub.add_parser(
        "check",
        help="chain preflight, check-live, and projection hash consistency",
    )
    add_common_options(check_parser)
    check_parser.add_argument(
        "--require-blackboard",
        action="store_true",
        help="require the team profile blackboard block and full blackboard validation",
    )

    status_parser = sub.add_parser(
        "status", help="show recorded projection state and manifest count"
    )
    add_common_options(status_parser)

    run_parser = sub.add_parser(
        "run", help="forward arguments to bpc.manage (for example: run validate --profile ...)"
    )
    run_parser.add_argument(
        "--codync-home",
        help="Codync home directory (default: CODYNC_HOME or ~/.codync)",
    )
    run_parser.add_argument(
        "bpc_args",
        nargs=argparse.REMAINDER,
        help="arguments passed to extensions/bpc.manage/scripts/bpc_manage.py",
    )

    collab_parser = sub.add_parser(
        "collab", help="run multi-role blackboard collaboration"
    )
    collab_sub = collab_parser.add_subparsers(dest="collab_command", required=True)
    collab_run = collab_sub.add_parser(
        "run",
        help="run HighSpeedRunner with parallel lenses and explicit fast-forward merge-back",
    )
    collab_run.add_argument("--repo", required=True, help="target git worktree root")
    collab_run.add_argument("--spec", required=True, help="blackboard Spec JSON path")
    collab_run.add_argument(
        "--codync-home",
        help="Codync home directory (default: CODYNC_HOME or ~/.codync)",
    )
    collab_run.add_argument(
        "--board-root",
        help="blackboard task store (default: $CODYNC_HOME/blackboard)",
    )
    collab_run.add_argument(
        "--profile",
        help="team_profile.json path (default: $CODYNC_HOME/diy/team_profile.json)",
    )
    collab_run.add_argument(
        "--timeout",
        type=int,
        help="per-Claude-worker timeout in seconds (default: COLLAB_CLAUDE_TIMEOUT or 2400)",
    )

    rollback_parser = sub.add_parser(
        "rollback", help="rollback a bpc.manage snapshot through the host updateBot API"
    )
    rollback_parser.add_argument("--snapshot", required=True, help="snapshot JSON path")
    rollback_parser.add_argument("--state-dir", help="directory for the new rollback snapshot")
    rollback_parser.add_argument(
        "--dry-run", action="store_true", help="show planned rollback without writing"
    )
    rollback_parser.add_argument(
        "--codync-home",
        help="Codync home directory (default: CODYNC_HOME or ~/.codync)",
    )

    gc_parser = sub.add_parser(
        "gc", help="prune old bpc.manage rollback snapshots (keeps newest N)"
    )
    gc_parser.add_argument("--state-dir", help="bpc.manage state directory")
    gc_parser.add_argument(
        "--keep", type=int, default=20, help="number of newest snapshots to keep (default 20)"
    )
    gc_parser.add_argument(
        "--dry-run", action="store_true", help="print files that would be removed"
    )
    gc_parser.add_argument(
        "--codync-home",
        help="Codync home directory (default: CODYNC_HOME or ~/.codync)",
    )

    intake_parser = sub.add_parser(
        "intake", help="read-only group intake helpers"
    )
    intake_sub = intake_parser.add_subparsers(dest="intake_command", required=True)
    intake_save = intake_sub.add_parser(
        "save",
        help="save unanswered human messages after the latest completed agent entry "
        "from the resolved group to a read-only file (byte-exact single, framed batch)",
    )
    intake_save.add_argument(
        "--group", help="explicit group id or exact group name (default: profile primary_group)"
    )
    intake_save.add_argument(
        "--seq", type=int, help="exact single user entry seq in the resolved group"
    )
    intake_save.add_argument(
        "--out",
        help="output file path for single or batch (default: "
        "$CODYNC_HOME/shared/inbox/<utc-date>-<seq>.md or <utc-date>-<first>-<last>.md)",
    )
    intake_save.add_argument(
        "--codync-home",
        help="Codync home directory (default: CODYNC_HOME or ~/.codync)",
    )
    intake_save.add_argument(
        "--profile",
        help="team_profile.json path (default: $CODYNC_HOME/diy/team_profile.json)",
    )
    intake_sync = intake_sub.add_parser(
        "sync",
        help="incrementally archive long unanswered human batches to read-only "
        "inbox files and update LATEST.json (read-only SQLite, no host API)",
    )
    intake_sync.add_argument(
        "--bootstrap-last-seq",
        type=int,
        help="initialize missing intake state and scan entries after seq N (N >= 0)",
    )
    intake_sync.add_argument(
        "--dry-run",
        action="store_true",
        help="validate and report would_archive/skipped/last_seq without writing, locking, or creating directories",
    )
    intake_sync.add_argument(
        "--codync-home",
        help="Codync home directory (default: CODYNC_HOME or ~/.codync)",
    )
    intake_sync.add_argument(
        "--profile",
        help="team_profile.json path (default: $CODYNC_HOME/diy/team_profile.json)",
    )
    projection.load_wt_manage().add_wt_parser(sub)
    projection.load_comm_manage().add_comm_parser(sub)
    return parser


def main(argv=None) -> int:
    args = None
    try:
        parser = build_parser()
        args = parser.parse_args(argv)
        if args.version:
            print(f"codync-diy {VERSION}")
            return 0
        if not args.command:
            parser.print_help(sys.stderr)
            return 2
        handlers = {
            "init": command_init,
            "doctor": command_doctor,
            "sync": command_sync,
            "check": command_check,
            "status": command_status,
            "run": command_run,
            "collab": command_collab,
            "rollback": command_rollback,
            "gc": command_gc,
            "intake": command_intake_save,
        }
        if args.command == "intake" and getattr(args, "intake_command", None) == "sync":
            return command_intake_sync(args)
        if args.command == "wt":
            return projection.load_wt_manage().dispatch(args)
        if args.command == "comm":
            return projection.load_comm_manage().dispatch(args)
        return handlers[args.command](args)
    except CliError as error:
        codync_home = resolve_codync_home(getattr(args, "codync_home", None))
        print(
            f"codync-diy: error: {redact(error.message, codync_home)}",
            file=sys.stderr,
        )
        return error.code
    except KeyboardInterrupt:
        return 2
    return 2


if __name__ == "__main__":
    sys.exit(main())
