#!/usr/bin/env python3
"""Production runner for `codync-diy collab run`.

This script wires the blackboard HighSpeedRunner to the real claude CLI worker
and performs an explicit fast-forward merge-back only after a DONE result. It
must be launched as a subprocess with this directory first on sys.path so the
blackboard `core` package is not shadowed by the repository root `core`.
"""
from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

BLACKBOARD_ROOT = Path(__file__).resolve().parent
if str(BLACKBOARD_ROOT) not in sys.path:
    sys.path.insert(0, str(BLACKBOARD_ROOT))

from adapters.cli_adapter import CLIAdapter  # noqa: E402
from core.board import Board, atomic_write_bytes  # noqa: E402
from core.collaboration import HighSpeedRunner  # noqa: E402
from core.lenses import merge_patch_back  # noqa: E402
from core.storage import StorageLockTimeout, file_lock  # noqa: E402
from core.team_profile import (  # noqa: E402
    default_commander,
    load_team_profile,
    validate_team_profile,
)
from core.validation import normalize_spec, validate_spec  # noqa: E402

DEFAULT_WORKER_TIMEOUT = 2400
REPORT_SCHEMA_VERSION = "1.0.0"


class PreflightError(RuntimeError):
    """Raised before a task is created when inputs or repository state are invalid."""


def _git_env() -> dict[str, str]:
    env = dict(os.environ)
    env["GIT_TERMINAL_PROMPT"] = "0"
    return env


def _git(repo: Path, args: list[str]) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["git", "-C", str(repo), *args],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        env=_git_env(),
    )


def _git_text(repo: Path, args: list[str]) -> str:
    proc = _git(repo, args)
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout or "").strip()
        raise PreflightError(f"git {' '.join(args)} failed: {detail}")
    return proc.stdout.strip()


def _resolve_codync_home(explicit: str | None) -> Path:
    value = explicit or os.environ.get("CODYNC_HOME") or str(Path.home() / ".codync")
    return Path(value).expanduser().resolve()


def _positive_timeout(args: argparse.Namespace) -> int:
    raw: Any = args.timeout
    if raw is None:
        raw = os.environ.get("COLLAB_CLAUDE_TIMEOUT")
    if raw is None or str(raw).strip() == "":
        return DEFAULT_WORKER_TIMEOUT
    try:
        timeout = int(raw)
    except (TypeError, ValueError) as exc:
        raise PreflightError(
            f"worker timeout must be a positive integer, got {raw!r}"
        ) from exc
    if timeout <= 0:
        raise PreflightError(f"worker timeout must be > 0, got {timeout}")
    return timeout


def _load_spec(spec_path: Path) -> dict:
    if not spec_path.is_file():
        raise PreflightError(f"spec file does not exist: {spec_path}")
    try:
        raw = json.loads(spec_path.read_text(encoding="utf-8"))
    except Exception as exc:
        raise PreflightError(f"could not parse spec JSON: {exc}") from exc
    if not isinstance(raw, dict):
        raise PreflightError("spec JSON must be an object")
    try:
        normalized = normalize_spec(raw)
        validate_spec(normalized)
    except Exception as exc:
        raise PreflightError(f"invalid spec: {exc}") from exc
    return normalized


def _git_common_dir(repo_path: Path) -> Path:
    if not repo_path.is_dir():
        raise PreflightError(f"repo directory does not exist: {repo_path}")
    inside = _git(repo_path, ["rev-parse", "--is-inside-work-tree"])
    if inside.returncode != 0 or inside.stdout.strip() != "true":
        raise PreflightError(f"repo is not a git worktree: {repo_path}")
    raw = _git_text(repo_path, ["rev-parse", "--git-common-dir"])
    common = Path(raw)
    if not common.is_absolute():
        common = repo_path / common
    return common.resolve()


def _lock_path_for_repo(repo_path: Path) -> Path:
    return _git_common_dir(repo_path) / "codync-collab.lock"


