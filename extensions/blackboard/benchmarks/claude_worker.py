#!/usr/bin/env python3
"""CLIAdapter worker that backs developer/verifier/lens roles with the Claude CLI.

The worker receives the agent-blackboard JSON payload on stdin, invokes
``claude -p --output-format json --permission-mode bypassPermissions``, records
the Claude session metadata for benchmark aggregation, and prints the required
Artifact, Verifier Verdict, or LensOutput JSON on stdout.
"""

from __future__ import annotations

import datetime as _dt
import hashlib
import json
import os
import posixpath
import re
import shutil
import subprocess
import sys
import tempfile
import time
import uuid
from pathlib import Path

_DRIVE_RE = re.compile(r"^[A-Za-z]:")
_DEFAULT_DEFECT_RULE_ID = "lens-finding"
_FALLBACK_DEFECT_FILE = "spec.json"
_NESTED_CLAUDE_ENV_KEYS = (
    "CLAUDECODE",
    "CLAUDE_CODE_ENTRYPOINT",
    "CLAUDE_CODE_SESSION_ID",
    "CLAUDE_CODE_SSE_PORT",
)
_ALLOWED_ENV_KEYS = frozenset(
    {
        "PATH",
        "HOME",
        "USER",
        "LOGNAME",
        "SHELL",
        "TERM",
        "COLORTERM",
        "TMPDIR",
        "TEMP",
        "TMP",
        "LANG",
        "TZ",
        "NO_COLOR",
        "FORCE_COLOR",
        "HTTP_PROXY",
        "HTTPS_PROXY",
        "ALL_PROXY",
        "NO_PROXY",
        "http_proxy",
        "https_proxy",
        "all_proxy",
        "no_proxy",
        "SSL_CERT_FILE",
        "SSL_CERT_DIR",
        "NODE_EXTRA_CA_CERTS",
        "SYSTEMROOT",
        "WINDIR",
        "COMSPEC",
        "PATHEXT",
        "APPDATA",
        "LOCALAPPDATA",
        "USERPROFILE",
        "PROGRAMFILES",
        "PROGRAMFILES(X86)",
        "HOMEDRIVE",
        "HOMEPATH",
        "NUMBER_OF_PROCESSORS",
        "OS",
        "PROCESSOR_ARCHITECTURE",
        "PROGRAMDATA",
    }
)
_ALLOWED_ENV_PREFIXES = ("LC_", "XDG_", "CLAUDE_", "ANTHROPIC_")
_HARNESS_INPUT_FILES = ("spec.json", "diff.patch", "lens.json")
_DIRECT_PATCH_CACHE_DIRS = frozenset(
    {"__pycache__", ".pytest_cache", ".mypy_cache", ".ruff_cache"}
)


def env_timeout() -> int:
    return int(os.environ.get("BENCH_CLAUDE_TIMEOUT", "300"))


def claude_child_env(env: dict[str, str] | None = None) -> dict[str, str]:
    """Return a strict allowlisted child environment without nested markers."""
    source = os.environ if env is None else env
    child: dict[str, str] = {}
    for key, value in source.items():
        if key in _NESTED_CLAUDE_ENV_KEYS:
            continue
        if key in _ALLOWED_ENV_KEYS or key.startswith(_ALLOWED_ENV_PREFIXES):
            child[key] = value
    for key in _NESTED_CLAUDE_ENV_KEYS:
        child.pop(key, None)
    return child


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
            env=claude_child_env(),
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


def _safe_relative_file(value: object) -> str | None:
    if not isinstance(value, str) or not value:
        return None
    if "\x00" in value or value.startswith("/") or "\\" in value:
        return None
    if _DRIVE_RE.match(value):
        return None
    parts = value.split("/")
    if any(part in ("", ".", "..") for part in parts):
        return None
    if posixpath.normpath(value) != value:
        return None
    return value


def _bounded_text(value: object, limit: int, fallback: str) -> str:
    text = value.strip() if isinstance(value, str) else ""
    if not text:
        text = fallback
    if len(text) > limit:
        if limit <= 1:
            return text[:limit]
        return text[: limit - 1] + "…"
    return text


