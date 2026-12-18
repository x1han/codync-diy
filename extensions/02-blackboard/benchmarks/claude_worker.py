#!/usr/bin/env python3
"""CLIAdapter worker that backs developer/verifier roles with the Claude CLI.

The worker receives the agent-blackboard JSON payload on stdin, invokes
``claude -p --output-format json --permission-mode bypassPermissions``, records
the Claude session metadata for benchmark aggregation, and prints the required
Artifact or Verifier Verdict JSON on stdout.
"""

from __future__ import annotations

import datetime as _dt
import json
import os
import subprocess
import sys
import time
import uuid
from pathlib import Path

def env_timeout() -> int:
    return int(os.environ.get("BENCH_CLAUDE_TIMEOUT", "300"))


def utc_now() -> str:
    return _dt.datetime.now(_dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def git_env() -> dict[str, str]:
    env = os.environ.copy()
    env.update(
        {
            "GIT_AUTHOR_NAME": "agent-blackboard benchmark",
            "GIT_AUTHOR_EMAIL": "agent-blackboard@example.invalid",
            "GIT_COMMITTER_NAME": "agent-blackboard benchmark",
            "GIT_COMMITTER_EMAIL": "agent-blackboard@example.invalid",
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_CONFIG_GLOBAL": os.devnull,
            "GIT_TERMINAL_PROMPT": "0",
        }
    )
    return env


def run_git(cwd: Path, args: list[str], *, check: bool = True) -> subprocess.CompletedProcess:
    proc = subprocess.run(
        ["git", "-C", str(cwd), *args],
        capture_output=True,
        env=git_env(),
    )
    if check and proc.returncode != 0:
        raise RuntimeError(
            f"git {' '.join(args)} failed ({proc.returncode}): "
            + proc.stderr.decode("utf-8", errors="replace").strip()
        )
    return proc


def record_session(record: dict) -> None:
    sessions_dir = os.environ.get("BENCH_SESSIONS_DIR")
    if not sessions_dir:
        return
    out_dir = Path(sessions_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    name = (
        f"{record.get('arm', 'board')}-{record.get('role', 'unknown')}-"
        f"{record.get('task_id', 'task')}-{int(time.time() * 1000)}-"
        f"{os.getpid()}-{uuid.uuid4().hex[:8]}.json"
    )
    tmp = out_dir / (name + ".tmp")
    final = out_dir / name
    tmp.write_text(json.dumps(record, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, final)


def run_claude(
    role: str,
    task_id: str,
    attempt_id: str,
    prompt: str,
    cwd: Path,
    *,
    timeout: int | None = None,
    extra_args: list[str] | None = None,
) -> dict:
    claude_bin = os.environ.get("BENCH_CLAUDE_BIN", "claude")
    timeout_seconds = env_timeout() if timeout is None else int(timeout)
    argv = [
        claude_bin,
        "-p",
        prompt,
        "--output-format",
        "json",
        "--permission-mode",
        "bypassPermissions",
        *(extra_args or []),
    ]
    started_at = utc_now()
    started = time.monotonic()
    timed_out = False
    proc = None
    error = None
    try:
        proc = subprocess.Popen(
            argv,
            cwd=str(cwd),
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            start_new_session=True,
        )
        try:
            stdout, stderr = proc.communicate(timeout=timeout_seconds)
            returncode = proc.returncode
        except subprocess.TimeoutExpired:
            timed_out = True
            try:
                os.killpg(os.getpgid(proc.pid), 9)
            except (ProcessLookupError, PermissionError, OSError):
                try:
                    proc.kill()
                except OSError:
                    pass
            try:
                stdout, stderr = proc.communicate(timeout=10)
            except subprocess.TimeoutExpired:
                proc.kill()
                stdout, stderr = proc.communicate()
            returncode = None
            error = f"claude timed out after {timeout_seconds}s"
    except OSError as exc:
        stdout = ""
        stderr = ""
        returncode = None
        error = f"failed to launch claude: {exc}"
    if proc is not None:
        try:
            os.killpg(proc.pid, 9)
        except (ProcessLookupError, PermissionError, OSError):
            pass
    elapsed = round(time.monotonic() - started, 3)

    parsed = None
    parse_error = None
    if not timed_out and returncode == 0:
        try:
            parsed = json.loads(stdout)
            if not isinstance(parsed, dict):
                raise ValueError("claude stdout must be a JSON object")
        except Exception as exc:  # noqa: BLE001
            parse_error = str(exc)
            error = error or f"invalid claude JSON output: {exc}"
    elif error is None:
        error = f"claude exited with code {returncode}"

    record = {
        "arm": os.environ.get("BENCH_ARM", "board"),
        "role": role,
        "task_id": task_id,
        "attempt_id": attempt_id,
        "cwd": str(cwd),
        "started_at": started_at,
        "ended_at": utc_now(),
        "wall_seconds": elapsed,
        "returncode": returncode,
        "timed_out": timed_out,
        "argv": argv[:1] + ["-p", "<prompt>"] + argv[3:],
        "stdout_tail": stdout[-4000:] if stdout else "",
        "stderr_tail": stderr[-2000:] if stderr else "",
        "parse_error": parse_error,
        "error": error,
        "claude": parsed,
    }
    record_session(record)

    if timed_out:
        raise RuntimeError(f"claude timed out after {timeout_seconds}s")
    if returncode != 0:
        raise RuntimeError(
            f"claude exited with code {returncode}: {stderr.strip()[-2000:]}"
        )
    if error is not None or parsed is None:
        raise RuntimeError(error or "claude produced no parsed output")
    return parsed


def extract_json_object(text: str) -> dict:
    stripped = (text or "").strip()
    if not stripped:
        raise ValueError("empty verifier result")
    try:
        value = json.loads(stripped)
        if isinstance(value, dict):
            return value
    except json.JSONDecodeError:
        pass
    # Check fenced code blocks first.
    marker = "```"
    search_from = 0
    while True:
        start = stripped.find(marker, search_from)
        if start < 0:
            break
        end = stripped.find(marker, start + len(marker))
        if end < 0:
            break
        block = stripped[start + len(marker) : end].strip()
        if block.startswith("json"):
            block = block[4:].strip()
        try:
            value = json.loads(block)
            if isinstance(value, dict):
                return value
        except json.JSONDecodeError:
            pass
        search_from = end + len(marker)
    # Fallback: decode the first JSON object found in the text.
    decoder = json.JSONDecoder()
    for index, char in enumerate(stripped):
        if char != "{":
            continue
        try:
            value, _ = decoder.raw_decode(stripped[index:])
        except json.JSONDecodeError:
            continue
        if isinstance(value, dict):
            return value
    raise ValueError("no JSON object found in verifier result")


def parse_changed_files(cwd: Path, base_commit: str, head_commit: str) -> list[dict]:
    proc = run_git(
        cwd,
        [
            "-c",
            "core.quotepath=false",
            "diff",
            "--name-status",
            "-z",
            "--find-renames",
            base_commit,
            head_commit,
        ],
    )
    tokens = proc.stdout.decode("utf-8", errors="surrogateescape").split("\0")
    changed: list[dict] = []
    idx = 0
    while idx < len(tokens) and tokens[idx] != "":
        status = tokens[idx]
        idx += 1
        if not status:
            break
        code = status[0]
        if code in ("R", "C"):
            if idx + 1 >= len(tokens):
                raise RuntimeError("truncated git name-status output")
            old_path = tokens[idx]
            new_path = tokens[idx + 1]
            idx += 2
            if code == "R":
                changed.append(
                    {"path": new_path, "change_type": "renamed", "old_path": old_path}
                )
            else:
                changed.append({"path": new_path, "change_type": "added"})
        else:
            if idx >= len(tokens):
                raise RuntimeError("truncated git name-status output")
            path = tokens[idx]
            idx += 1
            if code == "A":
                change_type = "added"
            elif code == "D":
                change_type = "deleted"
            else:
                change_type = "modified"
            changed.append({"path": path, "change_type": change_type})
    return changed


def developer_prompt(payload: dict) -> str:
    task_id = payload["task_id"]
    spec = payload["spec"]
    objective = spec["objective"]
    frozen = spec.get("frozen_boundaries", {}).get("paths", [])
    commands = spec.get("acceptance_commands", [])
    command_lines = "\n".join(
        f"- {item['id']}: `{item['command']}`" for item in commands
    )
    frozen_text = ", ".join(frozen) if frozen else "(none)"
    return (
        f"You are the developer subagent for task `{task_id}`.\n"
        f"Objective: {objective}\n"
        f"The current directory is the repository root. Frozen paths you MUST NOT modify: {frozen_text}.\n"
        f"Acceptance commands (run from the repository root):\n{command_lines}\n"
        "Read the source and the tests, implement the fix, and run the acceptance commands until they pass. "
        "Do not create or switch git branches and do not run git commit; the coordinator records your working-tree changes. "
        "When done, reply with a short summary of the files you changed."
    )


def verifier_prompt(payload: dict) -> str:
    spec = payload["spec"]
    artifact = payload.get("artifact") or {}
    commands = spec.get("acceptance_commands", [])
    command_lines = "\n".join(
        f"- {item['id']}: `{item['command']}`" for item in commands
    )
    return (
        "You are an independent verifier for a coding task.\n"
        "The current directory is a clean snapshot of the submitted commit (it has no .git metadata).\n"
        "Read `spec.json` and `diff.patch` in the current directory, inspect the snapshot files, and run the acceptance commands listed in spec.json.\n"
        f"Objective: {spec['objective']}\n"
        f"Acceptance commands:\n{command_lines}\n"
        f"Submitted commit: {artifact.get('workspace', {}).get('commit_sha', 'unknown')}\n"
        "Do not modify repository files. Decide the verdict: exit_code 0 = PASS (objective satisfied and acceptance commands exit 0), "
        "1 = BLOCK (retryable failure or incomplete change), 2 = UNDECIDABLE (cannot determine).\n"
        "Return ONLY a JSON object with no markdown fences and no surrounding prose, shaped exactly like:\n"
        '{"exit_code": 0, "reason": "one sentence", "checks": [{"id": "independent-verify", "exit_code": 0, "reason": "one sentence"}]}\n'
        "The top-level exit_code and the check exit_code must match."
    )


def handle_developer(payload: dict) -> dict:
    task_id = payload["task_id"]
    state = payload["state"]
    spec = payload["spec"]
    round_num = state["round"]
    base_commit = spec["workspace"]["base_commit"]
    repo_root = Path(spec["workspace"]["repo_root"]).resolve()
    cwd = Path.cwd().resolve()
    if cwd != repo_root:
        raise RuntimeError(f"developer cwd {cwd} does not match repo_root {repo_root}")

    branch = f"dev-{task_id}-r{round_num:03d}"
    run_git(cwd, ["checkout", "-B", branch, base_commit])

    parsed = run_claude(
        "developer",
        task_id,
        payload["attempt_id"],
        developer_prompt(payload),
        cwd,
    )
    session_id = str(parsed.get("session_id") or "")
    if parsed.get("is_error"):
        raise RuntimeError(f"claude developer reported an error: {parsed.get('error') or parsed.get('result')}")

    run_git(cwd, ["add", "-A"])
    staged = run_git(cwd, ["diff", "--cached", "--quiet"], check=False)
    head = run_git(cwd, ["rev-parse", "HEAD"]).stdout.decode().strip()
    if staged.returncode != 0:
        run_git(
            cwd,
            [
                "commit",
                "-q",
                "-m",
                f"blackboard developer round {round_num} for {task_id}",
            ],
        )
    elif head == base_commit:
        run_git(
            cwd,
            [
                "commit",
                "-q",
                "--allow-empty",
                "-m",
                f"blackboard developer round {round_num} for {task_id} (empty)",
            ],
        )
    head = run_git(cwd, ["rev-parse", "HEAD"]).stdout.decode().strip()
    if head == base_commit:
        raise RuntimeError("developer produced no new commit")

    changed_files = parse_changed_files(cwd, base_commit, head)
    return {
        "schema_version": "1.0.0",
        "artifact_id": f"art-{task_id}-r{round_num:03d}",
        "task_id": task_id,
        "round": round_num,
        "producer": "claude-cli-developer",
        "workspace": {
            "repo_root": str(repo_root),
            "base_commit": base_commit,
            "branch": branch,
            "commit_sha": head,
        },
        "changed_files": changed_files,
        "summary": f"Claude developer round {round_num} (session {session_id}); see session log for transcript metrics.",
        "artifacts": [],
        "created_at": utc_now(),
    }


def handle_verifier(payload: dict) -> dict:
    task_id = payload["task_id"]
    state = payload["state"]
    artifact = payload["artifact"]
    attempt_id = payload["attempt_id"]
    round_num = state["round"]
    cwd = Path.cwd().resolve()

    parsed = run_claude(
        "verifier",
        task_id,
        attempt_id,
        verifier_prompt(payload),
        cwd,
    )
    if parsed.get("is_error"):
        raise RuntimeError(f"claude verifier reported an error: {parsed.get('error') or parsed.get('result')}")
    session_id = str(parsed.get("session_id") or "")
    if not session_id:
        raise RuntimeError("claude verifier returned no session_id")
    try:
        decision = extract_json_object(str(parsed.get("result") or ""))
    except Exception as exc:
        raise RuntimeError(
            f"could not parse verifier JSON from claude result: {exc}; result={str(parsed.get('result'))[:500]!r}"
        ) from exc
    exit_code = decision.get("exit_code")
    if isinstance(exit_code, bool) or not isinstance(exit_code, int) or exit_code not in (0, 1, 2):
        raise RuntimeError(f"verifier returned invalid exit_code: {exit_code!r}")
    reason = decision.get("reason")
    if not isinstance(reason, str) or not reason.strip():
        reason = "verified" if exit_code == 0 else (
            "verification blocked the artifact" if exit_code == 1 else "verification undecidable"
        )
    reason = reason.strip()[:4000]
    result_map = {0: "PASS", 1: "BLOCK", 2: "UNDECIDABLE"}
    return {
        "schema_version": "1.0.0",
        "verdict_id": f"v-verify-{task_id}-r{round_num:03d}",
        "task_id": task_id,
        "artifact_id": artifact["artifact_id"],
        "attempt_id": attempt_id,
        "round": round_num,
        "stage": "verify",
        "exit_code": exit_code,
        "result": result_map[exit_code],
        "reason": reason,
        "produced_by": "independent_subagent",
        "producer_session_id": session_id,
        "created_at": utc_now(),
        "checks": [
            {
                "id": "independent-verify",
                "exit_code": exit_code,
                "reason": reason[:1000],
            }
        ],
    }


def main() -> int:
    try:
        payload = json.load(sys.stdin)
        role = payload.get("role")
        if role == "developer":
            output = handle_developer(payload)
        elif role == "verifier":
            output = handle_verifier(payload)
        else:
            raise RuntimeError(f"unsupported role: {role!r}")
        sys.stdout.write(json.dumps(output, ensure_ascii=False) + "\n")
        return 0
    except Exception as exc:  # noqa: BLE001
        sys.stderr.write(f"claude_worker error: {exc}\n")
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
