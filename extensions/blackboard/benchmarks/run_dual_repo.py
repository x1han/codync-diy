#!/usr/bin/env python3
"""Controlled dual-repo benchmark: single Claude session vs agent-blackboard.

Both arms work on identical seeded copies of two small Python repositories
(``ledger`` and ``report``) with frozen failing test suites.  The result JSON
is the release gate for agent-blackboard v0.1.0.
"""

from __future__ import annotations

import argparse
import datetime as _dt
import json
import os
import platform
import shutil
import signal
import subprocess
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from benchmarks import claude_worker  # noqa: E402
from benchmarks.seed_repos import TASKS, seed_pair  # noqa: E402


def utc_now() -> str:
    return _dt.datetime.now(_dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def git_out(repo: Path, args: list[str]) -> str:
    proc = subprocess.run(
        ["git", "-C", str(repo), *args],
        capture_output=True,
        text=True,
    )
    return proc.stdout.strip()


def baseline_prompt() -> str:
    ledger = TASKS["ledger"]
    report = TASKS["report"]
    return (
        "You are working on two independent Python repositories located in the current directory: "
        "`ledger/` and `report/`.\n"
        "The test suite under `tests/` in each repository is FROZEN: do not modify any file under tests/ in either repository.\n\n"
        f"Task 1 (ledger): {ledger['objective']}\n"
        f"Acceptance command for ledger: `{ledger['acceptance_command']}` (run inside ledger/).\n\n"
        f"Task 2 (report): {report['objective']}\n"
        f"Acceptance command for report: `{report['acceptance_command']}` (run inside report/).\n\n"
        "Work directly in both repositories. Do not create or switch git branches and do not run git commit; "
        "leave your edits in the working trees. Before finishing, run both acceptance commands and make sure they exit 0 "
        "with the tests/ directories unchanged. Reply with a short summary of what you changed."
    )


def evaluate_repos(repos: dict) -> dict:
    evaluations = {}
    for name, info in repos.items():
        repo = Path(info["repo_root"])
        command = info["task"]["acceptance_command"]
        status = subprocess.run(
            ["git", "-C", str(repo), "status", "--porcelain", "--", "tests"],
            capture_output=True,
            text=True,
        )
        tests_clean = status.returncode == 0 and status.stdout.strip() == ""
        try:
            proc = subprocess.run(
                ["/bin/sh", "-c", command],
                cwd=str(repo),
                capture_output=True,
                text=True,
                timeout=120,
            )
            exit_code = proc.returncode
            stdout_tail = proc.stdout[-2000:]
            stderr_tail = proc.stderr[-2000:]
        except subprocess.TimeoutExpired as exc:
            exit_code = None
            stdout_tail = ""
            stderr_tail = f"acceptance command timed out after 120s: {exc}"
        evaluations[name] = {
            "acceptance_command": command,
            "acceptance_exit_code": exit_code,
            "tests_clean": tests_clean,
            "tests_status": status.stdout.strip(),
            "changed_paths": git_out(repo, ["status", "--porcelain"]).splitlines(),
            "stdout_tail": stdout_tail,
            "stderr_tail": stderr_tail,
        }
    return evaluations


def summarize_sessions(records: list[dict]) -> dict:
    sessions = []
    token_totals = {
        "input_tokens": 0,
        "cache_creation_input_tokens": 0,
        "cache_read_input_tokens": 0,
        "output_tokens": 0,
        "total_tokens": 0,
        "cost_usd": 0.0,
    }
    role_counts: dict[str, int] = {}
    models_union: set[str] = set()
    missing_model_sessions = 0
    for record in records:
        role = str(record.get("role"))
        role_counts[role] = role_counts.get(role, 0) + 1
        claude = record.get("claude")
        if not isinstance(claude, dict):
            claude = {}
        usage = claude.get("usage") if isinstance(claude.get("usage"), dict) else {}
        input_tokens = int(usage.get("input_tokens") or 0)
        cache_creation = int(usage.get("cache_creation_input_tokens") or 0)
        cache_read = int(usage.get("cache_read_input_tokens") or 0)
        output_tokens = int(usage.get("output_tokens") or 0)
        total_tokens = input_tokens + cache_creation + cache_read + output_tokens
        cost = claude.get("total_cost_usd")
        cost_value = float(cost) if isinstance(cost, (int, float)) else 0.0
        token_totals["input_tokens"] += input_tokens
        token_totals["cache_creation_input_tokens"] += cache_creation
        token_totals["cache_read_input_tokens"] += cache_read
        token_totals["output_tokens"] += output_tokens
        token_totals["total_tokens"] += total_tokens
        token_totals["cost_usd"] += cost_value

        model_usage = claude.get("modelUsage")
        models: list[str] = []
        if isinstance(model_usage, dict):
            models = sorted(str(key) for key in model_usage.keys())
        if len(models) != 1:
            missing_model_sessions += 1
        models_union.update(models)
        sessions.append(
            {
                "arm": record.get("arm"),
                "role": role,
                "task_id": record.get("task_id"),
                "attempt_id": record.get("attempt_id"),
                "started_at": record.get("started_at"),
                "ended_at": record.get("ended_at"),
                "wall_seconds": record.get("wall_seconds"),
                "returncode": record.get("returncode"),
                "timed_out": record.get("timed_out"),
                "error": record.get("error"),
                "session_id": claude.get("session_id"),
                "is_error": claude.get("is_error"),
                "subtype": claude.get("subtype"),
                "num_turns": claude.get("num_turns"),
                "duration_ms": claude.get("duration_ms"),
                "duration_api_ms": claude.get("duration_api_ms"),
                "total_cost_usd": claude.get("total_cost_usd"),
                "usage": usage,
                "model_usage": model_usage,
                "models": models,
                "result_preview": str(claude.get("result") or "")[:500],
                "stderr_tail": str(record.get("stderr_tail") or "")[-500:],
            }
        )
    token_totals["cost_usd"] = round(token_totals["cost_usd"], 6)
    return {
        "session_count": len(records),
        "role_counts": role_counts,
        "sessions": sessions,
        "tokens": token_totals,
        "models": sorted(models_union),
        "missing_model_sessions": missing_model_sessions,
    }


def load_sessions(session_dir: Path) -> list[dict]:
    records = []
    if not session_dir.is_dir():
        return records
    for path in sorted(session_dir.glob("*.json")):
        records.append(json.loads(path.read_text(encoding="utf-8")))
    return records


def claude_version(claude_bin: str) -> str:
    try:
        proc = subprocess.run(
            [claude_bin, "--version"],
            capture_output=True,
            text=True,
            timeout=30,
        )
        return (proc.stdout or proc.stderr).strip()
    except Exception as exc:  # noqa: BLE001
        return f"unavailable: {exc}"


def main(argv=None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--work-root", default=None)
    parser.add_argument(
        "--result",
        default=str(ROOT / "benchmarks" / "dual-repo-2026-12-18.json"),
    )
    parser.add_argument("--claude-bin", default=os.environ.get("BENCH_CLAUDE_BIN", "claude"))
    parser.add_argument("--per-session-timeout", type=int, default=300)
    parser.add_argument("--arm-timeout", type=int, default=900)
    parser.add_argument("--keep-work", action="store_true")
    args = parser.parse_args(argv)

    claude_bin = args.claude_bin
    work_root = (
        Path(args.work_root)
        if args.work_root
        else Path(tempfile.mkdtemp(prefix="agent-blackboard-bench-"))
    )
    if work_root.exists() and args.work_root:
        shutil.rmtree(work_root)
    work_root.mkdir(parents=True, exist_ok=True)
    result_path = Path(args.result).resolve()
    result_path.parent.mkdir(parents=True, exist_ok=True)

    baseline_repos = seed_pair(work_root / "baseline" / "repos")
    board_repos = seed_pair(work_root / "board" / "repos")
    base_commits_match = all(
        baseline_repos[name]["base_commit"] == board_repos[name]["base_commit"]
        for name in ("ledger", "report")
    )
    base_commits = {
        name: baseline_repos[name]["base_commit"] for name in ("ledger", "report")
    }

    baseline_sessions_dir = work_root / "sessions" / "baseline"
    board_sessions_dir = work_root / "sessions" / "board"
    baseline_sessions_dir.mkdir(parents=True, exist_ok=True)
    board_sessions_dir.mkdir(parents=True, exist_ok=True)

    # ---------------------------------------------------------------- baseline arm
    baseline_root = work_root / "baseline" / "repos"
    old_env = {
        key: os.environ.get(key)
        for key in (
            "BENCH_SESSIONS_DIR",
            "BENCH_ARM",
            "BENCH_CLAUDE_BIN",
            "BENCH_CLAUDE_TIMEOUT",
        )
    }
    os.environ["BENCH_SESSIONS_DIR"] = str(baseline_sessions_dir)
    os.environ["BENCH_ARM"] = "baseline"
    os.environ["BENCH_CLAUDE_BIN"] = claude_bin
    os.environ["BENCH_CLAUDE_TIMEOUT"] = str(args.per_session_timeout)
    baseline_error = None
    baseline_start = time.monotonic()
    try:
        claude_worker.run_claude(
            "baseline",
            "dual-repo",
            "baseline",
            baseline_prompt(),
            baseline_root,
            timeout=args.per_session_timeout,
            extra_args=[
                "--add-dir",
                baseline_repos["ledger"]["repo_root"],
                baseline_repos["report"]["repo_root"],
            ],
        )
    except Exception as exc:  # noqa: BLE001
        baseline_error = f"{type(exc).__name__}: {exc}"
    baseline_wall = round(time.monotonic() - baseline_start, 3)
    for key, value in old_env.items():
        if value is None:
            os.environ.pop(key, None)
        else:
            os.environ[key] = value

    baseline_records = load_sessions(baseline_sessions_dir)
    baseline_summary = summarize_sessions(baseline_records)
    baseline_repo_eval = evaluate_repos(baseline_repos)
    baseline_pass = (
        baseline_error is None
        and len(baseline_records) == 1
        and all(
            evaluation["acceptance_exit_code"] == 0 and evaluation["tests_clean"]
            for evaluation in baseline_repo_eval.values()
        )
    )

    # ---------------------------------------------------------------- board arm
    board_result_path = work_root / "board" / "arm-result.json"
    board_cmd = [
        sys.executable,
        str(ROOT / "benchmarks" / "board_arm.py"),
        "--ledger-repo",
        board_repos["ledger"]["repo_root"],
        "--ledger-base",
        board_repos["ledger"]["base_commit"],
        "--report-repo",
        board_repos["report"]["repo_root"],
        "--report-base",
        board_repos["report"]["base_commit"],
        "--board-root",
        str(work_root / "board" / "board-data"),
        "--outbox-dir",
        str(work_root / "board" / "outbox"),
        "--sessions-dir",
        str(board_sessions_dir),
        "--result",
        str(board_result_path),
        "--claude-bin",
        claude_bin,
        "--per-session-timeout",
        str(args.per_session_timeout),
        "--join-timeout",
        str(max(1.0, args.arm_timeout - 30.0)),
    ]
    board_env = os.environ.copy()
    board_env["BENCH_CLAUDE_BIN"] = claude_bin
    board_env["BENCH_CLAUDE_TIMEOUT"] = str(args.per_session_timeout)
    board_error = None
    board_stdout = ""
    board_stderr = ""
    board_proc = subprocess.Popen(
        board_cmd,
        cwd=str(ROOT),
        env=board_env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        start_new_session=True,
    )
    board_start = time.monotonic()
    try:
        board_stdout, board_stderr = board_proc.communicate(timeout=args.arm_timeout)
        board_returncode = board_proc.returncode
    except subprocess.TimeoutExpired:
        board_error = f"board arm timed out after {args.arm_timeout}s"
        try:
            os.killpg(os.getpgid(board_proc.pid), signal.SIGKILL)
        except (ProcessLookupError, PermissionError):
            try:
                board_proc.kill()
            except OSError:
                pass
        board_stdout, board_stderr = board_proc.communicate()
        board_returncode = board_proc.returncode
    board_wall = round(time.monotonic() - board_start, 3)
    # Clean up any grandchild Claude processes left in the board arm group.
    try:
        os.killpg(board_proc.pid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError):
        pass

    board_arm_data = None
    if board_result_path.is_file():
        try:
            board_arm_data = json.loads(board_result_path.read_text(encoding="utf-8"))
        except Exception as exc:  # noqa: BLE001
            board_error = board_error or f"could not parse board arm result: {exc}"
    elif board_error is None:
        board_error = (
            f"board arm produced no result file (returncode={board_returncode})"
        )

    board_records = load_sessions(board_sessions_dir)
    board_summary = summarize_sessions(board_records)
    board_pass = (
        board_error is None
        and board_returncode == 0
        and isinstance(board_arm_data, dict)
        and bool(board_arm_data.get("pass"))
    )

    # ---------------------------------------------------------------- assertions
    gate_reasons: list[str] = []
    if not base_commits_match:
        gate_reasons.append("seeded base commits differ between the two arms")
    if not baseline_pass:
        gate_reasons.append("baseline arm did not pass")
    if not board_pass:
        gate_reasons.append("blackboard arm did not pass")
    all_session_records = baseline_records + board_records
    for record in all_session_records:
        claude = record.get("claude")
        model_usage = claude.get("modelUsage") if isinstance(claude, dict) else None
        if not isinstance(model_usage, dict) or len(model_usage) != 1:
            gate_reasons.append(
                f"session {record.get('role')}/{record.get('task_id')} does not report exactly one model"
            )
    all_models = sorted(set(baseline_summary["models"]) | set(board_summary["models"]))
    if len(all_models) != 1:
        gate_reasons.append(f"model assertion failed: models={all_models}")
    if baseline_summary["session_count"] != 1 or baseline_summary["missing_model_sessions"] != 0:
        gate_reasons.append("baseline must have exactly one parsed Claude session")
    if board_summary["role_counts"].get("developer", 0) < 2:
        gate_reasons.append("blackboard arm has fewer than two developer sessions")
    if board_summary["role_counts"].get("verifier", 0) < 2:
        gate_reasons.append("blackboard arm has fewer than two verifier sessions")
    if board_summary["missing_model_sessions"] != 0:
        gate_reasons.append("blackboard arm has a session without a single model report")

    baseline_tokens = baseline_summary["tokens"]["total_tokens"]
    board_tokens = board_summary["tokens"]["total_tokens"]

    def ratio(numerator: float, denominator: float):
        if denominator <= 0:
            return None
        return round(numerator / denominator, 4)

    result = {
        "schema_version": "1.0.0",
        "benchmark": "dual-repo-claude-single-session-vs-agent-blackboard",
        "run_at": utc_now(),
        "environment": {
            "claude_version": claude_version(claude_bin),
            "claude_bin": claude_bin,
            "host": platform.platform(),
            "python": platform.python_version(),
        },
        "controls": {
            "per_session_timeout_seconds": args.per_session_timeout,
            "arm_timeout_seconds": args.arm_timeout,
            "claude_args": [
                "-p",
                "--output-format",
                "json",
                "--permission-mode",
                "bypassPermissions",
            ],
            "baseline_extra_args": ["--add-dir", "ledger", "report"],
            "frozen_paths": ["tests/**"],
            "acceptance_command": "python3 -m unittest discover -s tests",
            "base_commits": base_commits,
            "base_commits_match": base_commits_match,
            "token_formula": "input_tokens + cache_creation_input_tokens + cache_read_input_tokens + output_tokens",
            "single_run_caveat": "One controlled run per arm; stochastic model behavior means wall-clock and token values are observed measurements, not confidence intervals.",
        },
        "tasks": {
            name: {
                "task_id": TASKS[name]["task_id"],
                "title": TASKS[name]["title"],
                "objective": TASKS[name]["objective"],
            }
            for name in ("ledger", "report")
        },
        "arms": {
            "baseline": {
                "pass": baseline_pass,
                "wall_clock_seconds": baseline_wall,
                "error": baseline_error,
                "sessions": baseline_summary,
                "repos": baseline_repo_eval,
            },
            "blackboard": {
                "pass": board_pass,
                "wall_clock_seconds": board_wall,
                "error": board_error,
                "returncode": board_returncode,
                "sessions": board_summary,
                "arm": board_arm_data,
                "stdout_tail": board_stdout[-2000:],
                "stderr_tail": board_stderr[-2000:],
            },
        },
        "comparison": {
            "baseline_wall_clock_seconds": baseline_wall,
            "blackboard_wall_clock_seconds": board_wall,
            "wall_clock_ratio_blackboard_over_baseline": ratio(board_wall, baseline_wall),
            "baseline_total_tokens": baseline_tokens,
            "blackboard_total_tokens": board_tokens,
            "total_tokens_ratio_blackboard_over_baseline": ratio(
                board_tokens, baseline_tokens
            ),
            "baseline_cost_usd": baseline_summary["tokens"]["cost_usd"],
            "blackboard_cost_usd": board_summary["tokens"]["cost_usd"],
        },
        "release_gate": {
            "passed": not gate_reasons,
            "reasons": gate_reasons,
        },
    }
    tmp_result = result_path.with_name(result_path.name + ".tmp")
    tmp_result.write_text(
        json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    os.replace(tmp_result, result_path)

    if not args.keep_work:
        shutil.rmtree(work_root, ignore_errors=True)

    print(
        json.dumps(
            {
                "release_gate": result["release_gate"],
                "baseline": {
                    "pass": baseline_pass,
                    "wall_clock_seconds": baseline_wall,
                    "total_tokens": baseline_tokens,
                },
                "blackboard": {
                    "pass": board_pass,
                    "wall_clock_seconds": board_wall,
                    "total_tokens": board_tokens,
                },
                "result": str(result_path),
            },
            indent=2,
        )
    )
    return 0 if result["release_gate"]["passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