def _preflight_repo(repo_path: Path, spec: dict) -> str:
    if not repo_path.is_dir():
        raise PreflightError(f"repo directory does not exist: {repo_path}")
    inside = _git(repo_path, ["rev-parse", "--is-inside-work-tree"])
    if inside.returncode != 0 or inside.stdout.strip() != "true":
        raise PreflightError(f"repo is not a git worktree: {repo_path}")
    top = Path(_git_text(repo_path, ["rev-parse", "--show-toplevel"])).resolve()
    if top != repo_path:
        raise PreflightError(
            f"--repo must be the git worktree root: {repo_path} (root is {top})"
        )
    spec_repo = Path(str(spec["workspace"]["repo_root"])).expanduser().resolve()
    if spec_repo != repo_path:
        raise PreflightError(
            "spec.workspace.repo_root must canonically equal --repo: "
            f"{spec_repo} != {repo_path}"
        )
    status = _git(repo_path, ["status", "--porcelain", "--untracked-files=normal"])
    if status.returncode != 0:
        detail = (status.stderr or status.stdout or "").strip()
        raise PreflightError(f"could not inspect repo status: {detail}")
    if status.stdout.strip():
        dirty = status.stdout.strip().splitlines()
        preview = "; ".join(dirty[:10])
        raise PreflightError(
            f"repo worktree must be clean before collab run; dirty entries: {preview}"
        )
    branch = _git(repo_path, ["symbolic-ref", "--quiet", "--short", "HEAD"])
    target_branch = branch.stdout.strip()
    if branch.returncode != 0 or not target_branch:
        raise PreflightError(
            "repo is in detached HEAD; checkout the target branch before collab run"
        )
    head = _git_text(repo_path, ["rev-parse", "--verify", "HEAD"])
    base_commit = str(spec["workspace"]["base_commit"])
    if head != base_commit:
        raise PreflightError(
            f"repo HEAD {head} does not match spec.workspace.base_commit {base_commit}"
        )
    return target_branch


def _load_profile(profile_path: Path) -> dict:
    if not profile_path.is_file():
        raise PreflightError(f"team profile does not exist: {profile_path}")
    try:
        profile = load_team_profile(str(profile_path))
    except Exception as exc:
        raise PreflightError(f"could not load team profile: {exc}") from exc
    if not isinstance(profile, dict):
        raise PreflightError("team profile must be a JSON object")
    try:
        validate_team_profile(profile)
        default_commander(profile)
    except Exception as exc:
        raise PreflightError(f"invalid team profile: {exc}") from exc
    return profile


def _checkout_target(repo: Path, target_branch: str) -> str | None:
    proc = _git(repo, ["checkout", target_branch])
    if proc.returncode != 0:
        return (proc.stderr or proc.stdout or "").strip() or (
            f"git checkout {target_branch} failed"
        )
    return None


def _restore_target_clean(repo: Path, target_branch: str) -> str | None:
    """Restore the preflight-clean target worktree after a failed/blocked run.

    Preflight guarantees the repo started clean and all changes since then were
    made by this run's workers. Discarding uncommitted tracked/untracked worker
    output keeps committed audit branches intact and lets the next run pass
    preflight.
    """
    reset = _git(repo, ["reset", "--hard", "HEAD"])
    if reset.returncode != 0:
        detail = (reset.stderr or reset.stdout or "").strip()
        return detail or "git reset --hard HEAD failed"
    clean = _git(repo, ["clean", "-fd"])
    if clean.returncode != 0:
        detail = (clean.stderr or clean.stdout or "").strip()
        return detail or "git clean -fd failed"
    return _checkout_target(repo, target_branch)


def _repo_after(repo: Path) -> tuple[str | None, str | None, list[str]]:
    branch = _git(repo, ["symbolic-ref", "--quiet", "--short", "HEAD"])
    branch_after = branch.stdout.strip() if branch.returncode == 0 else None
    head = _git(repo, ["rev-parse", "--verify", "HEAD"])
    head_after = head.stdout.strip() if head.returncode == 0 else None
    status = _git(repo, ["status", "--porcelain", "--untracked-files=normal"])
    if status.returncode != 0:
        detail = (status.stderr or status.stdout or "").strip()
        return branch_after, head_after, [f"<status error: {detail}>"]
    return branch_after, head_after, status.stdout.splitlines()


