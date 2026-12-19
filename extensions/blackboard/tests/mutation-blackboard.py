"""Mutation check: every seeded source fault must make the test suite fail."""

from __future__ import annotations

import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

MUTANTS = [
    (
        "circuit breaker threshold off by one",
        "core/circuit_breaker.py",
        "if failed_rounds < max_failed_rounds:",
        "if failed_rounds <= max_failed_rounds:",
    ),
    (
        "gate failure does not increment failed_rounds",
        "core/board.py",
        '                    event = "GATE_FAIL"\n'
        '                    new_state["failed_rounds"] = old_state["failed_rounds"] + 1',
        '                    event = "GATE_FAIL"\n'
        '                    new_state["failed_rounds"] = old_state["failed_rounds"] + 0',
    ),
    (
        "update_spec guard disabled",
        "core/board.py",
        '            if old_state["state"] != "SPEC_READY":',
        "            if False:",
    ),
    (
        "history prev_hash always zeros",
        "core/board.py",
        '            "prev_hash": loaded["head"],',
        '            "prev_hash": ZERO_HASH,',
    ),
    (
        "frozen boundary check skipped",
        "core/gate_runner.py",
        "            if hits:",
        "            if False:",
    ),
    (
        "non-standard gate exit normalized to PASS",
        "core/gate_runner.py",
        "            else:\n"
        '                check["exit_code"] = 1\n'
        "                if return_code is None:",
        "            else:\n"
        '                check["exit_code"] = 0\n'
        "                if return_code is None:",
    ),
    (
        "repository path validation skipped",
        "core/validation.py",
        "def validate_repo_path(path: Any, field: str = \"path\", *, allow_dot: bool = False) -> str:\n"
        "    return _validate_relative_path(path, field, allow_dot=allow_dot)",
        "def validate_repo_path(path: Any, field: str = \"path\", *, allow_dot: bool = False) -> str:\n"
        "    return path",
    ),
    (
        "brief truncation disabled",
        "core/brief.py",
        "if len(text) > MAX_BRIEF_LENGTH:",
        "if False:",
    ),
    (
        "child blocked propagation disabled",
        "core/board.py",
        '            if child_state["state"] == "BLOCKED_FOR_HUMAN":',
        "            if False:",
    ),
    (
        "notification pending not cleared",
        "core/board.py",
        '            new_state["notification"] = {**notification, "pending": False}',
        '            new_state["notification"] = {**notification, "pending": True}',
    ),
    (
        "outreach ledger duplicate check skipped",
        "adapters/codync_outreach_adapter.py",
        "                if event_id in seen:",
        "                if False:",
    ),
    (
        "fan-in merge conflict ignored",
        "core/dispatcher.py",
        "                if merge.returncode != 0:",
        "                if False:",
    ),
    (
        "parent task locks skip existing child locks",
        "core/board.py",
        "                child_ids = self._existing_child_lock_targets_locked(task_id)\n"
        "                with self._acquire_locks(child_ids):",
        "                child_ids = self._existing_child_lock_targets_locked(task_id)\n"
        "                with self._acquire_locks([]):",
    ),
    (
        "forged synthetic gate pass accepted",
        "core/validation.py",
        '            if checks[0]["exit_code"] not in (1, 2):',
        "            if False:",
    ),
]


def _run_suite(repo_root: Path) -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, "-m", "unittest", "discover", "-s", "tests"],
        cwd=str(repo_root),
        capture_output=True,
        text=True,
        timeout=240,
    )


def main() -> int:
    caught = 0
    total = len(MUTANTS)
    for name, rel_path, old, new in MUTANTS:
        with tempfile.TemporaryDirectory(prefix="agent-blackboard-mutant-") as td:
            dest = Path(td) / "repo"
            shutil.copytree(
                ROOT,
                dest,
                ignore=shutil.ignore_patterns(
                    ".git",
                    "__pycache__",
                    "*.pyc",
                    ".pytest_cache",
                    ".mypy_cache",
                    ".venv",
                ),
            )
            target = dest / rel_path
            text = target.read_text(encoding="utf-8")
            occurrences = text.count(old)
            if occurrences != 1:
                print(
                    f"[SETUP-ERROR] {name}: expected 1 occurrence in {rel_path}, "
                    f"found {occurrences}"
                )
                target.write_bytes(text.encode("utf-8"))
                continue
            mutated = text.replace(old, new, 1)
            target.write_bytes(mutated.encode("utf-8"))
            try:
                proc = _run_suite(dest)
            except subprocess.TimeoutExpired:
                print(f"[CAUGHT] {name} (timeout)")
                caught += 1
                continue
            if proc.returncode != 0:
                print(f"[CAUGHT] {name} (rc={proc.returncode})")
                caught += 1
            else:
                print(f"[SURVIVED] {name}")
                tail = (proc.stdout + proc.stderr)[-2000:]
                print(tail)
    print(f"mutants caught: {caught}/{total}")
    return 0 if caught == total else 1


if __name__ == "__main__":
    raise SystemExit(main())