def _normalize_lens_defect(defect: object, index: int) -> dict:
    item = defect if isinstance(defect, dict) else {}
    file_value = _safe_relative_file(item.get("file")) or _FALLBACK_DEFECT_FILE
    line = item.get("line")
    if isinstance(line, bool) or not isinstance(line, int) or line < 1:
        line = 1
    rule_id = _bounded_text(
        item.get("rule_id"), 200, f"{_DEFAULT_DEFECT_RULE_ID}-{index + 1}"
    )
    summary = _bounded_text(
        item.get("summary"), 2000, f"lens reported defect {index + 1}"
    )
    repro_cmd = item.get("repro_cmd")
    if not isinstance(repro_cmd, str):
        repro_cmd = ""
    repro_cmd = repro_cmd[:2000]
    return {
        "file": file_value,
        "line": line,
        "rule_id": rule_id,
        "summary": summary,
        "repro_cmd": repro_cmd,
    }


def lens_prompt(payload: dict) -> str:
    spec = payload.get("spec") or {}
    state = payload.get("state") or {}
    artifact = payload.get("artifact") or {}
    lens = state.get("lens") or {}
    objective = spec.get("objective", "")
    commands = spec.get("acceptance_commands", [])
    command_lines = "\n".join(
        f"- {item.get('id')}: `{item.get('command')}`"
        for item in commands
        if isinstance(item, dict)
    ) or "- (none)"
    role_id = lens.get("role_id", "")
    scope = ", ".join(lens.get("scope_globs") or []) or "(all)"
    direct_patch = ", ".join(lens.get("direct_patch_globs") or []) or "(none)"
    rubric = lens.get("rubric_path")
    rubric_line = (
        f"Rubric path (relative to the snapshot): {rubric}\n" if rubric else ""
    )
    workspace = artifact.get("workspace") or {}
    commit_sha = workspace.get("commit_sha", "unknown")
    base_commit = workspace.get("base_commit", "unknown")
    return (
        "You are an independent VERDICT_ONLY lens reviewer for a coding task.\n"
        "The current directory is an isolated sandbox snapshot of the submitted commit "
        "with no .git metadata. It contains `spec.json`, `diff.patch`, `lens.json`, "
        "and the snapshot files. Read `spec.json`, `diff.patch`, and `lens.json`, "
        "and inspect the snapshot files in scope.\n"
        f"Lens role_id: {role_id}\n"
        "Lens mode: VERDICT_ONLY\n"
        f"Scope globs: {scope}\n"
        f"Direct patch globs owned by parallel DIRECT_PATCH lenses: {direct_patch}\n"
        "Files matching those direct_patch_globs are owned by parallel DIRECT_PATCH "
        "lenses and are NOT verdict-blocking defects by themselves; evaluate the rest "
        "of the artifact and do not return BLOCK solely for outdated or missing "
        "direct-patch-owned docs.\n"
        f"{rubric_line}"
        f"Objective: {objective}\n"
        f"Base commit: {base_commit}\n"
        f"Submitted commit: {commit_sha}\n"
        "Acceptance commands (listed for reference only):\n"
        f"{command_lines}\n"
        "IMPORTANT no-full-rerun rule: the mechanical gate already executed the full "
        "acceptance suite on this exact commit, so do NOT re-run the full acceptance "
        "suite or long self-test commands (they are listed for reference only). "
        "Use only targeted lightweight commands (grep/sed, focused unit tests, "
        "tiny temporary repro) and focus on diff/semantics/boundary review.\n"
        "Do not modify repository files.\n"
        "Decide the verdict: exit_code 0 = PASS (objective satisfied and no "
        "blocking defects), 1 = BLOCK (concrete retryable defect), "
        "2 = UNDECIDABLE (cannot determine).\n"
        "Return ONLY a JSON object with no markdown fences and no surrounding prose, "
        "shaped exactly like:\n"
        '{"role_id": "lens-role-id", "exit_code": 0, "defects": '
        '[{"file": "path/to/file", "line": 1, "rule_id": "rule-id", '
        '"summary": "one sentence", "repro_cmd": "targeted command"}], '
        '"patch_diff": "", "session_id": "lens-session-id"}\n'
        "The `role_id` must match the lens role_id above. `exit_code` must be 0, 1, "
        "or 2. Each defect must include file (safe relative POSIX path), line (>= 1), "
        "rule_id, summary, and repro_cmd. For VERDICT_ONLY, `patch_diff` MUST be an "
        "empty string. When exit_code is 0, `defects` MUST be an empty array. "
        "For exit_code 1 or 2, include at least one defect explaining the verdict."
    )


