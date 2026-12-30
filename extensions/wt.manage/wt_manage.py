#!/usr/bin/env python3
"""wt.manage: per-bot deterministic git worktree lifecycle manager (stdlib only).

Commands: open, list, close, doctor, gc, hook.  Exit codes: 0 ok, 1 rejected or
issue, 2 operational/undecidable failure.  The lease ledger lives at
``$CODYNC_HOME/diy/worktrees.json`` (schema
``codync-diy/worktree-leases/v1``) and is protected by the adjacent
``worktrees.lock`` file.

Target platform: POSIX/Linux (git worktree paths, symlink and permission
semantics); run on Windows hosts through WSL.
"""

from __future__ import annotations

import argparse
import json
import os
import posixpath
import re
import shutil
import stat
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from core import host as core_host
from core.profile import (
    SLUG_RE,
    ProfileValidationError,
    validate_team_profile,
)
from core.storage import (
    StorageLockTimeout,
    StoragePathError,
    atomic_write_bytes,
    file_lock,
    path_is_within,
    resolve_path_checked,
)

LEASES_SCHEMA = "codync-diy/worktree-leases/v1"
TASK_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$")
TIMESTAMP_RE = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?Z$")
DEFAULT_WORKTREE_ROOT = "~/worktrees"
DEFAULT_BRANCH = "main"
DEFAULT_REMOTE = "origin"
DEFAULT_AM_BIN = "am"
DEFAULT_RETENTION_HOURS = 24
DEFAULT_ZOMBIE_HOURS = 24
AM_DOCTOR_TIMEOUT = 60
AM_UNKNOWN_COMMAND_RE = re.compile(
    r"invalid choice|unknown (?:command|subcommand)|no such (?:command|subcommand)|"
    r"invalid subcommand|unrecognized (?:command|subcommand)",
    re.IGNORECASE,
)
AM_MODE_OPTION_RE = re.compile(
    r"^[ \t]*(?:usage:.*?)?(?:-[A-Za-z],\s*)?(?:\[)?--mode(?:\s|=|,|\])",
    re.MULTILINE,
)
GIT_TIMEOUT = 60
GIT_FETCH_TIMEOUT = 120
LOCK_TIMEOUT = 30.0
LINK_STATUSES = ("created", "skipped_missing", "skipped_optional")
LEASE_FIELDS = (
    "project",
    "repo",
    "bot",
    "task",
    "path",
    "mode",
    "branch",
    "base_ref",
    "base_sha",
    "created_at",
    "status",
    "close_reason",
    "closed_at",
    "closing_at",
    "branch_deleted",
    "bootstrap_links",
)
LINK_RECORD_FIELDS = ("source", "target", "mode", "optional", "status")


class WtError(Exception):
    """Controlled worktree lifecycle error with an explicit exit code."""

    def __init__(self, code: int, message: str):
        super().__init__(message)
        self.code = code
        self.message = message


def _resolve_home(explicit: str | None) -> Path:
    if explicit:
        return Path(explicit)
    env = os.environ.get("CODYNC_HOME")
    if env:
        return Path(env)
    return Path(os.path.expanduser("~")) / ".codync"


def _profile_path(args, home: Path) -> Path:
    explicit = getattr(args, "profile", None)
    if explicit:
        return Path(explicit)
    return home / "diy" / "team_profile.json"


def _ledger_path(home: Path) -> Path:
    return home / "diy" / "worktrees.json"


def _lock_path(home: Path) -> Path:
    return home / "diy" / "worktrees.lock"


def _now_utc() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).strftime(
        "%Y-%m-%dT%H:%M:%SZ"
    )


def _now_dt() -> datetime:
    return datetime.now(timezone.utc)


def _parse_ts(value: str) -> datetime:
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


def _norm_path(value: str | os.PathLike) -> Path:
    return Path(os.path.realpath(os.path.abspath(os.path.expanduser(str(value)))))


def _same_path(left: str | os.PathLike, right: str | os.PathLike) -> bool:
    return _norm_path(left) == _norm_path(right)


def _detail(proc_or_text) -> str:
    if isinstance(proc_or_text, str):
        text = proc_or_text
    else:
        text = (proc_or_text.stderr or proc_or_text.stdout or "").strip()
    if not text:
        return "no output"
    return " | ".join(text.splitlines()[-3:])


def _load_profile(profile_path: Path) -> tuple[dict, dict]:
    try:
        raw = profile_path.read_text(encoding="utf-8")
    except FileNotFoundError as error:
        raise WtError(2, f"team profile not found: {profile_path}") from error
    except OSError as error:
        raise WtError(2, f"cannot read team profile {profile_path}: {error}") from error
    try:
        data = json.loads(raw)
    except json.JSONDecodeError as error:
        raise WtError(1, f"team profile is not valid JSON: {error}") from error
    if not isinstance(data, dict):
        raise WtError(1, "team profile must be a JSON object")
    try:
        validated = validate_team_profile(
            data, allow_runtime=False, require_blackboard=False
        )
    except ProfileValidationError as error:
        raise WtError(1, str(error)) from error
    return data, validated


def _known_bots(profile: dict) -> set[str]:
    bots: set[str] = set()
    members = profile.get("members")
    if isinstance(members, dict):
        bots.update(str(key) for key in members)
    for slot in ("admin", "lead"):
        if slot in profile:
            bots.add(slot)
    for mapping_name in ("workers", "lenses"):
        mapping = profile.get(mapping_name)
        if isinstance(mapping, dict):
            bots.update(str(key) for key in mapping)
    return bots


def _projects(validated: dict) -> dict:
    projects = validated.get("projects")
    return projects if isinstance(projects, dict) else {}


def _validate_project_arg(value: str, validated: dict) -> str:
    if not isinstance(value, str) or not SLUG_RE.fullmatch(value):
        raise WtError(1, "invalid project slug (expected 2-48 lowercase letters, digits, hyphens)")
    projects = _projects(validated)
    if value not in projects:
        raise WtError(1, f"unknown project: {value}")
    return value


def _validate_bot_arg(value: str, profile: dict) -> str:
    if not isinstance(value, str) or not SLUG_RE.fullmatch(value):
        raise WtError(1, "invalid bot identifier")
    if value not in _known_bots(profile):
        raise WtError(1, f"unknown bot (not declared by team profile): {value}")
    return value


def _validate_task_arg(value: str | None) -> str:
    if not isinstance(value, str) or not TASK_RE.fullmatch(value):
        raise WtError(
            1, "invalid task (expected ^[a-z0-9][a-z0-9_-]{0,63}$)"
        )
    return value


def _validate_ref_arg(value: str | None, label: str) -> None:
    if value is None:
        return
    if not isinstance(value, str) or value == "" or value.strip() == "":
        raise WtError(1, f"{label} must be a non-empty ref")
    if len(value) > 250:
        raise WtError(1, f"{label} is too long")
    if any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in value):
        raise WtError(1, f"{label} must not contain control characters")
    if value.startswith("-") or ".." in value or " " in value:
        raise WtError(1, f"{label} must be a valid ref")


def _validate_base_arg(value: str | None) -> None:
    _validate_ref_arg(value, "--base")


def _resolve_root(validated: dict) -> Path:
    raw = validated.get("worktree_root") or DEFAULT_WORKTREE_ROOT
    try:
        return resolve_path_checked(Path(os.path.expanduser(raw)), "worktree root")
    except StoragePathError as error:
        raise WtError(2, str(error)) from error


def _resolve_project_repo(cfg: dict) -> Path:
    try:
        return resolve_path_checked(
            Path(os.path.expanduser(cfg["repo"])), "project repo"
        )
    except (StoragePathError, OSError) as error:
        raise WtError(2, f"cannot resolve project repo: {error}") from error


def _lease_path(root: Path, project: str, bot: str, task: str) -> Path:
    return root / project / bot / task


def _git(args: list[str], cwd=None, timeout: int = GIT_TIMEOUT):
    env = os.environ.copy()
    env["GIT_OPTIONAL_LOCKS"] = "0"
    env["GIT_TERMINAL_PROMPT"] = "0"
    env["LC_ALL"] = "C"
    cmd = ["git"]
    if cwd is not None:
        cmd += ["-C", str(cwd)]
    cmd += list(args)
    try:
        return subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            env=env,
            timeout=timeout,
        )
    except FileNotFoundError as error:
        raise WtError(2, "git executable not found") from error
    except subprocess.TimeoutExpired as error:
        raise WtError(2, f"git command timed out: {' '.join(args[:3])}") from error
    except OSError as error:
        raise WtError(2, f"cannot run git: {error}") from error


def _rev_parse(repo: Path, ref: str) -> str | None:
    proc = _git(["rev-parse", "--verify", "--quiet", f"{ref}^{{commit}}"], cwd=repo)
    if proc.returncode == 0 and proc.stdout.strip():
        return proc.stdout.strip()
    return None


def _ref_exists(repo: Path, ref: str) -> bool:
    return _rev_parse(repo, ref) is not None


def _is_ancestor(repo: Path, commit: str, base: str) -> bool:
    proc = _git(["merge-base", "--is-ancestor", commit, base], cwd=repo)
    if proc.returncode == 0:
        return True
    if proc.returncode == 1:
        return False
    raise WtError(1, f"cannot check ancestry: {_detail(proc)}")


# --- ledger validation and storage ------------------------------------------


def _empty_ledger() -> dict:
    return {"schema": LEASES_SCHEMA, "leases": []}


def _require_lease_timestamp(value, field: str) -> str:
    if not isinstance(value, str) or not TIMESTAMP_RE.fullmatch(value):
        raise ValueError(f"{field}: must be a UTC ISO timestamp ending with Z")
    try:
        _parse_ts(value)
    except ValueError as error:
        raise ValueError(f"{field}: invalid timestamp") from error
    return value


def _validate_link_record(item, field: str) -> dict:
    if not isinstance(item, dict):
        raise ValueError(f"{field}: must be an object")
    if set(item.keys()) != set(LINK_RECORD_FIELDS):
        raise ValueError(f"{field}: unexpected or missing fields")
    for key in ("source", "target"):
        value = item.get(key)
        if not isinstance(value, str) or not value:
            raise ValueError(f"{field}.{key}: must be a non-empty string")
    if item.get("mode") not in ("symlink", "copy"):
        raise ValueError(f"{field}.mode: must be symlink or copy")
    if not isinstance(item.get("optional"), bool):
        raise ValueError(f"{field}.optional: must be a boolean")
    if item.get("status") not in LINK_STATUSES:
        raise ValueError(f"{field}.status: invalid link status")
    return item


def _valid_branch_name(value) -> bool:
    if not isinstance(value, str) or not value or len(value) > 250:
        return False
    if any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in value):
        return False
    if any(ch in value for ch in " ~^:?*[\\"):
        return False
    if (
        value == "@"
        or value.startswith("-")
        or value.startswith("/")
        or value.endswith("/")
        or value.endswith(".")
        or "//" in value
        or ".." in value
        or "@{" in value
    ):
        return False
    for part in value.split("/"):
        if not part or part.startswith(".") or part.endswith(".lock"):
            return False
    return True


