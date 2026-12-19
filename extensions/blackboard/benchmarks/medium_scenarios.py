"""Scenario helpers for the medium benchmark suite.

Scenario data lives in ``benchmarks.scenarios``.  Each scenario contains two or
three independent Python repositories.  Every repository has:

* ``files``: buggy seed sources and frozen visible tests (``tests/**``).
* ``reference_files``: overlay applied on top of the seed to produce the
  deterministic reference-fixed variant used only for offline validation.
* ``hidden_checks``: external evaluator check modules (never written into the
  worker scratch repositories).

This module can be executed directly to validate all fixtures offline:

    python3 -m benchmarks.medium_scenarios --validate
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
import tempfile
import textwrap
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from benchmarks.scenarios import SCENARIO_IDS, all_scenarios, get_scenario  # noqa: E402

FIXED_DATE = "2026-01-01T00:00:00Z"
ACCEPTANCE_COMMAND = "python3 -m unittest discover -s tests"

HIDDEN_HARNESS = r'''
import importlib.util
import json
import os
import sys
import traceback

module_path = sys.argv[1]
repo_root = sys.argv[2]
sys.path.insert(0, repo_root)
spec = importlib.util.spec_from_file_location("hidden_checks_module", module_path)
module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(module)

results = []
for name, func in list(module.__dict__.items()):
    if not name.startswith("check_") or not callable(func):
        continue
    try:
        detail = func()
        results.append({"id": name, "passed": True, "detail": str(detail or "ok")[:500]})
    except Exception as exc:  # noqa: BLE001
        results.append(
            {
                "id": name,
                "passed": False,
                "detail": f"{type(exc).__name__}: {exc}"[:500],
                "traceback_tail": traceback.format_exc()[-500:],
            }
        )

print(json.dumps({"checks": results}, ensure_ascii=False))
'''


def _git_env() -> dict[str, str]:
    env = os.environ.copy()
    env.update(
        {
            "GIT_AUTHOR_NAME": "Benchmark Seed",
            "GIT_AUTHOR_EMAIL": "benchmark@example.invalid",
            "GIT_COMMITTER_NAME": "Benchmark Seed",
            "GIT_COMMITTER_EMAIL": "benchmark@example.invalid",
            "GIT_AUTHOR_DATE": FIXED_DATE,
            "GIT_COMMITTER_DATE": FIXED_DATE,
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_CONFIG_GLOBAL": os.devnull,
            "GIT_TERMINAL_PROMPT": "0",
        }
    )
    return env


def repo_files(spec: dict, *, reference: bool = False) -> dict[str, str]:
    files = {path: textwrap.dedent(content).lstrip("\n") for path, content in spec["files"].items()}
    if reference:
        for path, content in spec.get("reference_files", {}).items():
            files[path] = textwrap.dedent(content).lstrip("\n")
    return files


def _write_files(repo: Path, files: dict[str, str]) -> None:
    for rel_path, content in sorted(files.items()):
        target = repo / rel_path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(content.encode("utf-8"))


def _seed_one_repo(repo_spec: dict, dest: Path, *, reference: bool = False) -> dict:
    if dest.exists():
        shutil.rmtree(dest)
    dest.mkdir(parents=True)
    _write_files(dest, repo_files(repo_spec, reference=reference))
    env = _git_env()
    subprocess.run(["git", "init", "-q", "-b", "main"], cwd=str(dest), env=env, check=True)
    subprocess.run(["git", "add", "."], cwd=str(dest), env=env, check=True)
    subprocess.run(
        ["git", "commit", "-q", "-m", f"seed: {repo_spec['name']} benchmark baseline"],
        cwd=str(dest),
        env=env,
        check=True,
    )
    commit = subprocess.run(
        ["git", "rev-parse", "HEAD"],
        cwd=str(dest),
        env=env,
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()
    return {
        "name": repo_spec["name"],
        "repo_root": str(dest.resolve()),
        "base_commit": commit,
        "task_id": repo_spec["task_id"],
        "title": repo_spec["title"],
        "objective": repo_spec["objective"],
        "package": repo_spec["package"],
        "acceptance_command": ACCEPTANCE_COMMAND,
    }


def seed_scenario(scenario_name: str, dest: Path, *, reference: bool = False) -> dict:
    scenario = get_scenario(scenario_name)
    dest = Path(dest)
    if dest.exists():
        shutil.rmtree(dest)
    dest.mkdir(parents=True)
    repos = {}
    for name, repo_spec in scenario["repos"].items():
        repos[name] = _seed_one_repo(repo_spec, dest / name, reference=reference)
    return {"id": scenario_name, "title": scenario["title"], "repos": repos}


def _git(repo: Path, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["git", "-C", str(repo), *args],
        capture_output=True,
    )


def _decode_z_list(payload: bytes) -> list[str]:
    return [part for part in payload.decode("utf-8", errors="surrogateescape").split("\0") if part]


def run_acceptance(repo_root: str | Path, command: str = ACCEPTANCE_COMMAND, timeout: int = 120) -> dict:
    repo = Path(repo_root)
    base_proc = _git(repo, "rev-list", "--max-parents=0", "HEAD")
    base_commit = None
    if base_proc.returncode == 0:
        roots = base_proc.stdout.decode("utf-8", errors="replace").split()
        if len(roots) == 1:
            base_commit = roots[0]
    status = _git(repo, "status", "--porcelain", "--", "tests")
    tests_status = status.stdout.decode("utf-8", errors="replace").strip()
    tests_clean = status.returncode == 0 and tests_status == ""
    if base_commit is not None:
        tests_diff = _git(repo, "diff", "--name-only", "-z", base_commit, "--", "tests")
        if tests_diff.returncode != 0 or tests_diff.stdout.strip(b"\0"):
            tests_clean = False
    env = os.environ.copy()
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    try:
        proc = subprocess.run(
            ["/bin/sh", "-c", command],
            cwd=str(repo),
            capture_output=True,
            text=True,
            timeout=timeout,
            env=env,
        )
        exit_code = proc.returncode
        stdout_tail = proc.stdout[-2000:]
        stderr_tail = proc.stderr[-2000:]
    except subprocess.TimeoutExpired as exc:
        exit_code = None
        stdout_tail = ""
        stderr_tail = f"acceptance command timed out after {timeout}s: {exc}"
    changed_paths: set[str] = set()
    if base_commit is not None:
        tracked = _git(repo, "diff", "--name-only", "-z", base_commit)
        if tracked.returncode == 0:
            changed_paths.update(_decode_z_list(tracked.stdout))
    else:
        fallback = _git(repo, "status", "--porcelain")
        changed_paths.update(
            line.strip() for line in fallback.stdout.decode("utf-8", errors="replace").splitlines() if line.strip()
        )
    untracked = _git(repo, "ls-files", "--others", "--exclude-standard", "-z")
    if untracked.returncode == 0:
        changed_paths.update(_decode_z_list(untracked.stdout))
    changed = sorted(changed_paths)
    ran_match = None
    for line in (stderr_tail or "").splitlines():
        if line.startswith("Ran ") and " test" in line:
            try:
                ran_match = int(line.split()[1])
            except (IndexError, ValueError):
                pass
    return {
        "acceptance_command": command,
        "acceptance_exit_code": exit_code,
        "tests_clean": tests_clean,
        "tests_status": tests_status,
        "tests_ran": ran_match,
        "changed_paths": changed,
        "stdout_tail": stdout_tail,
        "stderr_tail": stderr_tail,
    }


def run_hidden_checks(repo_spec: dict, repo_root: str | Path, timeout: int = 120) -> dict:
    """Run hidden checks against an isolated copy of the worker repository."""
    repo = Path(repo_root)
    temp_root = Path(tempfile.mkdtemp(prefix="bb-hidden-"))
    try:
        sandbox_repo = temp_root / "repo"
        shutil.copytree(
            repo,
            sandbox_repo,
            ignore=shutil.ignore_patterns(".git", "__pycache__", "*.pyc", ".pytest_cache"),
        )
        hidden_dir = temp_root / "hidden"
        hidden_dir.mkdir()
        module_paths = []
        for name, source in sorted(repo_spec.get("hidden_checks", {}).items()):
            path = hidden_dir / name
            path.write_text(textwrap.dedent(source).lstrip("\n"), encoding="utf-8")
            module_paths.append(path)

        aggregate = {"total": 0, "passed": 0, "failed": 0, "checks": [], "errors": []}
        for module_path in module_paths:
            proc = subprocess.run(
                [sys.executable, "-c", HIDDEN_HARNESS, str(module_path), str(sandbox_repo)],
                cwd=str(temp_root),
                capture_output=True,
                text=True,
                timeout=timeout,
                env={**os.environ, "PYTHONDONTWRITEBYTECODE": "1"},
            )
            if proc.returncode != 0:
                aggregate["errors"].append(
                    {
                        "module": module_path.name,
                        "returncode": proc.returncode,
                        "stderr_tail": proc.stderr[-1000:],
                    }
                )
                continue
            try:
                data = json.loads(proc.stdout.strip().splitlines()[-1])
            except Exception as exc:  # noqa: BLE001
                aggregate["errors"].append(
                    {
                        "module": module_path.name,
                        "returncode": proc.returncode,
                        "stderr_tail": f"could not parse hidden output: {exc}; {proc.stdout[-500:]}",
                    }
                )
                continue
            for check in data.get("checks", []):
                item = {"module": module_path.name, **check}
                aggregate["checks"].append(item)
                aggregate["total"] += 1
                if item.get("passed"):
                    aggregate["passed"] += 1
                else:
                    aggregate["failed"] += 1
        return aggregate
    finally:
        shutil.rmtree(temp_root, ignore_errors=True)


def evaluate_scenario_repos(scenario_data: dict, scenario_name: str) -> dict:
    scenario = get_scenario(scenario_name)
    evaluations = {}
    for name, info in scenario_data["repos"].items():
        repo_spec = scenario["repos"][name]
        visible = run_acceptance(info["repo_root"], info["acceptance_command"])
        hidden = run_hidden_checks(repo_spec, info["repo_root"])
        evaluations[name] = {
            **visible,
            "hidden": hidden,
        }
    return evaluations


def validate_scenarios(scenario_ids: list[str] | None = None) -> dict:
    scenario_ids = scenario_ids or list(SCENARIO_IDS)
    report = {}
    ok = True
    for scenario_id in scenario_ids:
        with tempfile.TemporaryDirectory(prefix=f"bb-validate-{scenario_id}-") as tmp:
            tmp_path = Path(tmp)
            buggy = seed_scenario(scenario_id, tmp_path / "buggy")
            reference = seed_scenario(scenario_id, tmp_path / "reference", reference=True)
            scenario_report = {"repos": {}, "ok": True}
            for repo_name in buggy["repos"]:
                buggy_eval = evaluate_scenario_repos(buggy, scenario_id)[repo_name]
                ref_eval = evaluate_scenario_repos(reference, scenario_id)[repo_name]
                repo_ok = (
                    buggy_eval["acceptance_exit_code"] != 0
                    and buggy_eval["hidden"]["failed"] > 0
                    and buggy_eval["hidden"]["total"] > 0
                    and ref_eval["acceptance_exit_code"] == 0
                    and ref_eval["tests_clean"]
                    and ref_eval["hidden"]["failed"] == 0
                    and ref_eval["hidden"]["total"] > 0
                )
                if not repo_ok:
                    scenario_report["ok"] = False
                    ok = False
                scenario_report["repos"][repo_name] = {
                    "ok": repo_ok,
                    "buggy": {
                        "visible_exit": buggy_eval["acceptance_exit_code"],
                        "visible_ran": buggy_eval["tests_ran"],
                        "hidden_passed": buggy_eval["hidden"]["passed"],
                        "hidden_failed": buggy_eval["hidden"]["failed"],
                        "hidden_total": buggy_eval["hidden"]["total"],
                        "stderr_tail": buggy_eval["stderr_tail"][-400:],
                        "hidden_failed_ids": [
                            c["id"] for c in buggy_eval["hidden"]["checks"] if not c["passed"]
                        ],
                    },
                    "reference": {
                        "visible_exit": ref_eval["acceptance_exit_code"],
                        "visible_ran": ref_eval["tests_ran"],
                        "hidden_passed": ref_eval["hidden"]["passed"],
                        "hidden_failed": ref_eval["hidden"]["failed"],
                        "hidden_total": ref_eval["hidden"]["total"],
                        "stderr_tail": ref_eval["stderr_tail"][-400:],
                    },
                }
            report[scenario_id] = scenario_report
    return {"ok": ok, "scenarios": report}


def main(argv=None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--validate", action="store_true")
    parser.add_argument("--scenarios", default=None, help="Comma-separated scenario ids")
    args = parser.parse_args(argv)
    if not args.validate:
        parser.error("nothing to do; pass --validate")
    scenario_ids = args.scenarios.split(",") if args.scenarios else None
    report = validate_scenarios(scenario_ids)
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