def _file_sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _harness_input_hashes(cwd: Path) -> dict[str, str]:
    hashes: dict[str, str] = {}
    for name in _HARNESS_INPUT_FILES:
        path = cwd / name
        if not path.is_file():
            raise RuntimeError(f"direct patch sandbox is missing {name}")
        hashes[name] = _file_sha256(path)
    return hashes


def _clean_generated_caches(work: Path) -> None:
    for path in sorted(work.rglob("*"), key=lambda item: len(item.parts), reverse=True):
        try:
            rel_parts = path.relative_to(work).parts
        except ValueError:
            continue
        if ".git" in rel_parts:
            continue
        if path.is_dir() and path.name in _DIRECT_PATCH_CACHE_DIRS:
            shutil.rmtree(path, ignore_errors=True)
        elif path.is_file() and path.suffix in (".pyc", ".pyo"):
            try:
                path.unlink()
            except OSError:
                pass


def direct_patch_prompt(payload: dict) -> str:
    spec = payload.get("spec") or {}
    state = payload.get("state") or {}
    artifact = payload.get("artifact") or {}
    lens = state.get("lens") or {}
    objective = spec.get("objective", "")
    commands = spec.get("acceptance_commands", [])
    command_lines = "\n".join(
        f"- {item.get('id')}: `{item.get('command')}`"
        for item in commands
        if isinstance(item, dict)
    ) or "- (none)"
    role_id = lens.get("role_id", "")
    scope = ", ".join(lens.get("scope_globs") or []) or "(all)"
    allowed = ", ".join(lens.get("allowed_patch_globs") or []) or "(none)"
    rubric = lens.get("rubric_path")
    rubric_line = (
        f"Rubric path (relative to the snapshot): {rubric}\n" if rubric else ""
    )
    frozen = (spec.get("frozen_boundaries") or {}).get("paths") or []
    frozen_text = ", ".join(frozen) if frozen else "(none)"
    workspace = artifact.get("workspace") or {}
    commit_sha = workspace.get("commit_sha", "unknown")
    base_commit = workspace.get("base_commit", "unknown")
    return (
        "You are an independent DIRECT_PATCH lens worker for a coding task.\n"
        "The current directory is an isolated writable snapshot of the submitted commit "
        "with no original .git metadata. It contains `spec.json`, `diff.patch`, `lens.json`, "
        "and the snapshot files. Read `lens.json` for lens metadata and read the rubric "
        "file if a rubric path is provided.\n"
        f"Lens role_id: {role_id}\n"
        "Lens mode: DIRECT_PATCH\n"
        f"Scope globs: {scope}\n"
        f"{rubric_line}"
        f"Allowed patch globs (you may edit ONLY files matching these): {allowed}\n"
        f"Frozen paths you MUST NOT modify: {frozen_text}\n"
        f"Objective: {objective}\n"
        f"Base commit: {base_commit}\n"
        f"Submitted commit: {commit_sha}\n"
        "Acceptance commands (listed for reference only):\n"
        f"{command_lines}\n"
        "IMPORTANT no-full-rerun rule: the mechanical gate already executed the full "
        "acceptance suite on this exact commit, so do NOT re-run the full acceptance "
        "suite or long self-test commands (they are listed for reference only). "
        "Use only targeted lightweight commands (grep/sed, focused unit tests, "
        "tiny temporary repro) and focus on making minimal, scoped edits.\n"
        "Harness files `spec.json`, `diff.patch`, and `lens.json` are immutable: "
        "do not modify, delete, rename, or replace them.\n"
        "Edit the snapshot files directly with your file-editing tools in this "
        "directory. Do not create or switch git branches and do not run git commit; "
        "the harness computes the final git diff from your edits.\n"
        "Decide the verdict: exit_code 0 = complete (your edits are returned as a "
        "patch), 1 = BLOCK (cannot fix or unsafe), 2 = UNDECIDABLE. For exit_code 0 "
        "leave `defects` empty; for exit_code 1 or 2 include at least one defect.\n"
        "Return ONLY a JSON object with no markdown fences and no surrounding prose, "
        "shaped exactly like:\n"
        '{"role_id": "lens-role-id", "exit_code": 0, "defects": [], '
        '"patch_diff": "", "session_id": "lens-session-id"}\n'
        "The `role_id` must match the lens role_id above. `exit_code` must be 0, 1, "
        "or 2. For DIRECT_PATCH, set `patch_diff` to an empty string; the harness "
        "computes the actual patch from your working-tree edits. Each defect must "
        "include file (safe relative POSIX path), line (>= 1), rule_id, summary, "
        "and repro_cmd."
    )