def _validate_lease_record(lease, index: int) -> dict:
    field = f"leases[{index}]"
    if not isinstance(lease, dict):
        raise ValueError(f"{field}: must be an object")
    if set(lease.keys()) != set(LEASE_FIELDS):
        unknown = sorted(set(lease.keys()) - set(LEASE_FIELDS))
        missing = sorted(set(LEASE_FIELDS) - set(lease.keys()))
        raise ValueError(
            f"{field}: unexpected/missing fields unknown={unknown} missing={missing}"
        )
    project = lease["project"]
    if not isinstance(project, str) or not SLUG_RE.fullmatch(project):
        raise ValueError(f"{field}.project: invalid project slug")
    for key in ("repo", "path", "base_ref", "base_sha"):
        value = lease[key]
        if not isinstance(value, str) or not value:
            raise ValueError(f"{field}.{key}: must be a non-empty string")
        if "\x00" in value or any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in value):
            raise ValueError(f"{field}.{key}: must not contain control characters")
    bot = lease["bot"]
    if not isinstance(bot, str) or not SLUG_RE.fullmatch(bot):
        raise ValueError(f"{field}.bot: invalid bot identifier")
    task = lease["task"]
    if not isinstance(task, str) or not TASK_RE.fullmatch(task):
        raise ValueError(f"{field}.task: invalid task identifier")
    mode = lease["mode"]
    if mode not in ("dev", "verify"):
        raise ValueError(f"{field}.mode: must be dev or verify")
    branch = lease["branch"]
    if mode == "dev":
        if not isinstance(branch, str) or not _valid_branch_name(branch):
            raise ValueError(f"{field}.branch: dev lease requires a valid branch")
    else:
        if branch is not None:
            raise ValueError(f"{field}.branch: verify lease branch must be null")
    _require_lease_timestamp(lease["created_at"], f"{field}.created_at")
    status = lease["status"]
    if status not in ("open", "closing", "closed"):
        raise ValueError(f"{field}.status: must be open, closing, or closed")
    reason = lease["close_reason"]
    if reason not in (None, "closed", "aborted", "gc"):
        raise ValueError(f"{field}.close_reason: invalid close reason")
    for key in ("closed_at", "closing_at"):
        value = lease[key]
        if value is not None:
            _require_lease_timestamp(value, f"{field}.{key}")
    if status == "closed":
        if lease["closed_at"] is None or reason is None:
            raise ValueError(f"{field}: closed lease requires closed_at and close_reason")
    else:
        if lease["closed_at"] is not None or reason is not None:
            raise ValueError(f"{field}: active lease must have null closed_at/close_reason")
        if status == "open" and lease["closing_at"] is not None:
            raise ValueError(f"{field}: open lease must have null closing_at")
        if status == "closing" and lease["closing_at"] is None:
            raise ValueError(f"{field}: closing lease requires closing_at")
    if not isinstance(lease["branch_deleted"], bool):
        raise ValueError(f"{field}.branch_deleted: must be a boolean")
    links = lease["bootstrap_links"]
    if not isinstance(links, list) or len(links) > 64:
        raise ValueError(f"{field}.bootstrap_links: must be an array of at most 64 items")
    for idx, item in enumerate(links):
        _validate_link_record(item, f"{field}.bootstrap_links[{idx}]")
    return lease


def _validate_ledger_doc(doc) -> dict:
    if not isinstance(doc, dict):
        raise ValueError("ledger must be a JSON object")
    if set(doc.keys()) != {"schema", "leases"}:
        raise ValueError("ledger must contain exactly schema and leases")
    if doc.get("schema") != LEASES_SCHEMA:
        raise ValueError(f"unsupported ledger schema: {doc.get('schema')!r}")
    leases = doc.get("leases")
    if not isinstance(leases, list):
        raise ValueError("leases must be an array")
    for index, lease in enumerate(leases):
        _validate_lease_record(lease, index)
    return doc


def _load_ledger(path: Path) -> dict:
    try:
        raw = path.read_bytes()
    except FileNotFoundError:
        return _empty_ledger()
    except OSError as error:
        raise WtError(2, f"cannot read worktree ledger: {error}") from error
    try:
        doc = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as error:
        raise WtError(2, f"worktree ledger is not valid JSON: {error}") from error
    try:
        return _validate_ledger_doc(doc)
    except ValueError as error:
        raise WtError(2, f"worktree ledger is malformed: {error}") from error


def _save_ledger(path: Path, ledger: dict) -> None:
    try:
        _validate_ledger_doc(ledger)
    except ValueError as error:
        raise WtError(2, f"refusing to write malformed ledger: {error}") from error
    payload = (
        json.dumps(ledger, ensure_ascii=False, indent=2, sort_keys=True) + "\n"
    ).encode("utf-8")
    try:
        atomic_write_bytes(path, payload, 0o600)
    except OSError as error:
        raise WtError(2, f"cannot write worktree ledger: {error}") from error


# --- git inspection helpers -------------------------------------------------


def _worktree_entries(repo: Path) -> list[dict]:
    proc = _git(["worktree", "list", "--porcelain"], cwd=repo)
    if proc.returncode != 0:
        raise WtError(1, f"git worktree list failed: {_detail(proc)}")
    entries: list[dict] = []
    current: dict | None = None
    for line in proc.stdout.splitlines():
        if line == "":
            if current is not None:
                entries.append(current)
                current = None
            continue
        if line.startswith("worktree "):
            if current is not None:
                entries.append(current)
            current = {
                "path": line[len("worktree ") :],
                "head": None,
                "branch": None,
                "detached": False,
                "prunable": False,
                "bare": False,
            }
        elif current is not None:
            if line.startswith("HEAD "):
                current["head"] = line[len("HEAD ") :].strip()
            elif line.startswith("branch "):
                current["branch"] = line[len("branch ") :].strip()
            elif line == "detached":
                current["detached"] = True
            elif line.startswith("prunable"):
                current["prunable"] = True
            elif line == "bare":
                current["bare"] = True
    if current is not None:
        entries.append(current)
    return entries


def _match_entry(entries: list[dict], path: str | Path) -> dict | None:
    for entry in entries:
        if _same_path(entry["path"], path):
            return entry
    return None


def _main_guard(repo: Path, default_branch: str) -> None:
    if not repo.is_dir():
        raise WtError(1, f"main checkout not found: {repo}")
    top = _git(["rev-parse", "--show-toplevel"], cwd=repo)
    if top.returncode != 0:
        raise WtError(1, f"main checkout is not a git worktree: {repo}")
    top_path = _norm_path(top.stdout.strip())
    repo_path = _norm_path(repo)
    if top_path != repo_path:
        raise WtError(
            1,
            f"main checkout top-level {top_path} does not match configured repo {repo_path}",
        )
    branch = _git(["rev-parse", "--abbrev-ref", "HEAD"], cwd=repo)
    if branch.returncode != 0:
        raise WtError(1, f"cannot determine main checkout branch: {_detail(branch)}")
    current = branch.stdout.strip()
    if current != default_branch:
        raise WtError(
            1,
            f"main checkout is on branch {current!r}; expected {default_branch!r}",
        )
    status = _git(["status", "--porcelain", "--untracked-files=normal"], cwd=repo)
    if status.returncode != 0:
        raise WtError(1, f"cannot inspect main checkout status: {_detail(status)}")
    if status.stdout.strip():
        raise WtError(1, f"main checkout is dirty: {default_branch} working tree must be clean")


def _dest_safety(root: Path, repo: Path, dest: Path) -> None:
    if _norm_path(dest) == _norm_path(root) or not path_is_within(dest, root):
        raise WtError(1, f"worktree path escapes worktree root: {dest}")
    if (
        _norm_path(dest) == _norm_path(repo)
        or path_is_within(dest, repo)
        or path_is_within(repo, dest)
    ):
        raise WtError(1, f"worktree path must not overlap the repository: {dest}")
    if os.path.lexists(dest):
        raise WtError(1, f"worktree path already exists: {dest}")


def _check_duplicate_lease(
    ledger: dict, project: str, bot: str, task: str, dest: Path
) -> None:
    dest_norm = _norm_path(dest)
    for lease in ledger["leases"]:
        if lease["status"] == "closed":
            continue
        if (
            lease["project"] == project
            and lease["bot"] == bot
            and lease["task"] == task
        ) or _norm_path(lease["path"]) == dest_norm:
            raise WtError(
                1,
                f"active lease already exists for {project}/{bot}/{task}",
            )


# --- AM hook -----------------------------------------------------------------


def _resolve_am_bin(value: str) -> str:
    expanded = os.path.expanduser(value)
    if expanded.startswith("/") or expanded.startswith("~"):
        candidate = Path(expanded)
        if candidate.is_file() and os.access(str(candidate), os.X_OK):
            return str(candidate)
        raise WtError(2, f"AM executable not found or not executable: {value}")
    found = shutil.which(value)
    if not found:
        raise WtError(2, f"AM executable not found on PATH: {value}")
    return found


def _preflight_am(repo: Path, cfg: dict, base_sha: str) -> tuple[bool, str | None, str | None]:
    am_mode = cfg.get("am", "auto")
    if am_mode == "off":
        return False, None, "disabled"
    base_proc = _git(["cat-file", "-e", f"{base_sha}:.am/project.json"], cwd=repo)
    base_has_am = base_proc.returncode == 0
    main_has_am = (repo / ".am" / "project.json").is_file()
    if am_mode == "required" and not base_has_am:
        raise WtError(
            2,
            "am=required but the selected base ref does not contain .am/project.json",
        )
    if am_mode == "auto" and main_has_am and not base_has_am:
        raise WtError(
            1,
            "project expects .am/project.json but the selected base ref does not contain it",
        )
    if base_has_am:
        am_bin = _resolve_am_bin(cfg.get("am_bin", DEFAULT_AM_BIN))
        return True, am_bin, None
    return False, None, "not_configured"


def _am_exec(
    am_bin: str,
    args: list[str],
    *,
    label: str,
    timeout: int = AM_DOCTOR_TIMEOUT,
):
    env = os.environ.copy()
    parent = str(Path(am_bin).parent)
    env["PATH"] = parent + os.pathsep + env.get("PATH", "")
    try:
        return subprocess.run(
            [am_bin, *args],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            env=env,
            timeout=timeout,
        )
    except subprocess.TimeoutExpired as error:
        raise WtError(2, f"am {label} timed out") from error
    except OSError as error:
        raise WtError(2, f"cannot run am {label}: {error}") from error


def _am_check_json(proc, label: str) -> dict:
    if proc.returncode != 0:
        code = 1 if proc.returncode == 1 else 2
        raise WtError(
            code,
            f"am {label} failed (exit {proc.returncode}): {_detail(proc)}",
        )
    try:
        parsed = json.loads(proc.stdout)
    except (TypeError, ValueError) as error:
        raise WtError(2, f"am {label} returned malformed JSON: {error}") from error
    if not isinstance(parsed, dict):
        raise WtError(2, f"am {label} JSON output must be an object")
    reported_exit = parsed.get("exit_code")
    if reported_exit is not None:
        if (
            not isinstance(reported_exit, int)
            or isinstance(reported_exit, bool)
            or reported_exit not in (0, 1, 2)
        ):
            raise WtError(
                2,
                f"am {label} returned invalid JSON exit_code: {reported_exit!r}",
            )
        if reported_exit != 0:
            raise WtError(
                reported_exit,
                f"am {label} reported failure (exit_code={reported_exit!r})",
            )
    return parsed


def _am_probe_help(am_bin: str, args: list[str], label: str) -> tuple[bool, str]:
    proc = _am_exec(am_bin, [*args, "--help"], label=f"{label} --help")
    output = (proc.stdout or "") + "\n" + (proc.stderr or "")
    if proc.returncode == 0:
        return True, output
    if AM_UNKNOWN_COMMAND_RE.search(output):
        return False, output
    raise WtError(
        2,
        f"am {label} --help failed unexpectedly "
        f"(exit {proc.returncode}): {_detail(output)}",
    )


def _am_validated_exit_code(value, label: str) -> int:
    if (
        not isinstance(value, int)
        or isinstance(value, bool)
        or value not in (0, 1, 2)
    ):
        raise WtError(2, f"{label} returned invalid exit_code: {value!r}")
    return value


