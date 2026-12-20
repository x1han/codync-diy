#!/usr/bin/env python3
"""Run the blackboard arm of the dual-repo benchmark in a child process."""

from __future__ import annotations

import argparse
import datetime as _dt
import json
import os
import sys
import threading
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from adapters.cli_adapter import CLIAdapter  # noqa: E402
from core.board import Board  # noqa: E402
from core.dispatcher import Dispatcher  # noqa: E402
from benchmarks.seed_repos import TASKS  # noqa: E402


def utc_now() -> str:
    return _dt.datetime.now(_dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def build_spec(repo_root: str, base_commit: str, name: str) -> dict:
    task = TASKS[name]
    objective = task["objective"]
    if name == "ledger":
        # Ledger task also confirms frozen test path handling.
        pass
    return {
        "schema_version": "1.1.0",
        "task_id": task["task_id"],
        "title": task["title"],
        "objective": objective,
        "workspace": {"repo_root": repo_root, "base_commit": base_commit},
        "frozen_boundaries": {"paths": ["tests/**"]},
        "acceptance_commands": [
            {"id": "unit-tests", "command": task["acceptance_command"]}
        ],
        "max_failed_rounds": 2,
        "created_at": utc_now(),
    }


def summarize_task(board: Board, task_id: str) -> dict:
    state = board.get_task(task_id)
    history = board.get_history(task_id)
    events = [record["event"] for record in history]
    verdicts = []
    for record in history:
        payload = record.get("payload") or {}
        if record["event"] in (
            "GATE_PASS",
            "GATE_FAIL",
            "GATE_UNDECIDABLE",
            "VERIFY_PASS",
            "VERIFY_FAIL",
            "VERIFY_UNDECIDABLE",
        ):
            verdicts.append(
                {
                    "event": record["event"],
                    "stage": payload.get("stage"),
                    "exit_code": payload.get("exit_code"),
                    "reason": payload.get("reason"),
                    "round": payload.get("round"),
                    "verdict_id": payload.get("verdict_id"),
                }
            )
    return {
        "state": state,
        "events": events,
        "verdicts": verdicts,
    }


def main(argv=None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--ledger-repo", required=True)
    parser.add_argument("--ledger-base", required=True)
    parser.add_argument("--report-repo", required=True)
    parser.add_argument("--report-base", required=True)
    parser.add_argument("--board-root", required=True)
    parser.add_argument("--outbox-dir", required=True)
    parser.add_argument("--sessions-dir", required=True)
    parser.add_argument("--result", required=True)
    parser.add_argument("--worker", default=str(Path(__file__).resolve().parent / "claude_worker.py"))
    parser.add_argument("--claude-bin", default=os.environ.get("BENCH_CLAUDE_BIN", "claude"))
    parser.add_argument("--per-session-timeout", type=int, default=300)
    parser.add_argument("--join-timeout", type=float, default=870.0)
    args = parser.parse_args(argv)

    board_root = Path(args.board_root)
    outbox_dir = Path(args.outbox_dir)
    sessions_dir = Path(args.sessions_dir)
    outbox_dir.mkdir(parents=True, exist_ok=True)
    sessions_dir.mkdir(parents=True, exist_ok=True)
    board = Board(board_root)

    specs = {
        "ledger": build_spec(args.ledger_repo, args.ledger_base, "ledger"),
        "report": build_spec(args.report_repo, args.report_base, "report"),
    }
    for spec in specs.values():
        board.create_task(spec)

    task_results: dict[str, dict] = {}
    errors: dict[str, str] = {}
    lock = threading.Lock()

    env = {
        "BENCH_SESSIONS_DIR": str(sessions_dir),
        "BENCH_ARM": "board",
        "BENCH_CLAUDE_BIN": args.claude_bin,
        "BENCH_CLAUDE_TIMEOUT": str(args.per_session_timeout),
    }
    worker = [sys.executable, args.worker]

    def run_one(name: str) -> None:
        task_id = specs[name]["task_id"]
        adapter = CLIAdapter(
            developer_cmd=worker,
            verifier_cmd=worker,
            lens_cmd=worker,
            timeout=args.per_session_timeout + 30,
            outbox_path=outbox_dir / f"{task_id}.jsonl",
            env=env,
        )
        try:
            Dispatcher(board, adapter).run(task_id)
            summary = summarize_task(board, task_id)
        except Exception as exc:  # noqa: BLE001
            with lock:
                errors[task_id] = f"{type(exc).__name__}: {exc}"
            try:
                summary = summarize_task(board, task_id)
            except Exception as inner:  # noqa: BLE001
                summary = {"error": f"could not summarize task: {inner}"}
        with lock:
            task_results[task_id] = summary

    threads = {}
    start = time.monotonic()
    for name in ("ledger", "report"):
        thread = threading.Thread(target=run_one, args=(name,), daemon=True)
        thread.start()
        threads[name] = thread
    deadline = start + args.join_timeout
    for name, thread in threads.items():
        remaining = max(0.0, deadline - time.monotonic())
        thread.join(timeout=remaining)
        if thread.is_alive():
            with lock:
                errors.setdefault(
                    specs[name]["task_id"],
                    f"board task timed out after {args.join_timeout}s",
                )
    wall = round(time.monotonic() - start, 3)

    all_done = True
    for name in ("ledger", "report"):
        task_id = specs[name]["task_id"]
        result = task_results.get(task_id)
        if not result or (result.get("state") or {}).get("state") != "DONE":
            all_done = False
    passed = not errors and all_done and len(task_results) == 2
    output = {
        "schema_version": "1.0.0",
        "arm": "blackboard",
        "pass": passed,
        "wall_clock_seconds": wall,
        "errors": errors,
        "tasks": task_results,
    }
    result_path = Path(args.result)
    result_path.parent.mkdir(parents=True, exist_ok=True)
    result_path.write_text(
        json.dumps(output, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    return 0 if passed else 1


if __name__ == "__main__":
    raise SystemExit(main())