def _lens_session_id(parsed: dict) -> str:
    if parsed.get("is_error"):
        raise RuntimeError(
            f"claude lens reported an error: {parsed.get('error') or parsed.get('result')}"
        )
    session_id = str(parsed.get("session_id") or "").strip()
    if not session_id:
        raise RuntimeError("claude lens returned no session_id")
    return session_id[:200]


def _parse_lens_decision(parsed: dict, role_id: str) -> tuple[int, list[dict]]:
    try:
        decision = extract_json_object(str(parsed.get("result") or ""))
    except Exception as exc:
        raise RuntimeError(
            f"could not parse lens JSON from claude result: {exc}; "
            f"result={str(parsed.get('result'))[:500]!r}"
        ) from exc
    if "role_id" in decision and decision.get("role_id") != role_id:
        raise RuntimeError(
            f"lens returned role_id {decision.get('role_id')!r}, expected {role_id!r}"
        )
    exit_code = decision.get("exit_code")
    if (
        isinstance(exit_code, bool)
        or not isinstance(exit_code, int)
        or exit_code not in (0, 1, 2)
    ):
        raise RuntimeError(f"lens returned invalid exit_code: {exit_code!r}")
    if exit_code == 0:
        return exit_code, []
    raw_defects = decision.get("defects")
    if not isinstance(raw_defects, list):
        raw_defects = []
    defects = [
        _normalize_lens_defect(item, index)
        for index, item in enumerate(raw_defects[:1000])
    ]
    if not defects:
        reason = _bounded_text(
            decision.get("reason"),
            2000,
            "lens blocked the artifact"
            if exit_code == 1
            else "lens could not decide",
        )
        defects = [
            {
                "file": _FALLBACK_DEFECT_FILE,
                "line": 1,
                "rule_id": "lens-verdict",
                "summary": reason,
                "repro_cmd": "",
            }
        ]
    return exit_code, defects


def _handle_direct_patch(payload: dict, lens: dict) -> dict:
    task_id = payload["task_id"]
    role_id = lens.get("role_id")
    if not isinstance(role_id, str) or not role_id.strip():
        raise RuntimeError("state.lens.role_id is required")
    role_id = role_id.strip()
    attempt_id = payload.get("attempt_id", "")
    source_sandbox = Path.cwd().resolve()
    temp_root = Path(tempfile.mkdtemp(prefix="agent-blackboard-direct-patch-"))
    try:
        work = temp_root / "repo"
        shutil.copytree(
            source_sandbox,
            work,
            symlinks=True,
            ignore=shutil.ignore_patterns(".git"),
        )
        before_hashes = _harness_input_hashes(work)
        run_git(work, ["init", "-q"])
        run_git(work, ["add", "-A", "-f"])
        run_git(
            work,
            [
                "-c",
                "commit.gpgsign=false",
                "commit",
                "-q",
                "--no-verify",
                "-m",
                "lens snapshot",
            ],
        )
        baseline = run_git(work, ["rev-parse", "HEAD"]).stdout.decode().strip()
        parsed = run_claude(
            "lens",
            task_id,
            attempt_id,
            direct_patch_prompt(payload),
            work,
        )
        session_id = _lens_session_id(parsed)
        _clean_generated_caches(work)
        try:
            after_hashes = _harness_input_hashes(work)
        except RuntimeError:
            after_hashes = {}
        modified = [
            name
            for name in _HARNESS_INPUT_FILES
            if after_hashes.get(name) != before_hashes.get(name)
        ]
        if modified:
            summary = (
                "direct patch lens modified harness input file(s): "
                + ", ".join(modified)
            )
            return {
                "role_id": role_id,
                "exit_code": 1,
                "defects": [
                    {
                        "file": _FALLBACK_DEFECT_FILE,
                        "line": 1,
                        "rule_id": "lens-input-modified",
                        "summary": _bounded_text(summary, 2000, summary),
                        "repro_cmd": "",
                    }
                ],
                "patch_diff": "",
                "session_id": session_id,
            }
        exit_code, defects = _parse_lens_decision(parsed, role_id)
        patch_diff = ""
        if exit_code == 0:
            run_git(work, ["add", "-A", "-f"])
            run_git(
                work,
                ["reset", "-q", baseline, "--", *_HARNESS_INPUT_FILES],
            )
            diff_proc = run_git(
                work,
                [
                    "-c",
                    "core.quotepath=false",
                    "diff",
                    "--cached",
                    "--no-color",
                    baseline,
                ],
            )
            try:
                patch_diff = diff_proc.stdout.decode("utf-8")
            except UnicodeDecodeError as exc:
                raise RuntimeError(
                    f"direct patch diff is not valid UTF-8: {exc}"
                ) from exc
            if not patch_diff.strip():
                patch_diff = ""
        return {
            "role_id": role_id,
            "exit_code": exit_code,
            "defects": defects,
            "patch_diff": patch_diff,
            "session_id": session_id,
        }
    finally:
        shutil.rmtree(temp_root, ignore_errors=True)


