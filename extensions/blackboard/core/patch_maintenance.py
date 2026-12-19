#!/usr/bin/env python3
"""Explicit patch-branch maintenance commands for agent-blackboard.

Commands:
  merge-back  fast-forward a clean target worktree to a completed patch branch
  gc-branches delete patch branches already merged into the target branch

No command resets or discards a dirty working tree.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    from core.errors import ValidationError  # type: ignore
    from core.lenses import (  # type: ignore
        PatchMergeError,
        gc_patch_branches,
        merge_patch_back,
    )
else:
    from .errors import ValidationError
    from .lenses import PatchMergeError, gc_patch_branches, merge_patch_back


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="patch_maintenance",
        description="Explicit blackboard direct-patch merge-back and branch garbage collection.",
    )
    sub = parser.add_subparsers(dest="command", required=True)
    merge = sub.add_parser("merge-back", help="fast-forward target branch to patch branch")
    merge.add_argument("--repo", required=True)
    merge.add_argument("--branch", required=True)
    merge.add_argument("--target-branch", required=True)
    merge.add_argument("--commit-sha")
    gc = sub.add_parser("gc-branches", help="delete merged collab patch branches")
    gc.add_argument("--repo", required=True)
    gc.add_argument("--target-branch", required=True)
    gc.add_argument("--prefix", default="collab-patch-")
    gc.add_argument("--dry-run", action="store_true")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        if args.command == "merge-back":
            result = merge_patch_back(
                args.repo,
                args.branch,
                target_branch=args.target_branch,
                commit_sha=args.commit_sha,
            )
        else:
            result = gc_patch_branches(
                args.repo,
                target_branch=args.target_branch,
                prefix=args.prefix,
                dry_run=args.dry_run,
            )
    except PatchMergeError as exc:
        print(f"patch_maintenance: error: {exc.reason}", file=sys.stderr)
        return 1
    except ValidationError as exc:
        print(f"patch_maintenance: error: {exc}", file=sys.stderr)
        return 1
    print(json.dumps(result, ensure_ascii=False, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
