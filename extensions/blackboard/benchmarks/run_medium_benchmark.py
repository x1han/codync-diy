#!/usr/bin/env python3
"""Controlled medium benchmark: single Claude session vs agent-blackboard.

Each scenario contains three independent seeded Python repositories with
frozen visible tests.  The baseline arm is one Claude session over all three
repositories; the blackboard arm runs three concurrent top-level board tasks
using the normal CLIAdapter/Dispatcher/GateRunner/verifier path.  Hidden
checks live only in the benchmark harness and are evaluated after each arm.
"""

from __future__ import annotations

import argparse
import datetime as _dt
import hashlib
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

from benchmarks import claude_worker, medium_scenarios  # noqa: E402
from benchmarks.run_dual_repo import (  # noqa: E402
    claude_version,
    load_sessions,
    summarize_sessions,
)
from benchmarks.scenarios import SCENARIO_IDS, get_scenario  # noqa: E402

DEFAULT_RESULT = ROOT / "benchmarks" / "medium-2026-12-18.json"
CLAUDE_ARGS = [
    "-p",
    "--output-format",
    "json",
    "--permission-mode",
    "bypassPermissions",
]


def utc_now() -> str:
    return _dt.datetime.now(_dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def fixture_fingerprint(scenario_id: str) -> str:
    scenario = get_scenario(scenario_id)
    payload = {"id": scenario["id"], "repos": {}}
    for name, spec in sorted(scenario["repos"].items()):
        payload["repos"][name] = {
            "files": medium_scenarios.repo_files(spec, reference=False),
            "hidden_checks": spec.get("hidden_checks", {}),
        }
    encoded = json.dumps(payload, sort_keys=True, ensure_ascii=False).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def baseline_prompt(scenario_id: str) -> str:
    scenario = get_scenario(scenario_id)
    repos = scenario["repos"]
    repo_names = list(repos.keys())
    lines = [
        f"You are working on {len(repo_names)} independent Python repositories located in the current directory: "
        + ", ".join(f"`{name}/`" for name in repo_names)
        + ".",
        "The test suite under `tests/` in each repository is FROZEN: do not modify any file under tests/ in any repository.",
        "",
    ]
    for index, name in enumerate(repo_names, 1):
        spec = repos[name]
        lines.append(f"Task {index} ({name}): {spec['objective']}")
        lines.append(
            f"Acceptance command for {name}: `{medium_scenarios.ACCEPTANCE_COMMAND}` (run inside {name}/)."
        )
        lines.append("")
    lines.extend(
        [
            "Work directly in all repositories. Do not create or switch git branches and do not run git commit; "
            "leave your edits in the working trees. Before finishing, run every acceptance command and make sure "
            "each exits 0 with the tests/ directories unchanged. Reply with a short summary of what you changed.",
        ]
    )
    return "\n".join(lines)


def arm_eval_summary(scenario_data: dict, scenario_id: str) -> dict:
    evaluations = medium_scenarios.evaluate_scenario_repos(scenario_data, scenario_id)
    hidden = {"total": 0, "passed": 0, "failed": 0}
    for name, evaluation in evaluations.items():
        repo_hidden = evaluation.get("hidden") or {}
        hidden["total"] += int(repo_hidden.get("total") or 0)
        hidden["passed"] += int(repo_hidden.get("passed") or 0)
        hidden["failed"] += int(repo_hidden.get("failed") or 0)
    return evaluations, hidden


def visible_all_pass(evaluations: dict) -> bool:
    if not evaluations:
        return False
    return all(
        evaluation.get("acceptance_exit_code") == 0
        and evaluation.get("tests_clean")
        for evaluation in evaluations.values()
    )


def defect_escape(evaluations: dict) -> dict:
    count = 0
    details = []
    for repo_name, evaluation in evaluations.items():
        visible_ok = (
            evaluation.get("acceptance_exit_code") == 0
            and evaluation.get("tests_clean")
        )
        if not visible_ok:
            continue
        for check in (evaluation.get("hidden") or {}).get("checks", []):
            if check.get("passed"):
                continue
            count += 1
            details.append(
                {
                    "repo": repo_name,
                    "check_id": check.get("id"),
                    "detail": str(check.get("detail") or "")[:500],
                }
            )
    return {"count": count, "details": details}


def compact_board_tasks(board_arm_data: dict) -> dict:
    tasks = {}
    for task_id, summary in (board_arm_data.get("tasks") or {}).items():
        tasks[task_id] = {
            "repo": summary.get("repo"),
            "task_id": summary.get("task_id", task_id),
            "state": summary.get("state"),
            "round": summary.get("round"),
            "failed_rounds": summary.get("failed_rounds"),
            "blocked_reason": summary.get("blocked_reason"),
            "terminal_reason": summary.get("terminal_reason"),
            "child_task_ids": summary.get("child_task_ids"),
            "events": summary.get("events") or [],
            "verdicts": summary.get("verdicts") or [],
        }
    return tasks


def board_metrics(board_arm_data: dict | None, errors: dict, blocked: bool) -> dict:
    tasks = compact_board_tasks(board_arm_data or {})
    states = [task.get("state") for task in tasks.values()]
    rounds = [task.get("round") or 0 for task in tasks.values()]
    failed_rounds = [task.get("failed_rounds") or 0 for task in tasks.values()]
    events = [event for task in tasks.values() for event in task.get("events", [])]
    retry_events = [
        event
        for event in events
        if event in ("GATE_FAIL", "VERIFY_FAIL", "VERIFY_UNDECIDABLE")
    ]
    escalations = [
        event
        for event in events
        if event in ("ESCALATE", "BLOCKED_FOR_HUMAN")
    ]
    all_done = bool(tasks) and all(state == "DONE" for state in states)
    terminal = bool(tasks) and all(
        state in ("DONE", "BLOCKED_FOR_HUMAN") for state in states
    )
    return {
        "tasks": tasks,
        "terminal": terminal,
        "all_done": all_done,
        "blocked": bool(blocked)
        or any(state == "BLOCKED_FOR_HUMAN" for state in states),
        "task_count": len(tasks),
        "terminal_states": states,
        "max_round": max(rounds) if rounds else 0,
        "rounds_by_task": {
            task_id: {
                "state": summary.get("state"),
                "round": summary.get("round"),
                "failed_rounds": summary.get("failed_rounds"),
                "blocked_reason": summary.get("blocked_reason"),
            }
            for task_id, summary in tasks.items()
        },
        "total_failed_rounds": sum(failed_rounds),
        "event_count": len(events),
        "retry_events": retry_events,
        "intervention_events": escalations,
        "human_interventions": 0,
    }


def _descendant_pids(root_pid: int) -> list[int]:
    try:
        entries = list(Path("/proc").iterdir())
    except OSError:
        return []
    children: dict[int, list[int]] = {}
    for entry in entries:
        if not entry.name.isdigit():
            continue
        pid = int(entry.name)
        try:
            stat = (entry / "stat").read_text(encoding="utf-8", errors="replace")
            after_comm = stat.rsplit(")", 1)[1].split()
            ppid = int(after_comm[1])
        except (OSError, ValueError, IndexError):
            continue
        children.setdefault(ppid, []).append(pid)
    descendants: list[int] = []
    stack = [root_pid]
    seen = {root_pid}
    while stack:
        current = stack.pop()
        for child in children.get(current, []):
            if child not in seen:
                seen.add(child)
                descendants.append(child)
                stack.append(child)
    return descendants


def _kill_process_tree(root_pid: int, *, include_root_group: bool = True) -> None:
    descendants = _descendant_pids(root_pid)
    if include_root_group:
        try:
            os.killpg(os.getpgid(root_pid), signal.SIGKILL)
        except (ProcessLookupError, PermissionError, OSError):
            try:
                os.kill(root_pid, signal.SIGKILL)
            except OSError:
                pass
    for pid in descendants:
        try:
            os.kill(pid, signal.SIGKILL)
        except OSError:
            pass


def _scenario_timeouts(args, scenario_id: str) -> tuple[int, int]:
    override = getattr(args, "scenario_timeout_map", {}).get(scenario_id)
    if override is not None:
        return override
    return args.per_session_timeout, args.arm_timeout


def _cache_controls_match(cache: dict, scenario_id: str, controls: dict, base_commits: dict) -> bool:
    cache_controls = cache.get("controls") or {}
    cached_effective = (cache_controls.get("effective_timeouts") or {}).get(scenario_id)
    if cached_effective is None:
        cached_effective = {
            "per_session_timeout_seconds": cache_controls.get(
                "per_session_timeout_seconds"
            ),
            "arm_timeout_seconds": cache_controls.get("arm_timeout_seconds"),
        }
    checks = [
        cache_controls.get("per_session_timeout_seconds")
        == controls["per_session_timeout_seconds"],
        cache_controls.get("arm_timeout_seconds")
        == controls["arm_timeout_seconds"],
        cached_effective
        == (controls.get("effective_timeouts") or {}).get(scenario_id),
        cache_controls.get("claude_args") == controls["claude_args"],
        cache_controls.get("frozen_paths") == controls["frozen_paths"],
        cache_controls.get("acceptance_command") == controls["acceptance_command"],
        cache_controls.get("hidden_test_policy") == controls["hidden_test_policy"],
        cache_controls.get("token_formula") == controls["token_formula"],
        cache_controls.get("fixture_fingerprints", {}).get(scenario_id)
        == controls["fixture_fingerprints"].get(scenario_id),
        cache_controls.get("base_commits", {}).get(scenario_id) == base_commits,
    ]
    if not all(checks):
        return False
    scenario = (cache.get("scenarios") or {}).get(scenario_id) or {}
    baseline = (scenario.get("arms") or {}).get("baseline")
    if not isinstance(baseline, dict):
        return False
    required = ("sessions", "repos", "wall_clock_seconds", "pass")
    return all(key in baseline for key in required)


def run_scenario(
    scenario_id: str,
    work_root: Path,
    args,
    *,
    arms: str,
    baseline_cache: dict | None,
    controls: dict,
) -> dict:
    per_session_timeout, arm_timeout = _scenario_timeouts(args, scenario_id)
    scenario_root = work_root / scenario_id
    baseline_repos = medium_scenarios.seed_scenario(
        scenario_id, scenario_root / "baseline" / "repos"
    )
    board_repos = medium_scenarios.seed_scenario(
        scenario_id, scenario_root / "board" / "repos"
    )
    repo_names = list(baseline_repos["repos"].keys())
    base_commits_match = all(
        baseline_repos["repos"][name]["base_commit"]
        == board_repos["repos"][name]["base_commit"]
        for name in repo_names
    )
    if not base_commits_match:
        raise RuntimeError(f"{scenario_id}: seeded base commits differ between arms")
    base_commits = {
        name: baseline_repos["repos"][name]["base_commit"] for name in repo_names
    }

    controls["base_commits"][scenario_id] = base_commits

    baseline_sessions_dir = scenario_root / "sessions" / "baseline"
    board_sessions_dir = scenario_root / "sessions" / "board"
    baseline_sessions_dir.mkdir(parents=True, exist_ok=True)
    board_sessions_dir.mkdir(parents=True, exist_ok=True)

    result = {
        "id": scenario_id,
        "title": baseline_repos["title"],
        "base_commits": base_commits,
        "base_commits_match": base_commits_match,
        "arms": {},
    }

    # ------------------------------------------------------------ baseline arm
    if arms in ("both", "baseline"):
        cached = None
        if baseline_cache and _cache_controls_match(
            baseline_cache, scenario_id, controls, base_commits
        ):
            cached = baseline_cache["scenarios"][scenario_id]["arms"]["baseline"]
        if cached is not None:
            baseline_data = json.loads(json.dumps(cached))
            baseline_data["baseline_source"] = "calibration_cache"
            result["arms"]["baseline"] = baseline_data
        else:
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
            os.environ["BENCH_CLAUDE_BIN"] = args.claude_bin
            os.environ["BENCH_CLAUDE_TIMEOUT"] = str(per_session_timeout)
            baseline_error = None
            extra_args: list[str] = []
            for name in repo_names:
                extra_args.extend(
                    ["--add-dir", baseline_repos["repos"][name]["repo_root"]]
                )
            baseline_start = time.monotonic()
            try:
                claude_worker.run_claude(
                    "baseline",
                    scenario_id,
                    "baseline",
                    baseline_prompt(scenario_id),
                    scenario_root / "baseline" / "repos",
                    timeout=per_session_timeout,
                    extra_args=extra_args,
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
            evaluations, hidden = arm_eval_summary(baseline_repos, scenario_id)
            visible_pass = visible_all_pass(evaluations)
            baseline_pass = (
                baseline_error is None
                and len(baseline_records) == 1
                and visible_pass
            )
            result["arms"]["baseline"] = {
                "pass": baseline_pass,
                "blocked": False,
                "baseline_source": "calibration_run",
                "wall_clock_seconds": baseline_wall,
                "error": baseline_error,
                "sessions": baseline_summary,
                "repos": evaluations,
                "hidden_summary": hidden,
                "visible_acceptance_pass": visible_pass,
                "defect_escape": defect_escape(evaluations),
            }

    # ---------------------------------------------------------------- board arm
    if arms in ("both", "board"):
        manifest = {
            "id": scenario_id,
            "title": baseline_repos["title"],
            "repos": [
                {
                    "name": name,
                    "task_id": board_repos["repos"][name]["task_id"],
                    "title": board_repos["repos"][name]["title"],
                    "objective": board_repos["repos"][name]["objective"],
                    "repo_root": board_repos["repos"][name]["repo_root"],
                    "base_commit": board_repos["repos"][name]["base_commit"],
                    "package": board_repos["repos"][name]["package"],
                    "acceptance_command": medium_scenarios.ACCEPTANCE_COMMAND,
                }
                for name in repo_names
            ],
        }
        manifest_path = scenario_root / "board" / "manifest.json"
        manifest_path.write_text(
            json.dumps(manifest, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
        board_result_path = scenario_root / "board" / "arm-result.json"
        board_cmd = [
            sys.executable,
            str(ROOT / "benchmarks" / "medium_board_arm.py"),
            "--manifest",
            str(manifest_path),
            "--board-root",
            str(scenario_root / "board" / "board-data"),
            "--outbox-dir",
            str(scenario_root / "board" / "outbox"),
            "--sessions-dir",
            str(board_sessions_dir),
            "--result",
            str(board_result_path),
            "--claude-bin",
            args.claude_bin,
            "--per-session-timeout",
            str(per_session_timeout),
            "--join-timeout",
            str(max(1.0, arm_timeout - 30.0)),
        ]
        board_env = os.environ.copy()
        board_env["BENCH_CLAUDE_BIN"] = args.claude_bin
        board_env["BENCH_CLAUDE_TIMEOUT"] = str(per_session_timeout)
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
            board_stdout, board_stderr = board_proc.communicate(
                timeout=arm_timeout
            )
            board_returncode = board_proc.returncode
        except subprocess.TimeoutExpired:
            board_error = f"board arm timed out after {arm_timeout}s"
            _kill_process_tree(board_proc.pid)
            board_stdout, board_stderr = board_proc.communicate()
            board_returncode = board_proc.returncode
        board_wall = round(time.monotonic() - board_start, 3)
        _kill_process_tree(board_proc.pid)

        board_arm_data = None
        if board_result_path.is_file():
            try:
                board_arm_data = json.loads(
                    board_result_path.read_text(encoding="utf-8")
                )
            except Exception as exc:  # noqa: BLE001
                board_error = (
                    board_error or f"could not parse board arm result: {exc}"
                )
        elif board_error is None:
            board_error = (
                f"board arm produced no result file (returncode={board_returncode})"
            )

        board_records = load_sessions(board_sessions_dir)
        board_summary = summarize_sessions(board_records)
        evaluations, hidden = arm_eval_summary(board_repos, scenario_id)
        visible_pass = visible_all_pass(evaluations)
        bm = board_metrics(
            board_arm_data,
            (board_arm_data or {}).get("errors") or {},
            bool((board_arm_data or {}).get("blocked")),
        )
        board_pass = (
            board_error is None
            and board_returncode == 0
            and isinstance(board_arm_data, dict)
            and bm["all_done"]
            and not bm["blocked"]
            and visible_pass
        )
        board_first_pass = (
            board_error is None
            and board_returncode == 0
            and bm["all_done"]
            and not bm["blocked"]
            and bm["max_round"] == 1
            and bm["total_failed_rounds"] == 0
            and not bm["retry_events"]
            and not bm["intervention_events"]
        )
        result["arms"]["blackboard"] = {
            "pass": board_pass,
            "blocked": bm["blocked"],
            "terminal": bm["terminal"],
            "wall_clock_seconds": board_wall,
            "error": board_error,
            "returncode": board_returncode,
            "sessions": board_summary,
            "repos": evaluations,
            "hidden_summary": hidden,
            "visible_acceptance_pass": visible_pass,
            "defect_escape": defect_escape(evaluations),
            "board": {
                "pass": (board_arm_data or {}).get("pass"),
                "blocked": (board_arm_data or {}).get("blocked"),
                "errors": (board_arm_data or {}).get("errors") or {},
                "arm_wall_clock_seconds": (board_arm_data or {}).get(
                    "wall_clock_seconds"
                ),
                "task_count": bm["task_count"],
                "terminal_states": bm["terminal_states"],
                "all_done": bm["all_done"],
                "max_round": bm["max_round"],
                "rounds_by_task": bm["rounds_by_task"],
                "total_failed_rounds": bm["total_failed_rounds"],
                "event_count": bm["event_count"],
                "retry_events": bm["retry_events"],
                "intervention_events": bm["intervention_events"],
                "human_interventions": bm["human_interventions"],
                "tasks": bm["tasks"],
            },
            "stdout_tail": board_stdout[-2000:],
            "stderr_tail": board_stderr[-2000:],
        }

    # ---------------------------------------------------------------- comparison
    baseline_arm = result["arms"].get("baseline")
    board_arm = result["arms"].get("blackboard")
    if baseline_arm and board_arm:
        def ratio(numerator: float, denominator: float):
            if denominator <= 0:
                return None
            return round(numerator / denominator, 4)

        baseline_tokens = baseline_arm["sessions"]["tokens"]["total_tokens"]
        board_tokens = board_arm["sessions"]["tokens"]["total_tokens"]
        baseline_wall = baseline_arm["wall_clock_seconds"]
        board_wall = board_arm["wall_clock_seconds"]
        wall_ratio = ratio(board_wall, baseline_wall)
        token_ratio = ratio(board_tokens, baseline_tokens)
        baseline_first_pass = bool(
            baseline_arm["pass"] and baseline_arm.get("visible_acceptance_pass")
        )
        board_first_pass = bool(
            board_arm["pass"]
            and board_arm["board"]["all_done"]
            and board_arm["board"]["max_round"] == 1
            and board_arm["board"]["total_failed_rounds"] == 0
            and not board_arm["board"]["retry_events"]
            and not board_arm["board"]["intervention_events"]
        )
        result["comparison"] = {
            "baseline_wall_clock_seconds": baseline_wall,
            "blackboard_wall_clock_seconds": board_wall,
            "wall_clock_ratio_blackboard_over_baseline": wall_ratio,
            "baseline_total_tokens": baseline_tokens,
            "blackboard_total_tokens": board_tokens,
            "total_tokens_ratio_blackboard_over_baseline": token_ratio,
            "baseline_cost_usd": baseline_arm["sessions"]["tokens"]["cost_usd"],
            "blackboard_cost_usd": board_arm["sessions"]["tokens"]["cost_usd"],
            "defect_escape": {
                "baseline": baseline_arm["defect_escape"],
                "blackboard": board_arm["defect_escape"],
            },
            "first_pass_acceptance": {
                "baseline": baseline_first_pass,
                "blackboard": board_first_pass,
                "blackboard_max_round": board_arm["board"]["max_round"],
                "blackboard_failed_rounds": board_arm["board"][
                    "total_failed_rounds"
                ],
                "blackboard_retry_events": board_arm["board"]["retry_events"],
            },
            "human_interventions": {
                "baseline": 0,
                "blackboard": 0,
                "blackboard_intervention_events": board_arm["board"][
                    "intervention_events"
                ],
            },
            "blocked": {
                "baseline": False,
                "blackboard": board_arm["blocked"],
            },
            "targets": {
                "wall_ratio_target": 1.0,
                "wall_ratio_ok": wall_ratio is not None and wall_ratio <= 1.0,
                "token_ratio_target_max": 3.0,
                "token_ratio_target_preferred": 2.5,
                "token_ratio_ok": token_ratio is not None and token_ratio <= 3.0,
                "defect_escape_target": 0,
                "baseline_defect_escape_ok": baseline_arm["defect_escape"][
                    "count"
                ]
                == 0,
                "blackboard_defect_escape_ok": board_arm["defect_escape"][
                    "count"
                ]
                == 0,
            },
        }
    result["evaluated_repo_paths"] = {
        "baseline": str(scenario_root / "baseline" / "repos"),
        "board": str(scenario_root / "board" / "repos"),
    }
    return result


def main(argv=None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "--scenarios",
        default="all",
        help="Comma-separated scenario ids or 'all'",
    )
    parser.add_argument(
        "--arms", default="both", choices=("both", "baseline", "board")
    )
    parser.add_argument("--result", default=str(DEFAULT_RESULT))
    parser.add_argument("--work-root", default=None)
    parser.add_argument(
        "--baseline-cache",
        default=None,
        help="Calibration result JSON whose baseline arms may be reused if fixtures and controls match",
    )
    parser.add_argument(
        "--claude-bin", default=os.environ.get("BENCH_CLAUDE_BIN", "claude")
    )
    parser.add_argument("--per-session-timeout", type=int, default=300)
    parser.add_argument("--arm-timeout", type=int, default=900)
    parser.add_argument(
        "--scenario-timeouts",
        action="append",
        default=[],
        metavar="SCENARIO:PER_SESSION:ARM",
        help="Optional per-scenario timeout override applied consistently to both arms",
    )
    parser.add_argument("--timeout-justification", default="")
    parser.add_argument("--keep-work", action="store_true")
    args = parser.parse_args(argv)

    if args.scenarios.strip() == "all":
        scenario_ids = list(SCENARIO_IDS)
    else:
        scenario_ids = [item.strip() for item in args.scenarios.split(",") if item.strip()]
    for scenario_id in scenario_ids:
        if scenario_id not in SCENARIO_IDS:
            parser.error(f"unknown scenario id: {scenario_id}")
    scenario_timeout_map: dict[str, tuple[int, int]] = {}
    for raw in args.scenario_timeouts:
        parts = raw.split(":")
        if len(parts) != 3 or parts[0] not in SCENARIO_IDS:
            parser.error(
                f"invalid --scenario-timeouts value {raw!r}; expected SCENARIO:PER_SESSION:ARM"
            )
        try:
            ps_timeout, arm_timeout = int(parts[1]), int(parts[2])
        except ValueError:
            parser.error(f"invalid --scenario-timeouts value {raw!r}; timeouts must be ints")
        if ps_timeout <= 0 or arm_timeout <= 0:
            parser.error(f"invalid --scenario-timeouts value {raw!r}; timeouts must be positive")
        scenario_timeout_map[parts[0]] = (ps_timeout, arm_timeout)
    args.scenario_timeout_map = scenario_timeout_map

    claude_bin = args.claude_bin
    work_root = (
        Path(args.work_root)
        if args.work_root
        else Path(tempfile.mkdtemp(prefix="bb-medium-"))
    )
    if args.work_root and work_root.exists():
        shutil.rmtree(work_root)
    work_root.mkdir(parents=True, exist_ok=True)
    result_path = Path(args.result).resolve()
    result_path.parent.mkdir(parents=True, exist_ok=True)

    baseline_cache = None
    if args.baseline_cache:
        cache_path = Path(args.baseline_cache)
        if cache_path.is_file():
            try:
                baseline_cache = json.loads(cache_path.read_text(encoding="utf-8"))
            except Exception as exc:  # noqa: BLE001
                raise SystemExit(f"could not parse baseline cache {cache_path}: {exc}")
        else:
            raise SystemExit(f"baseline cache not found: {cache_path}")

    effective_timeouts = {}
    for scenario_id in scenario_ids:
        ps_timeout, arm_timeout = _scenario_timeouts(args, scenario_id)
        effective_timeouts[scenario_id] = {
            "per_session_timeout_seconds": ps_timeout,
            "arm_timeout_seconds": arm_timeout,
        }
    controls = {
        "per_session_timeout_seconds": args.per_session_timeout,
        "arm_timeout_seconds": args.arm_timeout,
        "scenario_timeout_overrides": {
            scenario_id: {
                "per_session_timeout_seconds": ps_timeout,
                "arm_timeout_seconds": arm_timeout,
            }
            for scenario_id, (ps_timeout, arm_timeout) in scenario_timeout_map.items()
        },
        "effective_timeouts": effective_timeouts,
        "arm_timeout_justification": args.timeout_justification,
        "claude_args": CLAUDE_ARGS,
        "claude_model_policy": "single model across all sessions; every session must report exactly one model in modelUsage",
        "baseline_extra_args": ["--add-dir", "<each scenario repo root>"],
        "frozen_paths": ["tests/**"],
        "acceptance_command": medium_scenarios.ACCEPTANCE_COMMAND,
        "token_formula": "input_tokens + cache_creation_input_tokens + cache_read_input_tokens + output_tokens",
        "hidden_test_policy": (
            "Hidden checks are stored only in benchmarks/scenarios data outside worker repositories, "
            "are never disclosed in baseline prompts or board task specs/gates, and are executed after "
            "each arm finishes on isolated temporary copies of each repository (ignoring .git, "
            "__pycache__, *.pyc, .pytest_cache) without modifying frozen tests or worker results."
        ),
        "board_verifier_policy": (
            "Blackboard gate and independent verifier see only the visible acceptance command "
            "python3 -m unittest discover -s tests; hidden checks are not part of the board gate."
        ),
        "human_intervention_policy": "No manual prompts or edits are applied during either arm; all interventions recorded as 0. Board BLOCKED_FOR_HUMAN/escalation events are recorded separately.",
        "single_run_caveat": (
            "One observation per arm per scenario (not repeated); stochastic model behavior means "
            "wall-clock and token values are raw measurements, not confidence intervals."
        ),
        "fixture_fingerprints": {
            scenario_id: fixture_fingerprint(scenario_id)
            for scenario_id in scenario_ids
        },
    }
    if args.arms != "baseline":
        controls["base_commits"] = {
            scenario_id: {
                name: "derived during seeding"
                for name in get_scenario(scenario_id)["repos"]
            }
            for scenario_id in scenario_ids
        }
    else:
        controls["base_commits"] = {
            scenario_id: {
                name: "derived during seeding"
                for name in get_scenario(scenario_id)["repos"]
            }
            for scenario_id in scenario_ids
        }

    scenario_results = {}
    for scenario_id in scenario_ids:
        scenario_results[scenario_id] = run_scenario(
            scenario_id,
            work_root,
            args,
            arms=args.arms,
            baseline_cache=baseline_cache,
            controls=controls,
        )
        # Replace placeholder base commits with the actual seeded commits.
        controls["base_commits"][scenario_id] = scenario_results[scenario_id][
            "base_commits"
        ]

    # ------------------------------------------------------------------ assertions
    gate_reasons: list[str] = []
    for scenario_id, scenario_result in scenario_results.items():
        arms = scenario_result["arms"]
        baseline_arm = arms.get("baseline")
        board_arm = arms.get("blackboard")
        if baseline_arm:
            records = [baseline_arm["sessions"]]
            if baseline_arm["sessions"]["session_count"] != 1:
                gate_reasons.append(
                    f"{scenario_id}: baseline must have exactly one parsed Claude session"
                )
            if baseline_arm["sessions"]["missing_model_sessions"] != 0:
                gate_reasons.append(
                    f"{scenario_id}: baseline session is missing single model metadata"
                )
            if not baseline_arm["pass"]:
                gate_reasons.append(f"{scenario_id}: baseline arm did not pass")
        if board_arm:
            if board_arm["sessions"]["session_count"] < 2 * len(
                scenario_result["base_commits"]
            ):
                gate_reasons.append(
                    f"{scenario_id}: blackboard arm has fewer sessions than 2 per repo"
                )
            if board_arm["sessions"]["role_counts"].get("developer", 0) < len(
                scenario_result["base_commits"]
            ):
                gate_reasons.append(
                    f"{scenario_id}: blackboard arm has too few developer sessions"
                )
            if board_arm["sessions"]["role_counts"].get("verifier", 0) < len(
                scenario_result["base_commits"]
            ):
                gate_reasons.append(
                    f"{scenario_id}: blackboard arm has too few verifier sessions"
                )
            if board_arm["sessions"]["missing_model_sessions"] != 0:
                gate_reasons.append(
                    f"{scenario_id}: blackboard has a session without single model metadata"
                )
            if board_arm["blocked"]:
                gate_reasons.append(
                    f"{scenario_id}: blackboard arm ended BLOCKED_FOR_HUMAN/timeout"
                )
            if not board_arm["pass"]:
                gate_reasons.append(f"{scenario_id}: blackboard arm did not pass")
        for arm_name, arm_data in arms.items():
            for record in arm_data["sessions"]["sessions"]:
                models = record.get("models") or []
                if len(models) != 1:
                    gate_reasons.append(
                        f"{scenario_id}/{arm_name}: session {record.get('role')}/{record.get('task_id')} does not report exactly one model"
                    )

    all_models: set[str] = set()
    for scenario_result in scenario_results.values():
        for arm_data in scenario_result["arms"].values():
            all_models.update(arm_data["sessions"]["models"])
    all_models_sorted = sorted(all_models)
    if len(all_models_sorted) != 1:
        gate_reasons.append(f"model assertion failed: models={all_models_sorted}")

    tasks = {}
    for scenario_id in scenario_ids:
        scenario = get_scenario(scenario_id)
        tasks[scenario_id] = {
            "title": scenario["title"],
            "description": scenario["description"],
            "repos": {
                name: {
                    "task_id": spec["task_id"],
                    "title": spec["title"],
                    "objective": spec["objective"],
                    "package": spec["package"],
                    "acceptance_command": medium_scenarios.ACCEPTANCE_COMMAND,
                    "frozen_paths": ["tests/**"],
                }
                for name, spec in scenario["repos"].items()
            },
        }

    result = {
        "schema_version": "1.0.0",
        "benchmark": "medium-multi-repo-claude-single-session-vs-agent-blackboard",
        "run_at": utc_now(),
        "environment": {
            "claude_version": claude_version(claude_bin),
            "claude_bin": claude_bin,
            "host": platform.platform(),
            "python": platform.python_version(),
        },
        "controls": controls,
        "tasks": tasks,
        "scenarios": {
            scenario_id: {
                "title": scenario_result["title"],
                "base_commits": scenario_result["base_commits"],
                "base_commits_match": scenario_result["base_commits_match"],
                "arms": scenario_result["arms"],
                "comparison": scenario_result.get("comparison"),
            }
            for scenario_id, scenario_result in scenario_results.items()
        },
        "release_gate": {
            "passed": not gate_reasons,
            "reasons": gate_reasons,
            "notes": [
                "Primary metrics: defect escape (hidden checks failed where visible acceptance passed) and first-pass acceptance.",
                "Secondary metrics: human interventions (0 automated; board BLOCKED_FOR_HUMAN/escalation events recorded separately), wall-clock ratio <= 1.0x target, token ratio <= 2.5x preferred / <= 3.0x max.",
                "One observation per arm per scenario; see controls.single_run_caveat.",
            ],
        },
    }
    tmp_result = result_path.with_name(result_path.name + ".tmp")
    tmp_result.write_text(
        json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    os.replace(tmp_result, result_path)

    if not args.keep_work:
        shutil.rmtree(work_root, ignore_errors=True)

    summary = {
        "release_gate": result["release_gate"],
        "scenarios": {
            scenario_id: {
                "baseline_pass": (scenario_result["arms"].get("baseline") or {}).get(
                    "pass"
                ),
                "blackboard_pass": (
                    scenario_result["arms"].get("blackboard") or {}
                ).get("pass"),
                "comparison": scenario_result.get("comparison"),
            }
            for scenario_id, scenario_result in scenario_results.items()
        },
        "result": str(result_path),
    }
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    return 0 if result["release_gate"]["passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