def _am_attach_check_json(proc) -> list[str]:
    if proc.returncode == 2:
        raise WtError(2, f"am attach failed (exit 2): {_detail(proc)}")
    if proc.returncode not in (0, 1):
        raise WtError(
            2,
            f"am attach failed unexpectedly (exit {proc.returncode}): "
            f"{_detail(proc)}",
        )
    try:
        parsed = json.loads(proc.stdout)
    except (TypeError, ValueError) as error:
        raise WtError(2, f"am attach returned malformed JSON: {error}") from error
    if not isinstance(parsed, dict):
        raise WtError(2, "am attach JSON output must be an object")
    json_exit = proc.returncode
    if "exit_code" in parsed:
        exit_code = _am_validated_exit_code(parsed["exit_code"], "am attach")
        if exit_code == 2:
            raise WtError(2, "am attach reported failure (exit_code=2)")
        json_exit = exit_code
    reported_exit = max(proc.returncode, json_exit)

    git_hook = parsed.get("git_hook")
    if git_hook is not None:
        if not isinstance(git_hook, dict):
            raise WtError(2, "am attach git_hook must be an object")
        hook_status = None
        if "status" in git_hook:
            hook_status = git_hook["status"]
            if not isinstance(hook_status, str):
                raise WtError(2, "am attach git_hook status must be a string")
        hook_exit = 0
        if "exit_code" in git_hook:
            hook_exit = _am_validated_exit_code(
                git_hook["exit_code"], "am attach git_hook"
            )
        if hook_status == "error" or hook_exit != 0:
            if hook_exit == 1 and hook_status != "error":
                raise WtError(
                    1,
                    "am attach git_hook failed "
                    f"(status={hook_status!r} exit_code={hook_exit!r})",
                )
            raise WtError(
                2,
                "am attach git_hook failed "
                f"(status={hook_status!r} exit_code={hook_exit!r})",
            )

    hosts = parsed.get("hosts")
    if hosts is not None:
        if not isinstance(hosts, dict):
            raise WtError(2, "am attach hosts must be an object")
        for host_name, host in hosts.items():
            if not isinstance(host, dict):
                raise WtError(
                    2, f"am attach host {host_name!r} must be an object"
                )
            host_status = None
            if "status" in host:
                host_status = host["status"]
                if not isinstance(host_status, str):
                    raise WtError(
                        2,
                        f"am attach host {host_name!r} status must be a string",
                    )
            host_exit = 0
            if "exit_code" in host:
                host_exit = _am_validated_exit_code(
                    host["exit_code"], f"am attach host {host_name!r}"
                )
            if host_status == "error" or host_exit != 0:
                if host_exit == 1 and host_status != "error":
                    raise WtError(
                        1,
                        f"am attach host {host_name!r} failed "
                        f"(status={host_status!r} exit_code={host_exit!r})",
                    )
                raise WtError(
                    2,
                    f"am attach host {host_name!r} failed "
                    f"(status={host_status!r} exit_code={host_exit!r})",
                )

    warnings: list[str] = []
    if "warnings" in parsed:
        raw_warnings = parsed["warnings"]
        if not isinstance(raw_warnings, list) or not all(
            isinstance(item, str) for item in raw_warnings
        ):
            raise WtError(2, "am attach warnings must be a list of strings")
        warnings.extend(raw_warnings)

    doctor = parsed.get("doctor")
    if doctor is not None:
        if not isinstance(doctor, dict):
            raise WtError(2, "am attach doctor must be an object")
        if "exit_code" in doctor:
            doctor_exit = _am_validated_exit_code(
                doctor["exit_code"], "am attach doctor"
            )
            if doctor_exit == 2:
                raise WtError(2, "am attach doctor reported failure (exit_code=2)")
        if "notes" in doctor:
            notes = doctor["notes"]
            if not isinstance(notes, list) or not all(
                isinstance(item, str) for item in notes
            ):
                raise WtError(
                    2, "am attach doctor notes must be a list of strings"
                )
            warnings.extend(notes)

    combined = list(dict.fromkeys(warnings))
    if reported_exit == 1:
        recognizable = any(
            key in parsed for key in ("hosts", "git_hook", "doctor", "warnings")
        )
        if not recognizable:
            raise WtError(1, f"am attach failed (exit 1): {_detail(proc)}")
        if not combined:
            combined.append("am attach reported non-mount warnings (exit 1)")
    return combined


def _am_status_check(proc, path: Path) -> dict:
    if proc.returncode == 2:
        raise WtError(2, f"am status failed (exit 2): {_detail(proc)}")
    if proc.returncode not in (0, 1):
        raise WtError(
            2,
            f"am status failed unexpectedly (exit {proc.returncode}): "
            f"{_detail(proc)}",
        )
    try:
        parsed = json.loads(proc.stdout)
    except (TypeError, ValueError) as error:
        raise WtError(2, f"am status returned malformed JSON: {error}") from error
    if not isinstance(parsed, dict):
        raise WtError(2, "am status JSON output must be an object")
    json_exit = proc.returncode
    if "exit_code" in parsed:
        exit_code = _am_validated_exit_code(parsed["exit_code"], "am status")
        if exit_code == 2:
            raise WtError(2, "am status reported failure (exit_code=2)")
        json_exit = exit_code
    reported_exit = max(proc.returncode, json_exit)

    topology = parsed.get("topology")
    if not isinstance(topology, dict):
        raise WtError(2, "am status payload is missing a topology object")
    worktrees = topology.get("worktrees")
    if not isinstance(worktrees, list):
        raise WtError(2, "am status topology.worktrees must be a list")
    matches = []
    for index, entry in enumerate(worktrees):
        if not isinstance(entry, dict):
            raise WtError(
                2, f"am status topology worktree entry {index} must be an object"
            )
        entry_path = entry.get("path")
        if not isinstance(entry_path, str) or not entry_path:
            raise WtError(
                2,
                f"am status topology worktree entry {index} path must be a "
                "non-empty string",
            )
        if _same_path(entry_path, path):
            matches.append(entry)
    if len(matches) != 1:
        if not matches:
            raise WtError(
                2, f"am status topology has no entry for worktree: {path}"
            )
        raise WtError(
            2, f"am status topology has duplicate entries for worktree: {path}"
        )
    entry = matches[0]
    flags = {}
    for field in ("bare", "prunable", "clean", "unlanded"):
        value = entry.get(field)
        if not isinstance(value, bool):
            raise WtError(
                2,
                f"am status topology entry field {field!r} must be a JSON boolean",
            )
        flags[field] = value
    if (
        flags["bare"] is True
        or flags["prunable"] is True
        or flags["clean"] is False
        or flags["unlanded"] is True
    ):
        raise WtError(
            1,
            "am status reports worktree is not closeable "
            f"(exit={reported_exit}): bare={flags['bare']} "
            f"prunable={flags['prunable']} clean={flags['clean']} "
            f"unlanded={flags['unlanded']}",
        )
    return parsed


def _run_am_doctor(am_bin: str, dest: Path) -> None:
    proc = _am_exec(
        am_bin, ["doctor", "--repo", str(dest), "--json"], label="doctor"
    )
    _am_check_json(proc, "doctor")


def _am_bootstrap(
    am_bin: str, dest: Path, mode: str, bot: str, task: str
) -> list[str]:
    supported, help_output = _am_probe_help(am_bin, ["attach"], "attach")
    if supported:
        if AM_MODE_OPTION_RE.search(help_output):
            am_mode = "readonly" if mode == "verify" else "dev"
            proc = _am_exec(
                am_bin,
                [
                    "attach",
                    "--repo",
                    str(dest),
                    "--mode",
                    am_mode,
                    "--actor",
                    bot,
                    "--task-id",
                    task,
                    "--local",
                    "--json",
                ],
                label="attach",
            )
            return _am_attach_check_json(proc)
        proc = _am_exec(
            am_bin,
            ["attach", "--repo", str(dest), "--local", "--json"],
            label="attach",
        )
        return _am_attach_check_json(proc)
    _run_am_doctor(am_bin, dest)
    return []


# --- bootstrap links ---------------------------------------------------------


def _recheck_link_rel(value: str, label: str) -> str:
    if not isinstance(value, str) or not value:
        raise WtError(1, f"invalid bootstrap link {label}: empty path")
    if value.startswith("/") or "\\" in value or "\x00" in value:
        raise WtError(1, f"invalid bootstrap link {label}: {value!r}")
    if any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in value):
        raise WtError(1, f"invalid bootstrap link {label}: control characters")
    if posixpath.normpath(value) != value:
        raise WtError(1, f"invalid bootstrap link {label}: not normalized")
    parts = value.split("/")
    if any(part in ("", ".", "..") for part in parts):
        raise WtError(1, f"invalid bootstrap link {label}: {value!r}")
    if any(part == ".git" for part in parts):
        raise WtError(1, f"invalid bootstrap link {label}: .git is not allowed")
    return value


def _reject_nested_symlinks(root: Path, source: str) -> None:
    for dirpath, dirnames, filenames in os.walk(str(root), followlinks=False):
        for name in list(dirnames) + list(filenames):
            candidate = Path(dirpath) / name
            try:
                st = os.lstat(candidate)
            except OSError as error:
                raise WtError(
                    1, f"cannot inspect bootstrap link source {source}: {error}"
                ) from error
            if stat.S_ISLNK(st.st_mode):
                rel = candidate.relative_to(root).as_posix()
                raise WtError(
                    1,
                    f"bootstrap link source contains a symlink: {source}/{rel}",
                )


def _apply_bootstrap_links(repo: Path, dest: Path, links_cfg: list[dict]) -> list[dict]:
    results: list[dict] = []
    repo_real = resolve_path_checked(repo, "project repo")
    dest_real = resolve_path_checked(dest, "worktree")
    for link in links_cfg:
        source = _recheck_link_rel(link["source"], "source")
        target = _recheck_link_rel(link["target"], "target")
        mode = link.get("mode", "symlink")
        optional = bool(link.get("optional", False))
        source_path = repo / source
        if not os.path.lexists(source_path):
            if optional:
                results.append(
                    {
                        "source": source,
                        "target": target,
                        "mode": mode,
                        "optional": optional,
                        "status": "skipped_optional",
                    }
                )
                continue
            raise WtError(1, f"bootstrap link source is missing: {source}")
        if os.path.islink(source_path):
            raise WtError(1, f"bootstrap link source must not be a symlink: {source}")
        try:
            source_real = resolve_path_checked(source_path, "bootstrap link source")
        except StoragePathError as error:
            raise WtError(1, str(error)) from error
        if source_real == repo_real or not path_is_within(source_real, repo_real):
            raise WtError(
                1, f"bootstrap link source escapes the repository: {source}"
            )
        if not (source_real.is_file() or source_real.is_dir()):
            raise WtError(
                1, f"bootstrap link source is not a file or directory: {source}"
            )
        target_path = dest / target
        if os.path.lexists(target_path):
            raise WtError(1, f"bootstrap link target already exists: {target}")
        parts = target.split("/")
        cursor = Path(dest)
        for part in parts[:-1]:
            cursor = cursor / part
            try:
                st = os.lstat(cursor)
            except FileNotFoundError:
                continue
            except OSError as error:
                raise WtError(
                    1, f"cannot inspect bootstrap link target parent {part}: {error}"
                ) from error
            if stat.S_ISLNK(st.st_mode):
                raise WtError(
                    1, f"bootstrap link target parent is a symlink: {part}"
                )
            if not stat.S_ISDIR(st.st_mode):
                raise WtError(
                    1, f"bootstrap link target parent is not a directory: {part}"
                )
            try:
                parent_real = resolve_path_checked(cursor, "bootstrap link target parent")
            except StoragePathError as error:
                raise WtError(1, str(error)) from error
            if not path_is_within(parent_real, dest_real):
                raise WtError(
                    1, f"bootstrap link target escapes the worktree: {target}"
                )
        ignored = _git(["check-ignore", "-q", "--", target], cwd=dest)
        if ignored.returncode != 0:
            raise WtError(
                1, f"bootstrap link target is not ignored by git: {target}"
            )
        try:
            target_path.parent.mkdir(parents=True, exist_ok=True)
            if os.path.lexists(target_path):
                raise WtError(1, f"bootstrap link target already exists: {target}")
            if mode == "symlink":
                os.symlink(str(source_real), str(target_path))
            elif source_real.is_dir():
                _reject_nested_symlinks(source_real, source)
                shutil.copytree(str(source_real), str(target_path))
            else:
                shutil.copy2(str(source_real), str(target_path))
        except WtError:
            raise
        except OSError as error:
            raise WtError(
                1, f"cannot create bootstrap link {target}: {error}"
            ) from error
        results.append(
            {
                "source": source,
                "target": target,
                "mode": mode,
                "optional": optional,
                "status": "created",
            }
        )
    return results