def handle_lens(payload: dict) -> dict:
    task_id = payload["task_id"]
    state = payload.get("state") or {}
    lens = state.get("lens")
    if not isinstance(lens, dict):
        raise RuntimeError("lens worker requires state.lens")
    mode = lens.get("mode")
    role_id = lens.get("role_id")
    if not isinstance(role_id, str) or not role_id.strip():
        raise RuntimeError("state.lens.role_id is required")
    role_id = role_id.strip()
    if mode == "DIRECT_PATCH":
        return _handle_direct_patch(payload, lens)
    if mode != "VERDICT_ONLY":
        raise RuntimeError(
            f"lens mode {mode!r} is unsupported; expected VERDICT_ONLY or DIRECT_PATCH"
        )
    attempt_id = payload.get("attempt_id", "")

    parsed = run_claude(
        "lens",
        task_id,
        attempt_id,
        lens_prompt(payload),
        Path.cwd(),
    )
    session_id = _lens_session_id(parsed)
    exit_code, defects = _parse_lens_decision(parsed, role_id)
    return {
        "role_id": role_id,
        "exit_code": exit_code,
        "defects": defects,
        "patch_diff": "",
        "session_id": session_id,
    }


def _feedback_prompt_section(state: dict) -> str | None:
    round_num = state.get("round")
    feedback = state.get("feedback")
    if (
        not isinstance(round_num, int)
        or isinstance(round_num, bool)
        or round_num <= 1
        or not isinstance(feedback, dict)
    ):
        return None
    lines = [f"Feedback from the previous round (round {round_num - 1}):"]
    previous = feedback.get("previous_artifact")
    if isinstance(previous, dict):
        lines.append(
            "- Previous artifact: "
            f"artifact_id={previous.get('artifact_id')} "
            f"branch={previous.get('branch')} "
            f"commit_sha={previous.get('commit_sha')} "
            f"base_commit={previous.get('base_commit')} "
            f"repo_root={previous.get('repo_root')}"
        )
    lines.append(
        f"- Bundle: path={feedback.get('bundle_path')} "
        f"(task-dir-relative, not a repo-cwd path; contents inlined below) "
        f"sha256={feedback.get('bundle_sha256')}"
    )
    lines.append(
        f"- Feedback JSON: path={feedback.get('feedback_path')} "
        f"(task-dir-relative, not a repo-cwd path; contents inlined below) "
        f"sha256={feedback.get('feedback_bundle_sha256')}"
    )
    verdict = feedback.get("verdict")
    if isinstance(verdict, dict):
        lines.append(
            f"- Verdict ({verdict.get('stage')}): "
            f"exit_code={verdict.get('exit_code')} "
            f"result={verdict.get('result')} "
            f"reason={verdict.get('reason')}"
        )
        checks = verdict.get("checks")
        if isinstance(checks, list):
            for check in checks[:12]:
                if not isinstance(check, dict):
                    continue
                log = check.get("log") if isinstance(check.get("log"), dict) else {}
                lines.append(
                    f"  - check {check.get('id')}: exit_code={check.get('exit_code')} "
                    f"reason={check.get('reason')} log_path={log.get('path')} "
                    f"(task-dir-relative) log_sha256={log.get('sha256')}"
                )
    defects = feedback.get("defects")
    if isinstance(defects, list) and defects:
        lines.append("- Defects to fix (rule_id / file:line / summary / repro_cmd):")
        for defect in defects[:20]:
            if not isinstance(defect, dict):
                continue
            lines.append(
                f"  - rule_id={defect.get('rule_id')} "
                f"file={defect.get('file')}:{defect.get('line')} "
                f"summary={defect.get('summary')} "
                f"repro_cmd={defect.get('repro_cmd')}"
            )
    elif round_num > 1:
        lines.append("- Defects to fix: (no review bundle defects; see verdict/logs)")
    gate_logs = feedback.get("gate_logs")
    if isinstance(gate_logs, list) and gate_logs:
        lines.append("- Failed check logs (bounded tails):")
        for entry in gate_logs[:3]:
            if not isinstance(entry, dict):
                continue
            lines.append(
                f"  - check_id={entry.get('check_id')} "
                f"exit_code={entry.get('exit_code')} "
                f"path={entry.get('path')} (task-dir-relative) "
                f"sha256={entry.get('sha256')}"
            )
            tail = str(entry.get("tail") or "")
            lines.append("    tail:")
            for tail_line in tail.splitlines()[-60:]:
                lines.append("      " + tail_line[:500])
    lines.append(
        "Instructions: Your round branch starts at the previous artifact commit "
        "above. Fix the reported issues incrementally on top of that commit and "
        "preserve prior valid changes from earlier rounds; do not revert or "
        "discard working fixes. Re-run targeted checks to verify the fixes. "
        "Bundle, feedback, and log paths above are relative to the task directory, "
        "not the repository working directory, and are not directly openable from "
        "the repo cwd; the key defect details and log tails are inlined above."
    )
    return "\n".join(lines)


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
    prompt = (
        f"You are the developer subagent for task `{task_id}`.\n"
        f"Objective: {objective}\n"
        f"The current directory is the repository root. Frozen paths you MUST NOT modify: {frozen_text}.\n"
        f"Acceptance commands (run from the repository root):\n{command_lines}\n"
        "Read the source and the tests, implement the fix, and run the acceptance commands until they pass. "
        "Do not create or switch git branches and do not run git commit; the coordinator records your working-tree changes. "
        "When done, reply with a short summary of the files you changed."
    )
    feedback_section = _feedback_prompt_section(payload.get("state") or {})
    if feedback_section:
        prompt = (
            prompt
            + "\n\n--- Retry feedback (bounded; paths are task-dir-relative) ---\n"
            + feedback_section
        )
    return prompt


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

    if round_num > 1:
        feedback = state.get("feedback")
        if not isinstance(feedback, dict):
            raise RuntimeError(
                f"round {round_num} requires state.feedback.previous_artifact; "
                f"refusing to fall back to spec base {base_commit}"
            )
        previous = feedback.get("previous_artifact")
        if not isinstance(previous, dict):
            raise RuntimeError(
                f"round {round_num} requires state.feedback.previous_artifact; "
                f"refusing to fall back to spec base {base_commit}"
            )
        start_commit = previous.get("commit_sha")
        if not isinstance(start_commit, str) or not start_commit.strip():
            raise RuntimeError(
                f"round {round_num} requires state.feedback.previous_artifact.commit_sha; "
                f"refusing to fall back to spec base {base_commit}"
            )
        resolved = run_git(
            cwd, ["rev-parse", "--verify", f"{start_commit}^{{commit}}"], check=False
        )
        if resolved.returncode != 0:
            raise RuntimeError(
                f"round {round_num} previous artifact commit {start_commit!r} "
                "does not exist in the repository: "
                + resolved.stderr.decode("utf-8", errors="replace").strip()
            )
        start_commit = resolved.stdout.decode("utf-8", errors="replace").strip()
        ancestor = run_git(
            cwd, ["merge-base", "--is-ancestor", base_commit, start_commit], check=False
        )
        if ancestor.returncode == 1:
            raise RuntimeError(
                f"round {round_num} spec base_commit {base_commit} is not an "
                f"ancestor of previous artifact commit {start_commit}; "
                "refusing inconsistent feedback"
            )
        if ancestor.returncode != 0:
            raise RuntimeError(
                f"round {round_num} could not verify base_commit {base_commit} "
                f"is an ancestor of previous artifact commit {start_commit}: "
                + ancestor.stderr.decode("utf-8", errors="replace").strip()
            )
    else:
        start_commit = base_commit

    branch = f"dev-{task_id}-r{round_num:03d}"
    run_git(cwd, ["checkout", "-B", branch, start_commit])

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
    elif head == start_commit:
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
        elif role == "lens":
            output = handle_lens(payload)
        else:
            raise RuntimeError(f"unsupported role: {role!r}")
        sys.stdout.write(json.dumps(output, ensure_ascii=False) + "\n")
        return 0
    except Exception as exc:  # noqa: BLE001
        sys.stderr.write(f"claude_worker error: {exc}\n")
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