def _latest_verdict(board: Board, task_id: str, state: dict | None) -> dict | None:
    if not isinstance(state, dict):
        return None
    verdict_id = state.get("last_verdict_id")
    if not isinstance(verdict_id, str) or not verdict_id:
        return None
    try:
        verdict = board.get_verdict(task_id, verdict_id)
    except Exception as exc:
        return {"verdict_id": verdict_id, "error": f"{type(exc).__name__}: {exc}"}
    checks = []
    for check in verdict.get("checks") or []:
        if not isinstance(check, dict):
            continue
        checks.append(
            {
                "id": check.get("id"),
                "exit_code": check.get("exit_code"),
                "reason": check.get("reason"),
                "log": check.get("log"),
            }
        )
    return {
        "verdict_id": verdict.get("verdict_id", verdict_id),
        "stage": verdict.get("stage"),
        "exit_code": verdict.get("exit_code"),
        "result": verdict.get("result"),
        "reason": verdict.get("reason"),
        "checks": checks,
    }


def _review_bundle_summary(task_dir: Path, round_num: Any) -> dict | None:
    if isinstance(round_num, bool) or not isinstance(round_num, int) or round_num < 1:
        round_num = 1
    rel_path = Path("reviews") / f"round-{round_num:03d}" / "bundle.json"
    path = task_dir / rel_path
    if not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except Exception as exc:
        return {
            "path": rel_path.as_posix(),
            "error": f"{type(exc).__name__}: {exc}",
        }
    if not isinstance(data, dict):
        return {"path": rel_path.as_posix(), "error": "bundle is not an object"}
    lenses = []
    raw_lenses = data.get("lenses")
    if isinstance(raw_lenses, list):
        for entry in raw_lenses:
            if not isinstance(entry, dict):
                continue
            patch = entry.get("patch")
            patch_path = patch.get("path") if isinstance(patch, dict) else None
            lenses.append(
                {
                    "role_id": entry.get("role_id"),
                    "mode": entry.get("mode"),
                    "exit_code": entry.get("exit_code"),
                    "patch": patch_path,
                }
            )
    raw_defects = data.get("defects")
    defects = []
    defect_count = 0
    if isinstance(raw_defects, list):
        defect_count = len(raw_defects)
        for item in raw_defects[:10]:
            if not isinstance(item, dict):
                continue
            defects.append(
                {
                    "file": item.get("file"),
                    "line": item.get("line"),
                    "rule_id": item.get("rule_id"),
                    "summary": item.get("summary"),
                }
            )
    return {
        "path": rel_path.as_posix(),
        "status": data.get("status"),
        "round": data.get("round"),
        "artifact_id": data.get("artifact_id"),
        "commit_sha": data.get("commit_sha"),
        "lenses": lenses,
        "defects": defects,
        "defect_count": defect_count,
        "applied_patches": data.get("applied_patches"),
    }


def _emit_precheck(message: str, **extra: Any) -> int:
    report = {
        "schema_version": REPORT_SCHEMA_VERSION,
        "status": "PRECHECK_FAILED",
        "error": message,
    }
    report.update(extra)
    print(json.dumps(report, ensure_ascii=False, separators=(",", ":")))
    return 2