# --- open --------------------------------------------------------------------


def _create_worktree(repo: Path, dest: Path, base_sha: str, branch: str | None) -> None:
    if branch is not None:
        proc = _git(
            ["worktree", "add", "-b", branch, str(dest), base_sha], cwd=repo
        )
    else:
        proc = _git(["worktree", "add", "--detach", str(dest), base_sha], cwd=repo)
    if proc.returncode != 0:
        raise WtError(1, f"git worktree add failed: {_detail(proc)}")


def _cleanup_created(repo: Path, dest: Path, branch: str | None) -> None:
    try:
        if os.path.lexists(dest):
            proc = _git(["worktree", "remove", "--force", str(dest)], cwd=repo)
            if proc.returncode != 0 and os.path.lexists(dest):
                shutil.rmtree(dest, ignore_errors=True)
        _git(["worktree", "prune"], cwd=repo)
        if branch is not None:
            _git(["branch", "-D", branch], cwd=repo)
    except Exception:
        pass


def _fetch_and_resolve_base(
    repo: Path, cfg: dict, base: str, no_fetch: bool
) -> tuple[str, str, str]:
    remote = cfg.get("remote", DEFAULT_REMOTE)
    remote_proc = _git(["remote", "get-url", remote], cwd=repo)
    has_remote = remote_proc.returncode == 0
    fetch_enabled = bool(cfg.get("fetch", True)) and not no_fetch
    if fetch_enabled:
        if has_remote:
            proc = _git(["fetch", remote], cwd=repo, timeout=GIT_FETCH_TIMEOUT)
            if proc.returncode != 0:
                raise WtError(2, f"git fetch {remote} failed: {_detail(proc)}")
            fetch_status = "fetched"
        else:
            fetch_status = "skipped_no_remote"
    else:
        fetch_status = "skipped_disabled"
    candidates: list[str] = []
    if has_remote:
        candidates.append(f"refs/remotes/{remote}/{base}")
    candidates.append(f"refs/heads/{base}")
    candidates.append(base)
    for candidate in candidates:
        sha = _rev_parse(repo, candidate)
        if sha:
            return fetch_status, candidate, sha
    raise WtError(1, f"cannot resolve base ref {base!r} in {repo}")


def _open_json(
    *,
    dest: Path,
    project: str,
    bot: str,
    task: str,
    mode: str,
    branch: str | None,
    base_ref: str,
    base_sha: str,
    am_status: str,
    fetch_status: str,
    links: list[dict],
    warnings: list[str],
) -> str:
    payload = {
        "pathA": str(dest),
        "path": str(dest),
        "project": project,
        "bot": bot,
        "task": task,
        "mode": mode,
        "branch": branch,
        "base_ref": base_ref,
        "base_sha": base_sha,
        "am_status": am_status,
        "fetch": fetch_status,
        "links": links,
        "warnings": warnings,
    }
    return json.dumps(payload, ensure_ascii=False, sort_keys=True)


def command_open(args) -> int:
    home = _resolve_home(getattr(args, "codync_home", None))
    profile_path = _profile_path(args, home)
    profile, validated = _load_profile(profile_path)
    project = _validate_project_arg(getattr(args, "project", None), validated)
    cfg = _projects(validated)[project]
    bot = _validate_bot_arg(getattr(args, "bot", None), profile)
    task = _validate_task_arg(getattr(args, "task", None))
    mode = getattr(args, "mode", "dev") or "dev"
    if mode not in ("dev", "verify"):
        raise WtError(1, "mode must be dev or verify")
    base_arg = getattr(args, "base", None)
    ref_arg = getattr(args, "ref", None)
    _validate_base_arg(base_arg)
    _validate_ref_arg(ref_arg, "--ref")
    if ref_arg is not None:
        if mode != "verify":
            raise WtError(1, "--ref is only allowed with --mode verify")
        if base_arg is not None:
            raise WtError(1, "--ref and --base are mutually exclusive")
    default_branch = cfg.get("default_branch", DEFAULT_BRANCH)
    base = base_arg if base_arg is not None else default_branch
    root = _resolve_root(validated)
    repo = _resolve_project_repo(cfg)
    dest = _lease_path(root, project, bot, task)
    branch = f"wt/{bot}/{task}" if mode == "dev" else None
    ledger_path = _ledger_path(home)
    lock_path = _lock_path(home)
    try:
        with file_lock(
            lock_path,
            timeout=LOCK_TIMEOUT,
            name="worktree ledger",
            mode=0o600,
        ):
            ledger = _load_ledger(ledger_path)
            _check_duplicate_lease(ledger, project, bot, task, dest)
            _main_guard(repo, default_branch)
            _dest_safety(root, repo, dest)
            if ref_arg is not None:
                resolved_sha = _rev_parse(repo, ref_arg)
                if resolved_sha is None:
                    raise WtError(
                        1, f"cannot resolve --ref {ref_arg!r} in {repo}"
                    )
                fetch_status = "skipped_ref"
                base_ref = ref_arg
                base_sha = resolved_sha
            else:
                fetch_status, base_ref, base_sha = _fetch_and_resolve_base(
                    repo,
                    cfg,
                    base,
                    no_fetch=bool(getattr(args, "no_fetch", False)),
                )
            if branch is not None and _ref_exists(repo, f"refs/heads/{branch}"):
                raise WtError(1, f"branch already exists: {branch}")
            am_needed, am_bin, am_status = _preflight_am(repo, cfg, base_sha)
            dest.parent.mkdir(parents=True, exist_ok=True)
            created = False
            branch_created = False
            warnings: list[str] = []
            try:
                _create_worktree(repo, dest, base_sha, branch)
                created = True
                branch_created = branch is not None
                if am_needed:
                    warnings = _am_bootstrap(am_bin, dest, mode, bot, task)
                    am_status = "ok"
                links = _apply_bootstrap_links(
                    repo, dest, cfg.get("bootstrap_links", [])
                )
                lease = {
                    "project": project,
                    "repo": str(_norm_path(repo)),
                    "bot": bot,
                    "task": task,
                    "path": str(dest),
                    "mode": mode,
                    "branch": branch,
                    "base_ref": base_ref,
                    "base_sha": base_sha,
                    "created_at": _now_utc(),
                    "status": "open",
                    "close_reason": None,
                    "closed_at": None,
                    "closing_at": None,
                    "branch_deleted": False,
                    "bootstrap_links": links,
                }
                ledger["leases"].append(lease)
                _save_ledger(ledger_path, ledger)
            except BaseException:
                if created or branch_created:
                    _cleanup_created(
                        repo,
                        dest,
                        branch if branch_created else None,
                    )
                raise
    except StorageLockTimeout as error:
        raise WtError(2, f"cannot acquire worktree ledger lock: {error}") from error
    print(
        _open_json(
            dest=dest,
            project=project,
            bot=bot,
            task=task,
            mode=mode,
            branch=branch,
            base_ref=base_ref,
            base_sha=base_sha,
            am_status=am_status,
            fetch_status=fetch_status,
            links=links,
            warnings=warnings,
        )
    )
    return 0


# --- list --------------------------------------------------------------------


def _default_branch_sha(repo: Path, cfg: dict) -> str | None:
    default_branch = cfg.get("default_branch", DEFAULT_BRANCH)
    remote = cfg.get("remote", DEFAULT_REMOTE)
    for ref in (
        f"refs/heads/{default_branch}",
        f"refs/remotes/{remote}/{default_branch}",
        default_branch,
    ):
        sha = _rev_parse(repo, ref)
        if sha:
            return sha
    return None


def _lease_merge_state(repo: Path, cfg: dict, lease: dict) -> str:
    """Classify a lease as unmodified, merged, or unmerged.

    A freshly opened dev lease has HEAD == base_sha and ahead == 0; it has no
    work to merge yet and must not be reported as merged. A lease whose
    worktree/branch is gone falls back to base_sha for legacy reporting.
    """
    default_sha = _default_branch_sha(repo, cfg)
    if default_sha is None:
        return "unmerged"
    head = None
    have_head = False
    path = Path(lease["path"])
    if path.is_dir():
        proc = _git(["rev-parse", "HEAD"], cwd=path)
        if proc.returncode == 0:
            head = proc.stdout.strip()
            have_head = bool(head)
    if head is None and lease.get("branch"):
        head = _rev_parse(repo, f"refs/heads/{lease['branch']}")
        have_head = head is not None
    if head is None:
        head = lease.get("base_sha")
    if not head:
        return "unmerged"
    base_sha = lease.get("base_sha")
    if have_head and isinstance(base_sha, str) and base_sha == head:
        return "unmodified"
    return "merged" if _is_ancestor(repo, head, default_sha) else "unmerged"


def _lease_merged(repo: Path, cfg: dict, lease: dict) -> bool:
    return _lease_merge_state(repo, cfg, lease) == "merged"


def _worktree_dirty(path: Path) -> bool:
    if not path.is_dir():
        return False
    proc = _git(["status", "--porcelain", "--untracked-files=normal"], cwd=path)
    if proc.returncode != 0:
        raise WtError(1, f"cannot inspect worktree status: {_detail(proc)}")
    return bool(proc.stdout.strip())


def command_list(args) -> int:
    home = _resolve_home(getattr(args, "codync_home", None))
    profile_path = _profile_path(args, home)
    _profile, validated = _load_profile(profile_path)
    ledger = _load_ledger(_ledger_path(home))
    show_all = bool(getattr(args, "all", False))
    project_filter = getattr(args, "project", None)
    if project_filter is not None:
        project_filter = _validate_project_arg(project_filter, validated)
    now = _now_dt()
    items = []
    for lease in ledger["leases"]:
        if project_filter is not None and lease["project"] != project_filter:
            continue
        if not show_all and lease["status"] not in ("open", "closing"):
            continue
        cfg = _projects(validated).get(lease["project"])
        path = Path(lease["path"])
        exists = path.is_dir()
        dirty = False
        merged = False
        merge_state = "unmerged"
        if cfg is not None:
            try:
                repo = _resolve_project_repo(cfg)
                if exists:
                    dirty = _worktree_dirty(path)
                if repo.is_dir():
                    merge_state = _lease_merge_state(repo, cfg, lease)
                    merged = merge_state == "merged"
            except WtError as error:
                if error.code == 2:
                    raise
        created = _parse_ts(lease["created_at"])
        age_hours = max(0.0, (now - created).total_seconds() / 3600.0)
        items.append(
            {
                "project": lease["project"],
                "bot": lease["bot"],
                "task": lease["task"],
                "mode": lease["mode"],
                "path": lease["path"],
                "branch": lease["branch"],
                "status": lease["status"],
                "created_at": lease["created_at"],
                "age_hours": round(age_hours, 2),
                "exists": exists,
                "dirty": dirty,
                "merged": merged,
                "merge_state": merge_state,
            }
        )
    if getattr(args, "json", False):
        print(json.dumps({"leases": items}, ensure_ascii=False, sort_keys=True))
    else:
        if not items:
            print("wt list: no leases")
        for item in items:
            print(
                f"{item['project']}/{item['bot']}/{item['task']} "
                f"mode={item['mode']} status={item['status']} "
                f"branch={item['branch'] or '-'} exists={item['exists']} "
                f"dirty={item['dirty']} merged={item['merged']} "
                f"merge_state={item['merge_state']} "
                f"age_hours={item['age_hours']} path={item['path']}"
            )
    return 0


# --- close -------------------------------------------------------------------


def _check_worktree_clean(path: Path, *, abort: bool, force: bool) -> None:
    proc = _git(["status", "--porcelain", "--untracked-files=normal"], cwd=path)
    if proc.returncode != 0:
        raise WtError(1, f"cannot inspect worktree status: {_detail(proc)}")
    if not proc.stdout.strip():
        return
    if abort and force:
        return
    if abort:
        raise WtError(
            1, "worktree is not clean; use --abort --force to discard changes"
        )
    raise WtError(
        1,
        "worktree is not clean; merge or discard changes before close, "
        "or use --abort",
    )


