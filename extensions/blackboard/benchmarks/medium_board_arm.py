#!/usr/bin/env python3
"""Run the blackboard arm of a medium benchmark scenario in a child process.

The manifest JSON describes the scenario and its repositories.  One top-level
board task is created per repository and all tasks run concurrently through
the normal CLIAdapter + Dispatcher + GateRunner + verifier path.
"""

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


def utc_now() -> str:
    return _dt.datetime.now(_dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def build_spec(repo: dict) -> dict:
    return {
        "schema_version": "1.1.0",
        "task_id": repo["task_id"],
        "title": repo["title"],
        "objective": repo["objective"],
        "workspace": {
            "repo_root": repo["repo_root"],
            "base_commit": repo["base_commit"],
        },
        "frozen_boundaries": {"paths": ["tests/**"]},
        "acceptance_commands": [
            {
                "id": "unit-tests",
                "command": repo.get("acceptance_command")
                or "python3 -m unittest discover -s tests",
            }
        ],
        "max_failed_rounds": 2,
        "created_at": utc_now(),
    }


def summarize_task(board: Board, task_id: str, repo_name: str) -> dict:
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
            "ESCALATE",
            "NOTIFY_ACK",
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
        "repo": repo_name,
        "task_id": task_id,
        "state": state.get("state"),
        "round": state.get("round"),
        "failed_rounds": state.get("failed_rounds"),
        "blocked_reason": state.get("blocked_reason"),
        "child_task_ids": state.get("child_task_ids"),
        "terminal_reason": state.get("terminal_reason"),
        "events": events,
        "verdicts": verdicts,
        "board_state": state,
    }


def main(argv=None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--manifest", required=True)
    parser.add_argument("--board-root", required=True)
    parser.add_argument("--outbox-dir", required=True)
    parser.add_argument("--sessions-dir", required=True)
    parser.add_argument("--result", required=True)
    parser.add_argument(
        "--worker",
        default=str(Path(__file__).resolve().parent / "claude_worker.py"),
    )
    parser.add_argument(
        "--claude-bin", default=os.environ.get("BENCH_CLAUDE_BIN", "claude")
    )
    parser.add_argument("--per-session-timeout", type=int, default=300)
    parser.add_argument("--join-timeout", type=float, default=870.0)
    args = parser.parse_args(argv)

    manifest = json.loads(Path(args.manifest).read_text(encoding="utf-8"))
    repos = manifest["repos"]
    board_root = Path(args.board_root)
    outbox_dir = Path(args.outbox_dir)
    sessions_dir = Path(args.sessions_dir)
    outbox_dir.mkdir(parents=True, exist_ok=True)
    sessions_dir.mkdir(parents=True, exist_ok=True)
    board = Board(board_root)

    specs = {}
    for repo in repos:
        spec = build_spec(repo)
        board.create_task(spec)
        specs[repo["name"]] = spec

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

    def run_one(repo_name: str) -> None:
        task_id = specs[repo_name]["task_id"]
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
            summary = summarize_task(board, task_id, repo_name)
        except Exception as exc:  # noqa: BLE001
            with lock:
                errors[task_id] = f"{type(exc).__name__}: {exc}"
            try:
                summary = summarize_task(board, task_id, repo_name)
            except Exception as inner:  # noqa: BLE001
                summary = {"repo": repo_name, "task_id": task_id, "error": str(inner)}
        with lock:
            task_results[task_id] = summary

    threads = {}
    start = time.monotonic()
    for repo in repos:
        name = repo["name"]
        thread = threading.Thread(target=run_one, args=(name,), daemon=True)
        thread.start()
        threads[name] = thread
    deadline = start + args.join_timeout
    for repo in repos:
        name = repo["name"]
        thread = threads[name]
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
    any_blocked = False
    for repo in repos:
        task_id = specs[repo["name"]]["task_id"]
        result = task_results.get(task_id)
        if not result:
            all_done = False
            continue
        state_name = result.get("state")
        if state_name == "BLOCKED_FOR_HUMAN":
            any_blocked = True
        if state_name != "DONE":
            all_done = False
    passed = not errors and all_done and not any_blocked and len(task_results) == len(repos)
    output = {
        "schema_version": "1.0.0",
        "arm": "blackboard",
        "scenario_id": manifest.get("id"),
        "pass": passed,
        "blocked": any_blocked,
        "wall_clock_seconds": wall,
        "errors": errors,
        "tasks": task_results,
    }
    result_path = Path(args.result)
    result_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = result_path.with_name(result_path.name + ".tmp")
    tmp_path.write_text(
        json.dumps(output, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    os.replace(tmp_path, result_path)
    return 0 if passed else 1


if __name__ == "__main__":
    raise SystemExit(main())