def _write_report(task_dir: Path, report: dict) -> None:
    data = (json.dumps(report, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
    atomic_write_bytes(task_dir / "terminal_report.json", data)


def execute(args: argparse.Namespace) -> int:
    started = time.monotonic()
    codync_home = _resolve_codync_home(args.codync_home)
    repo_path = Path(args.repo).expanduser().resolve()
    lock_path = _lock_path_for_repo(repo_path)
    try:
        with file_lock(
            lock_path,
            timeout=0,
            name=f"collab run lock for {repo_path}",
        ):
            return _execute_locked(args, started, codync_home, repo_path)
    except StorageLockTimeout as exc:
        raise PreflightError(
            f"collab run lock busy for repo {repo_path}: {exc}"
        ) from exc


def _execute_locked(
    args: argparse.Namespace,
    started: float,
    codync_home: Path,
    repo_path: Path,
) -> int:
    spec_path = Path(args.spec).expanduser().resolve()
    board_root = (
        Path(args.board_root).expanduser().resolve()
        if args.board_root
        else (codync_home / "blackboard").resolve()
    )
    profile_path = (
        Path(args.profile).expanduser().resolve()
        if args.profile
        else (codync_home / "diy" / "team_profile.json").resolve()
    )
    worker_timeout = _positive_timeout(args)
    spec = _load_spec(spec_path)
    target_branch = _preflight_repo(repo_path, spec)
    if board_root.is_relative_to(repo_path):
        raise PreflightError(
            f"board root must not reside inside repo_root: {board_root}"
        )
    profile = _load_profile(profile_path)
    claude_setting = (
        os.environ.get("COLLAB_CLAUDE_BIN")
        or os.environ.get("BENCH_CLAUDE_BIN")
        or "claude"
    )
    resolved_claude = shutil.which(claude_setting)
    if not resolved_claude:
        raise PreflightError(f"claude executable not found: {claude_setting}")
    worker_script = BLACKBOARD_ROOT / "benchmarks" / "claude_worker.py"
    if not worker_script.is_file():
        raise PreflightError(f"claude worker script is missing: {worker_script}")

    board = Board(board_root)
    try:
        created = board.create_task(spec)
    except Exception as exc:
        raise PreflightError(f"could not create board task: {exc}") from exc
    task_id = str(created["task_id"])
    task_dir = board.task_dir(task_id)

    adapter_timeout = max(worker_timeout + 600, 3000)
    worker_cmd = [sys.executable, "-B", str(worker_script)]
    worker_env = {
        "CODYNC_HOME": str(codync_home),
        "PYTHONDONTWRITEBYTECODE": "1",
        "BENCH_CLAUDE_BIN": resolved_claude,
        "BENCH_CLAUDE_TIMEOUT": str(worker_timeout),
        "BENCH_SESSIONS_DIR": str(task_dir / "sessions"),
        "BENCH_ARM": "collab",
    }

    state: dict | None = None
    status = "ERROR"
    error: str | None = None
    merge_back: dict | None = None
    exit_code = 1
    final_artifact: dict | None = None

    try:
        adapter = CLIAdapter(
            developer_cmd=worker_cmd,
            lens_cmd=worker_cmd,
            notify_cmd=None,
            outbox_path=task_dir / "outbox" / "notifications.jsonl",
            env=worker_env,
            timeout=adapter_timeout,
        )
        runner = HighSpeedRunner(
            board,
            adapter,
            profile,
            actor_id=None,
            boss_active=None,
            auto_merge_back=False,
        )
        state = runner.run(task_id)
        if isinstance(state, dict) and state.get("state") == "DONE":
            refs = state.get("final_artifact")
            if (
                not isinstance(refs, dict)
                or not refs.get("branch")
                or not refs.get("commit_sha")
            ):
                status = "ERROR"
                error = "DONE result is missing final_artifact branch or commit_sha"
                checkout_error = _restore_target_clean(repo_path, target_branch)
                if checkout_error:
                    error += f"; restore target branch failed: {checkout_error}"
            else:
                final_artifact = refs
                checkout_error = _checkout_target(repo_path, target_branch)
                if checkout_error:
                    status = "MERGE_FAILED"
                    error = f"could not check out target branch: {checkout_error}"
                    restore_error = _restore_target_clean(repo_path, target_branch)
                    if restore_error:
                        error += f"; restore target branch failed: {restore_error}"
                else:
                    try:
                        merge_back = merge_patch_back(
                            repo_path,
                            str(refs["branch"]),
                            target_branch=target_branch,
                            commit_sha=str(refs["commit_sha"]),
                        )
                        status = "DONE"
                        exit_code = 0
                    except Exception as exc:
                        status = "MERGE_FAILED"
                        error = f"{type(exc).__name__}: {exc}"
                        restore_error = _restore_target_clean(repo_path, target_branch)
                        if restore_error:
                            error += f"; restore target branch failed: {restore_error}"
        elif isinstance(state, dict):
            status = str(state.get("state") or "ERROR")
            exit_code = 1
            checkout_error = _restore_target_clean(repo_path, target_branch)
            if checkout_error:
                error = f"restore target branch failed: {checkout_error}"
        else:
            status = "ERROR"
            error = "runner returned a non-object state"
            checkout_error = _restore_target_clean(repo_path, target_branch)
            if checkout_error:
                error += f"; restore target branch failed: {checkout_error}"
    except Exception as exc:
        status = "ERROR"
        error = f"{type(exc).__name__}: {exc}"
        exit_code = 1
        try:
            state = board.get_task(task_id)
        except Exception:
            pass
        checkout_error = _restore_target_clean(repo_path, target_branch)
        if checkout_error:
            error += f"; restore target branch failed: {checkout_error}"

    branch_after, head_after, repo_status_after = _repo_after(repo_path)
    if status == "DONE" and repo_status_after:
        status = "ERROR"
        exit_code = 1
        error = (
            "working tree is not clean after merge-back: "
            + "; ".join(repo_status_after[:10])
        )

    if not isinstance(state, dict):
        try:
            state = board.get_task(task_id)
        except Exception:
            state = None

    report = {
        "schema_version": REPORT_SCHEMA_VERSION,
        "status": status,
        "state": state.get("state") if isinstance(state, dict) else None,
        "task_id": task_id,
        "task_dir": str(task_dir),
        "repo_root": str(repo_path),
        "target_branch": target_branch,
        "base_commit": str(spec["workspace"]["base_commit"]),
        "round": state.get("round") if isinstance(state, dict) else None,
        "failed_rounds": state.get("failed_rounds") if isinstance(state, dict) else None,
        "max_failed_rounds": (
            state.get("max_failed_rounds") if isinstance(state, dict) else None
        ),
        "blocked_reason": (
            state.get("blocked_reason") if isinstance(state, dict) else None
        ),
        "final_artifact": final_artifact,
        "merge_back": merge_back,
        "branch_after": branch_after,
        "head_after": head_after,
        "repo_status_after": repo_status_after,
        "repo_clean_after": not repo_status_after,
        "latest_verdict": _latest_verdict(board, task_id, state),
        "review_bundle": _review_bundle_summary(
            task_dir, state.get("round") if isinstance(state, dict) else None
        ),
        "worker_timeout_seconds": worker_timeout,
        "adapter_timeout_seconds": adapter_timeout,
        "duration_s": round(time.monotonic() - started, 3),
        "error": error,
    }
    _write_report(task_dir, report)
    print(json.dumps(report, ensure_ascii=False, separators=(",", ":")))
    return exit_code


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="collab_runner.py",
        description="Run a blackboard HighSpeedRunner collaboration against a clean git repo",
    )
    sub = parser.add_subparsers(dest="command", required=True)
    run_parser = sub.add_parser("run", help="run a collaboration task")
    run_parser.add_argument("--repo", required=True)
    run_parser.add_argument("--spec", required=True)
    run_parser.add_argument("--codync-home")
    run_parser.add_argument("--board-root")
    run_parser.add_argument("--profile")
    run_parser.add_argument("--timeout", type=int)
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.command != "run":
        return _emit_precheck(f"unsupported command: {args.command!r}")
    try:
        return execute(args)
    except PreflightError as exc:
        return _emit_precheck(str(exc))


if __name__ == "__main__":
    raise SystemExit(main())