def _am_close_active(path: Path, repo: Path, cfg: dict) -> bool:
    am_mode = cfg.get("am", "auto")
    if am_mode == "off":
        return False
    worktree_has_am = (path / ".am" / "project.json").is_file()
    main_has_am = (repo / ".am" / "project.json").is_file()
    if am_mode == "required":
        if not worktree_has_am and not main_has_am:
            raise WtError(
                2,
                "am=required but neither the worktree nor the main checkout "
                "contains .am/project.json",
            )
        return True
    return worktree_has_am or main_has_am


def _entry_head(repo: Path, path: Path, entry: dict | None) -> str:
    head = entry.get("head") if isinstance(entry, dict) else None
    if head:
        return head
    head_proc = _git(["rev-parse", "HEAD"], cwd=path)
    if head_proc.returncode != 0:
        raise WtError(1, f"cannot resolve worktree HEAD: {_detail(head_proc)}")
    return head_proc.stdout.strip()


def _require_dev_merged(
    repo: Path,
    path: Path,
    head: str,
    default_branch: str,
    default_sha: str,
    *,
    count_first: bool = False,
) -> None:
    merged = False
    if count_first:
        count_proc = _git(
            ["rev-list", "--count", f"refs/heads/{default_branch}..HEAD"], cwd=path
        )
        if count_proc.returncode == 0 and count_proc.stdout.strip() == "0":
            merged = True
    if not merged:
        merged = _is_ancestor(repo, head, default_sha)
    if not merged:
        raise WtError(
            1,
            f"worktree HEAD is not merged into {default_branch}; "
            "merge first or use --abort",
        )


def _verify_close_eligibility(
    lease: dict, repo: Path, cfg: dict, path: Path, entry: dict | None = None
) -> bool:
    if not _am_close_active(path, repo, cfg):
        return False
    am_bin = _resolve_am_bin(cfg.get("am_bin", DEFAULT_AM_BIN))
    supported, _help_output = _am_probe_help(
        am_bin, ["worktree", "check-close"], "worktree check-close"
    )
    if supported:
        proc = _am_exec(
            am_bin,
            ["worktree", "check-close", "--repo", str(path), "--json"],
            label="worktree check-close",
        )
        _am_check_json(proc, "worktree check-close")
        return True
    _check_worktree_clean(path, abort=False, force=False)
    status = _am_exec(
        am_bin, ["status", "--repo", str(path), "--json"], label="status"
    )
    _am_status_check(status, path)
    if lease["mode"] == "dev":
        default_branch = cfg.get("default_branch", DEFAULT_BRANCH)
        default_sha = _rev_parse(repo, f"refs/heads/{default_branch}")
        if default_sha is None:
            raise WtError(1, f"default branch does not exist: {default_branch}")
        _require_dev_merged(
            repo,
            path,
            _entry_head(repo, path, entry),
            default_branch,
            default_sha,
            count_first=True,
        )
    return True


def _validate_close_guards(
    lease: dict, repo: Path, cfg: dict, abort: bool, force: bool = False
) -> None:
    path = Path(lease["path"])
    _check_worktree_clean(path, abort=abort, force=force)
    entries = _worktree_entries(repo)
    entry = _match_entry(entries, path)
    if entry is None:
        raise WtError(
            1, f"leased path is not a registered linked worktree: {lease['path']}"
        )
    if lease["mode"] == "dev":
        expected_ref = f"refs/heads/{lease['branch']}"
        if entry["branch"] != expected_ref:
            raise WtError(
                1,
                f"worktree branch mismatch: expected {lease['branch']!r}, "
                f"found {entry['branch'] or 'detached'}",
            )
        if not abort:
            default_branch = cfg.get("default_branch", DEFAULT_BRANCH)
            default_sha = _rev_parse(repo, f"refs/heads/{default_branch}")
            if default_sha is None:
                raise WtError(1, f"default branch does not exist: {default_branch}")
            if not _verify_close_eligibility(lease, repo, cfg, path, entry):
                _require_dev_merged(
                    repo,
                    path,
                    _entry_head(repo, path, entry),
                    default_branch,
                    default_sha,
                )
    else:
        if entry["branch"] is not None or not entry["detached"]:
            raise WtError(1, "verify worktree is not detached")
        if not abort:
            head = _rev_parse(path, "HEAD")
            if head is None or head != lease["base_sha"]:
                raise WtError(
                    1,
                    "verify worktree HEAD differs from lease base_sha; "
                    "detached commits would be lost; pass --abort to "
                    "explicitly discard them",
                )
            _verify_close_eligibility(lease, repo, cfg, path, entry)


def _refresh_main_safe(repo: Path, cfg: dict) -> tuple[str, list[str]]:
    warnings: list[str] = []
    default_branch = cfg.get("default_branch", DEFAULT_BRANCH)
    branch_proc = _git(["rev-parse", "--abbrev-ref", "HEAD"], cwd=repo)
    if branch_proc.returncode != 0 or branch_proc.stdout.strip() != default_branch:
        warnings.append("main checkout is not on the default branch; skipped refresh")
        return "skipped", warnings
    status = _git(["status", "--porcelain", "--untracked-files=normal"], cwd=repo)
    if status.returncode != 0 or status.stdout.strip():
        warnings.append("main checkout is dirty; skipped refresh")
        return "skipped", warnings
    remote = cfg.get("remote", DEFAULT_REMOTE)
    has_remote = _git(["remote", "get-url", remote], cwd=repo).returncode == 0
    if not has_remote:
        warnings.append("main checkout has no remote; skipped refresh")
        return "skipped", warnings
    if bool(cfg.get("fetch", True)):
        fetch = _git(["fetch", remote], cwd=repo, timeout=GIT_FETCH_TIMEOUT)
        if fetch.returncode != 0:
            warnings.append(f"main refresh fetch failed: {_detail(fetch)}")
            return "fetch_failed", warnings
    remote_ref = f"refs/remotes/{remote}/{default_branch}"
    target_sha = _rev_parse(repo, remote_ref)
    if target_sha is None:
        warnings.append(f"remote default branch ref not found: {remote_ref}; skipped refresh")
        return "skipped", warnings
    before = _rev_parse(repo, "HEAD")
    if before is None:
        warnings.append("cannot resolve main checkout HEAD; skipped refresh")
        return "skipped", warnings
    if before == target_sha:
        return "up_to_date", warnings
    try:
        head_is_ancestor = _is_ancestor(repo, before, target_sha)
        target_is_ancestor = _is_ancestor(repo, target_sha, before)
    except WtError as error:
        warnings.append(
            f"cannot compare main checkout with {remote_ref}: {error.message}"
        )
        return "merge_failed", warnings
    if target_is_ancestor:
        warnings.append(
            f"main checkout is ahead of {remote_ref}; skipped refresh"
        )
        return "skipped_local_ahead", warnings
    if not head_is_ancestor:
        warnings.append(
            f"main checkout has diverged from {remote_ref}; skipped refresh"
        )
        return "skipped", warnings
    merge = _git(["merge", "--ff-only", remote_ref], cwd=repo)
    if merge.returncode != 0:
        warnings.append(f"main refresh merge failed: {_detail(merge)}")
        return "merge_failed", warnings
    after = _rev_parse(repo, "HEAD")
    if after != target_sha:
        warnings.append(
            f"main refresh did not land on {remote_ref}; left main unchanged"
        )
        return "merge_failed", warnings
    return "fast_forwarded", warnings


_refresh_main = _refresh_main_safe


def _close_payload(
    *,
    lease: dict,
    warnings: list[str],
    main_refresh: str,
) -> dict:
    return {
        "removed": True,
        "branch_deleted": bool(lease.get("branch_deleted", False)),
        "main_refresh": main_refresh,
        "warnings": warnings,
        "project": lease["project"],
        "bot": lease["bot"],
        "task": lease["task"],
        "path": lease["path"],
        "branch": lease["branch"],
        "mode": lease["mode"],
        "status": lease["status"],
        "close_reason": lease["close_reason"],
        "closed_at": lease["closed_at"],
    }


def command_close(args) -> int:
    home = _resolve_home(getattr(args, "codync_home", None))
    profile_path = _profile_path(args, home)
    profile, validated = _load_profile(profile_path)
    task_arg = _validate_task_arg(getattr(args, "task", None))
    project_arg = getattr(args, "project", None)
    bot_arg = getattr(args, "bot", None)
    if project_arg is not None:
        project_arg = _validate_project_arg(project_arg, validated)
    if bot_arg is not None:
        bot_arg = _validate_bot_arg(bot_arg, profile)
    abort = bool(getattr(args, "abort", False))
    force = bool(getattr(args, "force", False))
    if force and not abort:
        raise WtError(1, "--force is only valid with --abort")
    delete_branch = bool(getattr(args, "delete_branch", False))
    ledger_path = _ledger_path(home)
    lock_path = _lock_path(home)
    warnings: list[str] = []
    try:
        with file_lock(
            lock_path,
            timeout=LOCK_TIMEOUT,
            name="worktree ledger",
            mode=0o600,
        ):
            ledger = _load_ledger(ledger_path)
            matches = []
            for lease in ledger["leases"]:
                if lease["task"] != task_arg:
                    continue
                if project_arg is not None and lease["project"] != project_arg:
                    continue
                if bot_arg is not None and lease["bot"] != bot_arg:
                    continue
                matches.append(lease)
            active = [lease for lease in matches if lease["status"] in ("open", "closing")]
            if not active:
                raise WtError(1, f"no active lease found for task: {task_arg}")
            if len(active) > 1:
                raise WtError(
                    1,
                    "multiple active leases match; specify --project and --bot",
                )
            lease = active[0]
            project = lease["project"]
            bot = lease["bot"]
            task = lease["task"]
            if project not in _projects(validated):
                raise WtError(1, f"lease project is not configured in profile: {project}")
            if bot not in _known_bots(profile):
                raise WtError(1, f"lease bot is not declared in profile: {bot}")
            cfg = _projects(validated)[project]
            root = _resolve_root(validated)
            repo = _resolve_project_repo(cfg)
            if not _same_path(lease["repo"], repo):
                raise WtError(
                    1,
                    f"lease repo {lease['repo']} does not match configured repo {repo}",
                )
            expected_path = _lease_path(root, project, bot, task)
            if _norm_path(lease["path"]) != _norm_path(expected_path):
                raise WtError(
                    1,
                    f"lease path does not match deterministic path {expected_path}: "
                    f"{lease['path']}",
                )
            if not path_is_within(lease["path"], root):
                raise WtError(1, f"lease path is outside worktree root: {lease['path']}")
            if _same_path(lease["path"], repo) or path_is_within(lease["path"], repo):
                raise WtError(1, f"lease path points into the main checkout: {lease['path']}")
            entries = _worktree_entries(repo)
            entry = _match_entry(entries, lease["path"])
            resume_closing = (
                lease["status"] == "closing"
                and not Path(lease["path"]).is_dir()
                and (entry is None or entry.get("prunable"))
            )
            if not resume_closing:
                if entry is None or _same_path(entry["path"], repo):
                    raise WtError(
                        1,
                        f"leased path is not a registered linked worktree: {lease['path']}",
                    )
                if not Path(lease["path"]).is_dir():
                    raise WtError(1, f"lease worktree path is missing: {lease['path']}")
                _validate_close_guards(lease, repo, cfg, abort, force)
            if lease["status"] != "closing":
                lease["status"] = "closing"
                lease["closing_at"] = _now_utc()
                _save_ledger(ledger_path, ledger)
            branch = lease["branch"]
            branch_deleted = False
            branch_delete_failed = False
            if not resume_closing:
                remove_args = ["worktree", "remove"]
                if abort:
                    remove_args.append("--force")
                remove_args.append(lease["path"])
                try:
                    removed = _git(remove_args, cwd=repo)
                except WtError as error:
                    lease["status"] = "open"
                    lease["closing_at"] = None
                    _save_ledger(ledger_path, ledger)
                    raise WtError(
                        error.code,
                        f"git worktree remove failed: {error.message}",
                    ) from error
                if removed.returncode != 0:
                    lease["status"] = "open"
                    lease["closing_at"] = None
                    _save_ledger(ledger_path, ledger)
                    raise WtError(
                        1, f"git worktree remove failed: {_detail(removed)}"
                    )
                try:
                    pruned = _git(["worktree", "prune"], cwd=repo)
                    if pruned.returncode != 0:
                        warnings.append(
                            f"git worktree prune failed: {_detail(pruned)}"
                        )
                except WtError as error:
                    warnings.append(f"git worktree prune failed: {error.message}")
            if delete_branch and branch:
                try:
                    deleted = _git(
                        ["branch", "-D" if abort else "-d", branch], cwd=repo
                    )
                    if deleted.returncode == 0:
                        branch_deleted = True
                    elif _rev_parse(repo, f"refs/heads/{branch}") is None:
                        branch_deleted = True
                    else:
                        branch_delete_failed = True
                        warnings.append(
                            f"branch delete failed for {branch}: {_detail(deleted)}"
                        )
                except WtError as error:
                    branch_delete_failed = True
                    warnings.append(
                        f"branch delete failed for {branch}: {error.message}"
                    )
            lease["status"] = "closed"
            lease["close_reason"] = "aborted" if abort else "closed"
            lease["closed_at"] = _now_utc()
            lease["branch_deleted"] = branch_deleted
            _save_ledger(ledger_path, ledger)
            if abort:
                main_refresh = "skipped"
                refresh_warnings = ["aborted worktree; skipped main refresh"]
            else:
                try:
                    main_refresh, refresh_warnings = _refresh_main_safe(repo, cfg)
                except WtError as error:
                    main_refresh = "failed"
                    refresh_warnings = [f"main refresh failed: {error.message}"]
            warnings.extend(refresh_warnings)
    except StorageLockTimeout as error:
        raise WtError(2, f"cannot acquire worktree ledger lock: {error}") from error
    payload = _close_payload(lease=lease, warnings=warnings, main_refresh=main_refresh)
    if getattr(args, "json", False):
        print(json.dumps(payload, ensure_ascii=False, sort_keys=True))
    else:
        print(
            f"wt close: removed=yes branch_deleted="
            f"{'yes' if payload['branch_deleted'] else 'no'} "
            f"main_refresh={main_refresh} task={task} path={lease['path']}"
        )
        for warning in warnings:
            print(f"warning: {warning}")
    return 1 if branch_delete_failed else 0


# --- doctor ------------------------------------------------------------------


def _doctor_result(
    *,
    projects_count: int,
    active_leases: int,
    issues: list[str],
    errors: list[str],
) -> dict:
    if errors:
        code = 2
    elif issues:
        code = 1
    else:
        code = 0
    detail = (
        f"projects={projects_count} active_leases={active_leases} "
        f"issues={len(issues)} errors={len(errors)}"
    )
    return {
        "code": code,
        "projects": projects_count,
        "active_leases": active_leases,
        "issues": issues,
        "errors": errors,
        "detail": detail,
    }


def _collect_doctor(
    profile_path: Path,
    codync_home: Path,
    *,
    project_filter: str | None = None,
) -> dict:
    issues: list[str] = []
    errors: list[str] = []
    try:
        _profile, validated = _load_profile(profile_path)
    except WtError as error:
        code = 2 if error.code == 2 else 1
        return _doctor_result(
            projects_count=0,
            active_leases=0,
            issues=[] if code == 2 else [error.message],
            errors=[error.message] if code == 2 else [],
        )
    if project_filter is not None:
        try:
            project_filter = _validate_project_arg(project_filter, validated)
        except WtError as error:
            return _doctor_result(
                projects_count=0,
                active_leases=0,
                issues=[],
                errors=[error.message],
            )
    projects = _projects(validated)
    if project_filter is not None:
        projects = {
            name: cfg for name, cfg in projects.items() if name == project_filter
        }
    try:
        ledger = _load_ledger(_ledger_path(codync_home))
    except WtError as error:
        return _doctor_result(
            projects_count=len(projects),
            active_leases=0,
            issues=[],
            errors=[error.message],
        )
    active_leases = [
        lease for lease in ledger["leases"] if lease["status"] in ("open", "closing")
    ]
    if project_filter is not None:
        active_leases = [
            lease for lease in active_leases if lease["project"] == project_filter
        ]
    try:
        root = _resolve_root(validated)
    except WtError as error:
        errors.append(error.message)
        root = None
    now = _now_dt()

    for project in sorted(projects):
        cfg = projects[project]
        try:
            repo = _resolve_project_repo(cfg)
        except WtError as error:
            errors.append(f"repo_invalid: project={project} error={error.message}")
            continue
        project_leases = [
            lease for lease in active_leases if lease["project"] == project
        ]
        if not repo.is_dir():
            errors.append(f"repo_missing: project={project} path={repo}")
            continue
        top = _git(["rev-parse", "--show-toplevel"], cwd=repo)
        if top.returncode != 0 or _norm_path(top.stdout.strip()) != _norm_path(repo):
            errors.append(
                f"repo_not_git_worktree: project={project} path={repo}"
            )
            continue
        default_branch = cfg.get("default_branch", DEFAULT_BRANCH)
        branch_proc = _git(["rev-parse", "--abbrev-ref", "HEAD"], cwd=repo)
        if branch_proc.returncode != 0:
            errors.append(f"main_branch_unknown: project={project}")
        else:
            current_branch = branch_proc.stdout.strip()
            if current_branch != default_branch:
                issues.append(
                    f"main_wrong_branch: project={project} "
                    f"branch={current_branch} expected={default_branch}"
                )
        status = _git(["status", "--porcelain", "--untracked-files=normal"], cwd=repo)
        if status.returncode != 0:
            errors.append(f"main_status_unknown: project={project}")
        elif status.stdout.strip():
            issues.append(f"main_dirty: project={project} path={repo}")
        try:
            entries = _worktree_entries(repo)
        except WtError as error:
            errors.append(f"worktree_list_failed: project={project} {error.message}")
            entries = []
        linked_entries = [
            entry for entry in entries if not _same_path(entry["path"], repo)
        ]
        for entry in linked_entries:
            if entry["prunable"]:
                issues.append(
                    f"prunable_worktree: project={project} path={entry['path']}"
                )
            matched = None
            for lease in project_leases:
                if _same_path(lease["path"], entry["path"]):
                    matched = lease
                    break
            if matched is None:
                issues.append(
                    f"wild_worktree: project={project} path={entry['path']}"
                )
                continue
            if matched["mode"] == "dev":
                expected_ref = f"refs/heads/{matched['branch']}"
                if entry["branch"] != expected_ref:
                    issues.append(
                        f"worktree_branch_mismatch: project={project} "
                        f"path={entry['path']} expected={matched['branch']} "
                        f"actual={entry['branch'] or 'detached'}"
                    )
            else:
                if entry["branch"] is not None or not entry["detached"]:
                    issues.append(
                        f"worktree_branch_mismatch: project={project} "
                        f"path={entry['path']} expected=detached "
                        f"actual={entry['branch'] or 'branch'}"
                    )
            if matched["status"] == "open":
                zombie_hours = cfg.get("zombie_hours", DEFAULT_ZOMBIE_HOURS)
                age_hours = (
                    now - _parse_ts(matched["created_at"])
                ).total_seconds() / 3600.0
                if age_hours > zombie_hours:
                    path = Path(matched["path"])
                    clean = False
                    merged = False
                    if path.is_dir():
                        st = _git(
                            ["status", "--porcelain", "--untracked-files=normal"],
                            cwd=path,
                        )
                        if st.returncode == 0:
                            clean = not st.stdout.strip()
                        merged = _lease_merge_state(repo, cfg, matched) in (
                            "merged",
                            "unmodified",
                        )
                    if clean and merged:
                        issues.append(
                            f"zombie_worktree: project={project} "
                            f"task={matched['task']} path={matched['path']} "
                            f"age_hours={round(age_hours, 2)}"
                        )
        for lease in project_leases:
            path_valid = True
            if root is None:
                path_valid = False
            else:
                expected = _lease_path(root, project, lease["bot"], lease["task"])
                if _norm_path(lease["path"]) != _norm_path(expected):
                    path_valid = False
                if not path_is_within(lease["path"], root):
                    path_valid = False
                if _same_path(lease["path"], repo) or path_is_within(lease["path"], repo):
                    path_valid = False
            if not _same_path(lease["repo"], repo):
                path_valid = False
            if not path_valid:
                errors.append(
                    f"lease_path_invalid: project={project} "
                    f"task={lease['task']} path={lease['path']}"
                )
            else:
                entry = _match_entry(entries, lease["path"])
                if entry is None or not Path(lease["path"]).is_dir():
                    issues.append(
                        f"lease_missing_worktree: project={project} "
                        f"task={lease['task']} path={lease['path']}"
                    )
            if lease["status"] == "closing":
                issues.append(
                    f"lease_closing_incomplete: project={project} "
                    f"task={lease['task']} path={lease['path']}"
                )
    for lease in active_leases:
        if lease["project"] not in projects:
            errors.append(
                f"lease_path_invalid: project={lease['project']} "
                f"task={lease['task']} path={lease['path']} reason=unknown_project"
            )
    return _doctor_result(
        projects_count=len(projects),
        active_leases=len(active_leases),
        issues=issues,
        errors=errors,
    )


def doctor_for_profile(profile_path, codync_home) -> tuple[int, str]:
    """Read-only worktree doctor summary for core doctor integration."""
    try:
        result = _collect_doctor(Path(profile_path), Path(codync_home))
    except WtError as error:
        code = 2 if error.code == 2 else 1
        if code == 2:
            detail = "projects=0 active_leases=0 issues=0 errors=1"
        else:
            detail = "projects=0 active_leases=0 issues=1 errors=0"
        return code, detail
    return result["code"], result["detail"]


def command_doctor(args) -> int:
    home = _resolve_home(getattr(args, "codync_home", None))
    profile_path = _profile_path(args, home)
    result = _collect_doctor(
        profile_path, home, project_filter=getattr(args, "project", None)
    )
    if getattr(args, "json", False):
        payload = {
            "code": result["code"],
            "projects": result["projects"],
            "active_leases": result["active_leases"],
            "issues": result["issues"],
            "errors": result["errors"],
            "detail": result["detail"],
            "status": "ok"
            if result["code"] == 0
            else ("issues" if result["code"] == 1 else "errors"),
        }
        print(json.dumps(payload, ensure_ascii=False, sort_keys=True))
    else:
        print("wt doctor:")
        for error in result["errors"]:
            print(f"  [error] {error}")
        for issue in result["issues"]:
            print(f"  [issue] {issue}")
        if result["code"] == 0:
            print(f"  [ok] {result['detail']}")
        label = (
            "ok"
            if result["code"] == 0
            else ("issues" if result["code"] == 1 else "errors")
        )
        print(f"wt doctor: {label} ({result['detail']})")
    return result["code"]


# --- gc ----------------------------------------------------------------------


def _gc_ineligible_reason(lease: dict, validated: dict, now: datetime) -> str | None:
    if lease["status"] != "open":
        return "not_open"
    project = lease["project"]
    cfg = _projects(validated).get(project)
    if cfg is None:
        return "unknown_project"
    try:
        root = _resolve_root(validated)
        repo = _resolve_project_repo(cfg)
    except WtError as error:
        if error.code == 2:
            raise
        return "repo_invalid"
    if not _same_path(lease["repo"], repo):
        return "repo_mismatch"
    expected = _lease_path(root, project, lease["bot"], lease["task"])
    if _norm_path(lease["path"]) != _norm_path(expected):
        return "invalid_lease_path"
    if not path_is_within(lease["path"], root):
        return "invalid_lease_path"
    if _same_path(lease["path"], repo) or path_is_within(lease["path"], repo):
        return "invalid_lease_path"
    if not repo.is_dir():
        return "repo_missing"
    top = _git(["rev-parse", "--show-toplevel"], cwd=repo)
    if top.returncode != 0 or _norm_path(top.stdout.strip()) != _norm_path(repo):
        return "repo_not_git_worktree"
    try:
        entries = _worktree_entries(repo)
    except WtError as error:
        if error.code == 2:
            raise
        return "worktree_list_failed"
    entry = _match_entry(entries, lease["path"])
    path = Path(lease["path"])
    if entry is None or _same_path(entry["path"], repo) or not path.is_dir():
        return "worktree_missing"
    status = _git(["status", "--porcelain", "--untracked-files=normal"], cwd=path)
    if status.returncode != 0:
        return "status_failed"
    if status.stdout.strip():
        return "dirty"
    default_branch = cfg.get("default_branch", DEFAULT_BRANCH)
    default_sha = _rev_parse(repo, f"refs/heads/{default_branch}")
    if default_sha is None:
        return "default_branch_missing"
    head = entry["head"]
    if not head:
        head_proc = _git(["rev-parse", "HEAD"], cwd=path)
        if head_proc.returncode != 0:
            return "head_unknown"
        head = head_proc.stdout.strip()
    try:
        if not _is_ancestor(repo, head, default_sha):
            return "unmerged"
    except WtError as error:
        if error.code == 2:
            raise
        return "ancestry_failed"
    if lease["mode"] == "dev":
        if entry["branch"] != f"refs/heads/{lease['branch']}":
            return "branch_mismatch"
    else:
        if entry["branch"] is not None or not entry["detached"]:
            return "branch_mismatch"
    retention = cfg.get("retention_hours", DEFAULT_RETENTION_HOURS)
    age_seconds = (now - _parse_ts(lease["created_at"])).total_seconds()
    if age_seconds < retention * 3600:
        return "too_new"
    return None


def _gc_candidate_item(lease: dict, now: datetime) -> dict:
    age_hours = max(0.0, (now - _parse_ts(lease["created_at"])).total_seconds() / 3600.0)
    return {
        "project": lease["project"],
        "bot": lease["bot"],
        "task": lease["task"],
        "mode": lease["mode"],
        "path": lease["path"],
        "branch": lease["branch"],
        "status": lease["status"],
        "created_at": lease["created_at"],
        "age_hours": round(age_hours, 2),
    }


def _gc_scan(ledger: dict, validated: dict, now: datetime) -> tuple[list[dict], list[dict]]:
    candidates: list[dict] = []
    skipped: list[dict] = []
    for lease in ledger["leases"]:
        if lease["status"] != "open":
            continue
        reason = _gc_ineligible_reason(lease, validated, now)
        if reason is None:
            candidates.append(lease)
        else:
            skipped.append(
                {
                    "project": lease["project"],
                    "task": lease["task"],
                    "path": lease["path"],
                    "reason": reason,
                }
            )
    return candidates, skipped


def command_gc(args) -> int:
    dry_run = bool(getattr(args, "dry_run", False))
    apply = bool(getattr(args, "apply", False))
    if dry_run and apply:
        raise WtError(1, "--dry-run and --apply are mutually exclusive")
    home = _resolve_home(getattr(args, "codync_home", None))
    profile_path = _profile_path(args, home)
    _profile, validated = _load_profile(profile_path)
    ledger_path = _ledger_path(home)
    lock_path = _lock_path(home)
    failures: list[dict] = []
    warnings: list[str] = []
    applied: list[dict] = []
    skipped: list[dict] = []
    if apply:
        try:
            with file_lock(
                lock_path,
                timeout=LOCK_TIMEOUT,
                name="worktree ledger",
                mode=0o600,
            ):
                ledger = _load_ledger(ledger_path)
                candidates, skipped = _gc_scan(ledger, validated, _now_dt())
                candidate_items = [
                    _gc_candidate_item(lease, _now_dt()) for lease in candidates
                ]
                for lease in list(candidates):
                    now = _now_dt()
                    reason = _gc_ineligible_reason(lease, validated, now)
                    if reason is not None:
                        skipped.append(
                            {
                                "project": lease["project"],
                                "task": lease["task"],
                                "path": lease["path"],
                                "reason": reason,
                            }
                        )
                        continue
                    cfg = _projects(validated)[lease["project"]]
                    repo = _resolve_project_repo(cfg)
                    lease["status"] = "closing"
                    lease["closing_at"] = _now_utc()
                    try:
                        _save_ledger(ledger_path, ledger)
                    except BaseException:
                        lease["status"] = "open"
                        lease["closing_at"] = None
                        raise
                    remove_exception = None
                    try:
                        removed = _git(
                            ["worktree", "remove", lease["path"]], cwd=repo
                        )
                    except WtError as error:
                        removed = None
                        remove_exception = error
                    remove_error = None
                    if remove_exception is not None:
                        remove_error = (
                            f"git worktree remove failed: {remove_exception.message}"
                        )
                    elif removed.returncode != 0:
                        remove_error = (
                            f"git worktree remove failed: {_detail(removed)}"
                        )
                    if remove_error is not None:
                        lease["status"] = "open"
                        lease["closing_at"] = None
                        _save_ledger(ledger_path, ledger)
                        failures.append(
                            {
                                "project": lease["project"],
                                "task": lease["task"],
                                "path": lease["path"],
                                "error": remove_error,
                            }
                        )
                        continue
                    try:
                        pruned = _git(["worktree", "prune"], cwd=repo)
                        if pruned.returncode != 0:
                            warnings.append(
                                f"git worktree prune failed: {_detail(pruned)}"
                            )
                    except WtError as error:
                        warnings.append(f"git worktree prune failed: {error.message}")
                    lease["status"] = "closed"
                    lease["close_reason"] = "gc"
                    lease["closed_at"] = _now_utc()
                    lease["branch_deleted"] = False
                    _save_ledger(ledger_path, ledger)
                    applied.append(_gc_candidate_item(lease, now))
        except StorageLockTimeout as error:
            raise WtError(2, f"cannot acquire worktree ledger lock: {error}") from error
        payload = {
            "dry_run": False,
            "candidates": candidate_items,
            "applied": applied,
            "failures": failures,
            "warnings": warnings,
            "skipped": skipped,
        }
        exit_code = 1 if failures else 0
    else:
        ledger = _load_ledger(ledger_path)
        now = _now_dt()
        candidates, skipped = _gc_scan(ledger, validated, now)
        candidate_items = [_gc_candidate_item(lease, now) for lease in candidates]
        payload = {
            "dry_run": True,
            "candidates": candidate_items,
            "applied": [],
            "failures": [],
            "warnings": [],
            "skipped": skipped,
        }
        exit_code = 0
    if getattr(args, "json", False):
        print(json.dumps(payload, ensure_ascii=False, sort_keys=True))
    else:
        mode_label = "apply" if apply else "dry-run"
        print(f"wt gc ({mode_label}): candidates={len(payload['candidates'])}")
        for item in payload["candidates"]:
            print(
                f"  candidate: {item['project']}/{item['bot']}/{item['task']} "
                f"path={item['path']} age_hours={item['age_hours']}"
            )
        for item in payload["applied"]:
            print(
                f"  removed: {item['project']}/{item['bot']}/{item['task']} "
                f"path={item['path']}"
            )
        for item in payload["failures"]:
            print(
                f"  failure: {item['project']}/{item['task']} "
                f"path={item['path']} error={item['error']}"
            )
        for warning in payload["warnings"]:
            print(f"  warning: {warning}")
    return exit_code


# --- Claude workspace delegate hooks -----------------------------------------

CLAUDE_HOOK_EVENTS = ("PreToolUse", "PostToolUse", "Stop")
CLAUDE_HOOK_MATCHERS = {
    "PreToolUse": "Bash|Write|Edit|MultiEdit|NotebookEdit",
    "PostToolUse": "Write|Edit|MultiEdit|NotebookEdit",
}
CLAUDE_SETTINGS_REL = ".claude/settings.local.json"


def _thin_claude_hook_command(event: str) -> str:
    return (
        "am hook-dispatch --host claude --event "
        f"{event} --auto-resolve-repo"
    )


def _is_thin_delegate_handler(handler, event: str) -> bool:
    if not isinstance(handler, dict):
        return False
    command = handler.get("command")
    if not isinstance(command, str):
        return False
    tokens = command.split()
    if not tokens or tokens[0] not in ("am", "am.exe"):
        return False
    required = (
        "hook-dispatch",
        "--host",
        "claude",
        "--event",
        event,
        "--auto-resolve-repo",
    )
    return all(token in tokens for token in required)


def _strip_thin_delegate_entries(entries, event: str) -> list:
    if not isinstance(entries, list):
        return []
    kept = []
    for entry in entries:
        if isinstance(entry, dict) and isinstance(entry.get("hooks"), list):
            remaining = [
                handler
                for handler in entry["hooks"]
                if not _is_thin_delegate_handler(handler, event)
            ]
            if remaining:
                updated = dict(entry)
                updated["hooks"] = remaining
                kept.append(updated)
            continue
        if _is_thin_delegate_handler(entry, event):
            continue
        kept.append(entry)
    return kept


def _validate_claude_settings_file(path: Path) -> dict:
    if path.is_symlink():
        raise WtError(1, f"refusing symlinked Claude settings file: {path}")
    if path.exists():
        if not path.is_file():
            raise WtError(1, f"Claude settings path is not a regular file: {path}")
        try:
            data = json.loads(path.read_text(encoding="utf-8-sig"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError) as error:
            raise WtError(1, f"invalid JSON in {path}: {error}") from error
        if not isinstance(data, dict):
            raise WtError(1, f"{path} must contain a JSON object")
        hooks_obj = data.get("hooks")
        if hooks_obj is not None and not isinstance(hooks_obj, dict):
            raise WtError(1, f"{path}: 'hooks' must be a JSON object")
        return data
    return {}


def _claude_delegate_status(path: Path) -> dict:
    data = _validate_claude_settings_file(path)
    hooks_obj = data.get("hooks") if isinstance(data.get("hooks"), dict) else {}
    events = {}
    for event in CLAUDE_HOOK_EVENTS:
        entries = hooks_obj.get(event)
        found = False
        if isinstance(entries, list):
            for entry in entries:
                if isinstance(entry, dict) and isinstance(entry.get("hooks"), list):
                    if any(
                        _is_thin_delegate_handler(handler, event)
                        for handler in entry["hooks"]
                    ):
                        found = True
                        break
                elif _is_thin_delegate_handler(entry, event):
                    found = True
                    break
        events[event] = found
    installed = all(events.values())
    return {
        "exists": path.is_file(),
        "installed": installed,
        "events": events,
        "missing_events": [e for e in CLAUDE_HOOK_EVENTS if not events[e]],
    }


def _resolve_am_bin_dir(args) -> tuple[Path | None, str | None]:
    explicit = getattr(args, "am_bin", None)
    if explicit:
        raw = os.path.expanduser(str(explicit))
        candidate = Path(raw)
        if not candidate.is_file() or not os.access(candidate, os.X_OK):
            raise WtError(2, f"am executable not found or not executable: {raw}")
        return candidate.resolve().parent, None
    found = shutil.which("am")
    if not found:
        return None, "am executable not found on PATH; settings.local.json PATH pin skipped"
    try:
        return Path(os.path.realpath(found)).parent, None
    except OSError:
        return Path(found).resolve().parent, None


def _install_claude_delegate_settings(
    path: Path, am_bin_dir: Path | None = None
) -> tuple[str, dict]:
    data = _validate_claude_settings_file(path)
    existed = path.is_file()
    hooks_obj = data.get("hooks")
    if not isinstance(hooks_obj, dict):
        hooks_obj = {}
    changed = not existed
    if am_bin_dir is not None:
        env_obj = data.get("env")
        if env_obj is None:
            env_obj = {}
        if not isinstance(env_obj, dict):
            raise WtError(1, f"{path}: 'env' must be a JSON object")
        cur_path = env_obj.get("PATH")
        cur_parts = (
            [part for part in cur_path.split(os.pathsep) if part]
            if isinstance(cur_path, str)
            else []
        )
        norm_am_bin = os.path.normcase(os.path.realpath(str(am_bin_dir)))
        if not cur_parts:
            seed_raw = os.environ.get("PATH") or os.defpath
            seed_parts = [part for part in seed_raw.split(os.pathsep) if part]
            deduped = [
                part
                for part in seed_parts
                if os.path.normcase(os.path.realpath(part)) != norm_am_bin
            ]
            env_obj["PATH"] = os.pathsep.join([str(am_bin_dir), *deduped])
            data["env"] = env_obj
            changed = True
        else:
            norm_parts = {
                os.path.normcase(os.path.realpath(part)) for part in cur_parts
            }
            if norm_am_bin not in norm_parts:
                env_obj["PATH"] = os.pathsep.join([str(am_bin_dir), *cur_parts])
                data["env"] = env_obj
                changed = True
    for event in CLAUDE_HOOK_EVENTS:
        kept = _strip_thin_delegate_entries(hooks_obj.get(event), event)
        entry = {
            "hooks": [
                {
                    "type": "command",
                    "command": _thin_claude_hook_command(event),
                }
            ]
        }
        if event in CLAUDE_HOOK_MATCHERS:
            entry["matcher"] = CLAUDE_HOOK_MATCHERS[event]
        before = json.dumps(hooks_obj.get(event), sort_keys=True)
        kept.append(entry)
        after = json.dumps(kept, sort_keys=True)
        if before != after:
            changed = True
        hooks_obj[event] = kept
    data["hooks"] = hooks_obj
    if changed:
        path.parent.mkdir(parents=True, exist_ok=True)
        payload = json.dumps(data, indent=2, ensure_ascii=False) + "\n"
        atomic_write_bytes(path, payload.encode("utf-8"), mode=0o600)
        status = "updated" if existed else "created"
    else:
        status = "unchanged"
    return status, _claude_delegate_status(path)


def _read_manifest_targets(profile_path: Path, manifests_dir: str | None) -> list[tuple[str, str]]:
    directory = (
        Path(manifests_dir)
        if manifests_dir
        else profile_path.parent / "manifests"
    )
    if not directory.is_dir():
        raise WtError(2, f"manifests directory not found: {directory}")
    targets: list[tuple[str, str]] = []
    for path in sorted(directory.glob("*.json")):
        try:
            data = json.loads(path.read_text(encoding="utf-8-sig"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError) as error:
            raise WtError(2, f"manifest {path.name} is unreadable or invalid: {error}") from error
        if not isinstance(data, dict):
            raise WtError(2, f"manifest {path.name} must be a JSON object")
        deploy = data.get("deploy")
        target = deploy.get("target") if isinstance(deploy, dict) else None
        if not isinstance(target, str) or not target.strip():
            raise WtError(2, f"manifest {path.name} has no deploy.target")
        targets.append((target.strip(), path.name))
    if not targets:
        raise WtError(2, f"no manifest JSON files in {directory}")
    return targets


def _lookup_hook_bot(home: Path, target: str) -> tuple[str | None, Path | None]:
    bot_id, cwd = core_host.lookup_bot_cwd(home, target)
    if bot_id is not None:
        return bot_id, cwd
    try:
        rows = core_host.load_bot_rows(home / "codync.db")
    except (core_host.HostError, OSError):
        return None, None
    usable = [
        row
        for row in rows
        if row["id"]
        and not row["id"].startswith("groupchat-")
        and not (
            row["deleted"]
            or row["malformed"]
            or row["config"].get("kind") == "group"
            or row["config"].get("hidden")
        )
    ]
    wanted = target.strip().lower()
    matches = [row for row in usable if row["id"].lower() == wanted]
    if not matches:
        matches = [
            row
            for row in usable
            if isinstance(row["config"].get("name"), str)
            and row["config"]["name"].lower() == wanted
        ]
    if not matches:
        for row in usable:
            name = row["config"].get("name")
            if isinstance(name, str) and wanted in name.lower().split():
                matches.append(row)
    if len(matches) != 1:
        return None, None
    row = matches[0]
    raw_cwd = row["config"].get("cwd")
    if isinstance(raw_cwd, str) and raw_cwd.strip():
        return row["id"], Path(raw_cwd)
    return row["id"], None


def _resolve_hook_targets(args, profile_path: Path, home: Path) -> list[dict]:
    if getattr(args, "all", False):
        targets = _read_manifest_targets(
            profile_path, getattr(args, "manifests_dir", None)
        )
    else:
        targets = [(target, None) for target in (getattr(args, "bot", None) or [])]
    if not targets:
        raise WtError(1, "wt hook: specify --bot TARGET (repeatable) or --all")
    resolved: list[dict] = []
    for target, manifest_name in targets:
        bot_id, cwd = _lookup_hook_bot(home, target)
        item = {
            "target": target,
            "manifest": manifest_name,
            "bot_id": bot_id,
            "workspace": None,
            "path": None,
        }
        if bot_id is None:
            item["error"] = f"cannot resolve Codync bot for target: {target}"
            resolved.append(item)
            continue
        workspace = cwd if cwd is not None else home / "bots" / bot_id / "workspace"
        if not workspace.is_dir():
            item["error"] = f"bot workspace directory not found: {workspace}"
            resolved.append(item)
            continue
        item["workspace"] = str(workspace)
        item["path"] = str(workspace / CLAUDE_SETTINGS_REL)
        resolved.append(item)
    return resolved


def command_hook(args) -> int:
    home = _resolve_home(getattr(args, "codync_home", None))
    profile_path = _profile_path(args, home)
    _load_profile(profile_path)
    action = getattr(args, "hook_action", None)
    targets = _resolve_hook_targets(args, profile_path, home)
    am_bin_dir = None
    warnings: list[str] = []
    if action == "install":
        am_bin_dir, am_warning = _resolve_am_bin_dir(args)
        if am_warning:
            warnings.append(am_warning)
    results = []
    exit_code = 0
    for item in targets:
        if item.get("error"):
            results.append(item)
            exit_code = max(exit_code, 2)
            continue
        path = Path(item["path"])
        try:
            if action == "install":
                status, detail = _install_claude_delegate_settings(path, am_bin_dir)
                item.update(detail)
                item["status"] = status
            else:
                detail = _claude_delegate_status(path)
                item.update(detail)
                item["status"] = "installed" if detail["installed"] else "missing"
                if not detail["installed"]:
                    exit_code = max(exit_code, 1)
        except WtError as error:
            item["error"] = error.message
            item["status"] = "error"
            exit_code = max(exit_code, error.code)
        results.append(item)
    payload = {"action": action, "bots": results, "warnings": warnings}
    if getattr(args, "json", False):
        print(json.dumps(payload, ensure_ascii=False, sort_keys=True))
    else:
        for item in results:
            if item.get("error"):
                print(
                    f"wt hook {action}: target={item['target']} "
                    f"status=error error={item['error']}"
                )
            else:
                print(
                    f"wt hook {action}: target={item['target']} "
                    f"bot_id={item['bot_id']} status={item['status']} "
                    f"path={item['path']}"
                )
    return exit_code


# --- CLI ---------------------------------------------------------------------


def _add_common(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--profile",
        help="team_profile.json path (default: $CODYNC_HOME/diy/team_profile.json)",
    )
    parser.add_argument(
        "--codync-home",
        help="Codync home directory (default: CODYNC_HOME or ~/.codync)",
    )
    parser.add_argument(
        "--json", action="store_true", help="emit machine-readable JSON output"
    )


def _add_commands(sub) -> None:
    open_parser = sub.add_parser(
        "open", help="create a leased worktree for a bot and task"
    )
    open_parser.add_argument("--project", required=True, help="project slug from profile")
    open_parser.add_argument("--bot", required=True, help="bot key from profile")
    open_parser.add_argument("--task", required=True, help="task identifier")
    open_parser.add_argument(
        "--mode",
        choices=("dev", "verify"),
        default="dev",
        help="dev creates branch wt/<bot>/<task>; verify creates detached HEAD (default dev)",
    )
    open_parser.add_argument(
        "--base", help="base ref (default: project default_branch)"
    )
    open_parser.add_argument(
        "--ref",
        help="verify mode only: exact commit SHA or ref to detach at (skips fetch)",
    )
    open_parser.add_argument(
        "--no-fetch", action="store_true", help="skip git fetch before resolving base"
    )
    _add_common(open_parser)

    list_parser = sub.add_parser(
        "list", help="list active leases (read-only)"
    )
    list_parser.add_argument(
        "--all", action="store_true", help="include closed leases"
    )
    list_parser.add_argument("--project", help="optional project slug filter")
    _add_common(list_parser)

    close_parser = sub.add_parser(
        "close", help="remove a worktree and close its lease"
    )
    close_parser.add_argument("--task", required=True, help="task identifier")
    close_parser.add_argument("--project", help="optional project slug filter")
    close_parser.add_argument("--bot", help="optional bot key filter")
    close_parser.add_argument(
        "--abort",
        action="store_true",
        help="abort the lease even when unmerged; dirty worktrees require --force",
    )
    close_parser.add_argument(
        "--force",
        action="store_true",
        help="with --abort, force-remove a dirty worktree",
    )
    close_parser.add_argument(
        "--delete-branch",
        action="store_true",
        help="delete the dev branch after removing the worktree",
    )
    _add_common(close_parser)

    doctor_parser = sub.add_parser(
        "doctor", help="read-only worktree and lease diagnostics"
    )
    doctor_parser.add_argument("--project", help="optional project slug filter")
    _add_common(doctor_parser)

    gc_parser = sub.add_parser(
        "gc", help="reclaim old clean merged worktrees (dry-run by default)"
    )
    gc_parser.add_argument(
        "--dry-run",
        action="store_true",
        help="list eligible candidates without modifying anything (default)",
    )
    gc_parser.add_argument(
        "--apply", action="store_true", help="remove eligible worktrees"
    )
    _add_common(gc_parser)

    hook_parser = sub.add_parser(
        "hook",
        help="install or check the thin Claude workspace delegate hook for Codync bots",
    )
    hook_sub = hook_parser.add_subparsers(dest="hook_action", required=True)
    for action, help_text in (
        ("install", "install/refresh the thin delegate hook in bot workspaces"),
        ("status", "read-only check of thin delegate hook installation"),
    ):
        item = hook_sub.add_parser(action, help=help_text)
        selector = item.add_mutually_exclusive_group(required=True)
        selector.add_argument(
            "--bot",
            action="append",
            help="Codync bot id/name/profile key (repeatable)",
        )
        selector.add_argument(
            "--all",
            action="store_true",
            help="resolve all bots from deployment manifests",
        )
        item.add_argument(
            "--manifests-dir",
            help="manifest directory for --all (default: <profile dir>/manifests)",
        )
        item.add_argument(
            "--am-bin",
            help="am executable to pin on PATH (default: resolve 'am' from PATH)",
        )
        _add_common(item)


def add_wt_parser(subparsers) -> None:
    wt_parser = subparsers.add_parser(
        "wt", help="manage per-bot git worktrees and leases"
    )
    wt_sub = wt_parser.add_subparsers(dest="wt_command", required=True)
    _add_commands(wt_sub)


HANDLERS = {
    "open": command_open,
    "list": command_list,
    "close": command_close,
    "doctor": command_doctor,
    "gc": command_gc,
    "hook": command_hook,
}


def dispatch(args) -> int:
    command = getattr(args, "wt_command", None)
    handler = HANDLERS.get(command)
    if handler is None:
        print("codync-diy wt: error: missing or unknown subcommand", file=sys.stderr)
        return 2
    try:
        return handler(args)
    except WtError as error:
        print(f"codync-diy wt: error: {error.message}", file=sys.stderr)
        return error.code
    except StoragePathError as error:
        print(f"codync-diy wt: error: {error}", file=sys.stderr)
        return 2
    except StorageLockTimeout as error:
        print(f"codync-diy wt: error: {error}", file=sys.stderr)
        return 2
    except KeyboardInterrupt:
        return 2


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="wt_manage.py",
        description="Manage deterministic per-bot git worktrees and leases.",
    )
    sub = parser.add_subparsers(dest="wt_command", required=True)
    _add_commands(sub)
    return parser


def main(argv=None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    return dispatch(args)


if __name__ == "__main__":
    sys.exit(main())
