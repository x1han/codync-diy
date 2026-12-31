#!/usr/bin/env python3
"""comm.manage: zero-forwarding PreToolUse communication interceptor (stdlib only).

The interceptor never sends or forwards messages.  It runs as a Claude Code
PreToolUse hook for the native Codync chat tools and returns exit 2 with a
deterministic reason that Claude Code feeds back to the bot.

Commands:
  hook run        read a PreToolUse JSON payload from stdin, allow (exit 0) or
                  block (exit 2 with stderr explaining the required rewrite)
  hook install    add/refresh the comm.manage PreToolUse entry in each bot's
                  <workspace>/.claude/settings.local.json (preserving other
                  hooks and writing a 0600 backup before modifying)
  hook uninstall  remove only comm.manage PreToolUse entries (preserving other
                  hooks/config; idempotent; backup before modifying)
  hook status     read-only check that the comm.manage hook is installed and
                  its script/profile/manifests/home arguments are valid

Exit codes: 0 allowed / ok, 1 deterministic install/status error or missing/
invalid hook install, 2 blocked communication or undecidable runtime/state
error (fail closed).
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import re
import shlex
import sys
import time
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from core import host as core_host  # noqa: E402
from core.profile import (  # noqa: E402
    ProfileValidationError,
    load_team_profile,
)
from core.storage import (  # noqa: E402
    StorageLockTimeout,
    StoragePathError,
    atomic_exclusive_backup,
    atomic_write_bytes,
    file_lock,
    resolve_path_checked,
)

VERSION = "0.2.0"

SEND_MESSAGE_TOOL = "mcp__chat__send_message"
ADD_TASK_TOOL = "mcp__chat__add_task"
GUARDED_TOOLS = (SEND_MESSAGE_TOOL, ADD_TASK_TOOL)
HOOK_MATCHER = "|".join(GUARDED_TOOLS)
CLAUDE_SETTINGS_REL = ".claude/settings.local.json"

MAX_MESSAGE_CHARS = 500
MAX_MESSAGE_BYTES = 1600
MAX_SUMMARY_CHARS = 400
FALLBACK_MARKER = "[file-fallback]"
MAX_TITLE_CHARS = 300
MAX_BRIEF_CHARS = 50000
MAX_FOLDER_CHARS = 1000

DEFAULT_COOLDOWN_SECONDS = 0.0
DEFAULT_DEDUPE_WINDOW_SECONDS = 60.0
DEFAULT_RATE_WINDOW_SECONDS = 60.0
DEFAULT_MAX_CALLS_PER_WINDOW = 12
GUARD_SECONDS_MAX = 86400.0
GUARD_MAX_CALLS_MAX = 10000
STATE_RETENTION_SECONDS = 3600.0
LOCK_TIMEOUT = 5.0
STATE_SCHEMA = "comm.manage/guard-state/v1"

SHA256_RE = re.compile(r"(?<![0-9a-fA-F])[0-9a-fA-F]{64}(?![0-9a-fA-F])")
SHA_ANCHOR_RE = re.compile(r"(?<![0-9a-fA-F])(?:[0-9a-fA-F]{40}|[0-9a-fA-F]{64})(?![0-9a-fA-F])")
ABS_PATH_RE = re.compile(r"(?<![A-Za-z0-9_./~:-])/(?:[^\s`\"'<>]+)")
PATH_TRAILING = ".,;:!?)]}>\"'`，。；：、）】》"
ESCALATION_MARKER_RE = re.compile(
    r"(?i)\b(?:ESCALATE|BLOCKED_FOR_HUMAN|HANDOFF|CROSS_GROUP_CONFLICT|"
    r"CROSS_COMPANY_CONFLICT|IRREVERSIBLE)\b"
)
_TASK_KEY_CORE = r"task[-_ ]?id"
_TASK_KEY_PATTERN = (
    rf"""(?:["']{_TASK_KEY_CORE}["']|(?<![A-Za-z0-9_]){_TASK_KEY_CORE}(?![A-Za-z0-9_]))"""
)
GOAL_KEY_CORE = r"goal"
_GOAL_KEY_PATTERN = (
    rf"""(?:["']{GOAL_KEY_CORE}["']|(?<![A-Za-z0-9_]){GOAL_KEY_CORE}(?![A-Za-z0-9_]))"""
)
TASK_ID_KEY_RE = re.compile(rf"""(?ix){_TASK_KEY_PATTERN}\s*[:=]""")
DOUBLE_QUOTED_TASK_KEY_RE = re.compile(rf"""(?ix)"{_TASK_KEY_CORE}"\s*:""")
TASK_ID_VALUE_RE = re.compile(
    rf"""(?ix){_TASK_KEY_PATTERN}\s*[:=]\s*([^\s;,|]+)"""
)
GOAL_VALUE_RE = re.compile(rf"""(?ix){_GOAL_KEY_PATTERN}\s*[:=]\s*([^\n;|]+)""")
TASK_ID_PLACEHOLDERS = frozenset(
    {"", "-", "?", "tbd", "todo", "none", "null", "n/a", "task_id"}
)
CONTROL_WS_RE = re.compile(r"[\x00-\x1f\x7f\s]+")


class CommError(Exception):
    """Controlled configuration or operational error with an explicit exit code."""

    def __init__(self, code: int, message: str):
        super().__init__(message)
        self.code = code
        self.message = message


class Blocked(Exception):
    """A communication call rejected by one of the four hard rules."""

    def __init__(self, rule: str, message: str):
        super().__init__(message)
        self.rule = rule
        self.message = message


# --- shared helpers ----------------------------------------------------------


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


def _manifests_dir(args, profile_path: Path) -> Path:
    explicit = getattr(args, "manifests_dir", None)
    if explicit:
        return Path(explicit)
    return profile_path.parent / "manifests"


def _has_control(value: str) -> bool:
    return any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in value)


def _meaningful(value: str) -> bool:
    return bool(re.search(r"[^\W_]", value, re.UNICODE))


def _single_line(text: str) -> str:
    return CONTROL_WS_RE.sub(" ", str(text)).strip()


def _has_escalation_marker(text: str) -> bool:
    return bool(ESCALATION_MARKER_RE.search(text))


def _load_manifests(directory: Path) -> list[dict]:
    if not directory.is_dir():
        raise CommError(2, f"manifests directory not found: {directory}")
    manifests: list[dict] = []
    seen_ids: set[str] = set()
    seen_targets: set[str] = set()
    for path in sorted(directory.glob("*.json")):
        try:
            data = json.loads(path.read_text(encoding="utf-8-sig"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError) as error:
            raise CommError(2, f"manifest {path.name} is unreadable or invalid: {error}") from error
        if not isinstance(data, dict):
            raise CommError(2, f"manifest {path.name} must be a JSON object")
        manifest_id = data.get("id")
        deploy = data.get("deploy")
        target = deploy.get("target") if isinstance(deploy, dict) else None
        if not isinstance(manifest_id, str) or not manifest_id.strip():
            raise CommError(2, f"manifest {path.name} has no id")
        if not isinstance(target, str) or not target.strip():
            raise CommError(2, f"manifest {path.name} has no deploy.target")
        manifest_id = manifest_id.strip()
        target = target.strip()
        if manifest_id in seen_ids:
            raise CommError(2, f"duplicate manifest id: {manifest_id}")
        if target in seen_targets:
            raise CommError(2, f"duplicate manifest deploy.target: {target}")
        seen_ids.add(manifest_id)
        seen_targets.add(target)
        manifests.append({"id": manifest_id, "target": target, "path": path})
    if not manifests:
        raise CommError(2, f"no manifest JSON files in {directory}")
    return manifests


def _known_identities(raw: dict, runtime: dict) -> set[str]:
    known: set[str] = set()
    members = raw.get("members")
    if isinstance(members, dict):
        known.update(members.keys())
    if isinstance(raw.get("admin"), dict):
        known.add("admin")
    if isinstance(raw.get("lead"), dict):
        known.add("lead")
    for key in ("workers", "lenses"):
        mapping = raw.get(key)
        if isinstance(mapping, dict):
            known.update(mapping.keys())
    governance = runtime.get("governance") if isinstance(runtime, dict) else None
    if isinstance(governance, dict):
        if isinstance(governance.get("admin"), str):
            known.add(governance["admin"])
        if isinstance(governance.get("lead"), str):
            known.add(governance["lead"])
    for worker in runtime.get("workers") or []:
        if isinstance(worker, dict) and isinstance(worker.get("id"), str):
            known.add(worker["id"])
    for lens in runtime.get("lenses") or []:
        if isinstance(lens, dict):
            if isinstance(lens.get("id"), str):
                known.add(lens["id"])
            if isinstance(lens.get("bot"), str):
                known.add(lens["bot"])
    return known


def _load_context(profile_path: Path, manifests_dir: Path) -> dict:
    try:
        runtime = load_team_profile(profile_path)
        raw_text = Path(profile_path).read_text(encoding="utf-8")
        raw = json.loads(raw_text)
    except (OSError, UnicodeDecodeError, json.JSONDecodeError, ProfileValidationError) as error:
        raise CommError(2, f"cannot load team profile {profile_path}: {error}") from error
    if not isinstance(runtime, dict) or not isinstance(raw, dict):
        raise CommError(2, f"team profile {profile_path} did not produce an object")
    manifests = _load_manifests(manifests_dir)
    known = _known_identities(raw, runtime)
    for manifest in manifests:
        if manifest["id"] not in known:
            raise CommError(
                2,
                f"manifest {manifest['path'].name}: id {manifest['id']!r} is not a known team profile identity",
            )
    primary = runtime.get("primary_group")
    return {
        "profile_path": Path(profile_path),
        "manifests_dir": Path(manifests_dir),
        "raw_profile": raw,
        "runtime": runtime,
        "manifests": manifests,
        "primary_group": primary if isinstance(primary, str) and primary.strip() else None,
        "known": known,
    }


def _resolve_caller(payload: dict, args, ctx: dict, home: Path) -> str:
    explicit = getattr(args, "bot", None)
    known = ctx["known"]
    if explicit:
        if explicit not in known:
            raise CommError(2, f"unknown bot identity: {explicit}")
        return explicit
    cwd = payload.get("cwd")
    if not isinstance(cwd, str) or not cwd.strip():
        raise CommError(2, "hook payload has no cwd and --bot was not provided")
    try:
        cwd_real = os.path.realpath(cwd)
    except OSError:
        cwd_real = cwd
    for manifest in ctx["manifests"]:
        candidate = home / "bots" / manifest["target"] / "workspace"
        try:
            candidate_real = os.path.realpath(str(candidate))
        except OSError:
            candidate_real = str(candidate)
        if cwd_real == candidate_real:
            if manifest["id"] not in known:
                raise CommError(2, f"manifest id {manifest['id']!r} is not a known profile identity")
            return manifest["id"]
    db_path = home / "codync.db"
    if db_path.is_file():
        try:
            rows = core_host.load_bot_rows(db_path)
        except Exception:
            rows = []
        target_to_id = {m["target"]: m["id"] for m in ctx["manifests"]}
        for row in rows:
            raw_cwd = row["config"].get("cwd")
            if isinstance(raw_cwd, str) and raw_cwd:
                try:
                    row_real = os.path.realpath(raw_cwd)
                except OSError:
                    row_real = raw_cwd
                if row_real == cwd_real and row["id"] in target_to_id:
                    caller = target_to_id[row["id"]]
                    if caller not in known:
                        raise CommError(2, f"manifest id {caller!r} is not a known profile identity")
                    return caller
    raise CommError(2, "cannot resolve caller bot from hook cwd; pass --bot")


# --- rule 1: UTF-8 length gate -----------------------------------------------


def _extract_abs_paths(text: str) -> list[str]:
    paths: list[str] = []
    for match in ABS_PATH_RE.finditer(text):
        token = match.group(0).rstrip(PATH_TRAILING)
        if token and len(token) > 1 and token not in paths:
            paths.append(token)
    return paths


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _strip_handle_tokens(text: str, paths: list[str]) -> str:
    remaining = text.replace(FALLBACK_MARKER, " ")
    for path in sorted(paths, key=len, reverse=True):
        remaining = remaining.replace(path, " ")
    remaining = SHA256_RE.sub(" ", remaining)
    return remaining.strip(" \t\r\n.,;:!?()[]{}<>\"'`，。；：、）】》")


def _check_message_length(text: str) -> None:
    try:
        raw = text.encode("utf-8")
    except UnicodeEncodeError as error:
        raise Blocked("byte_limit", "send_message.text is not valid UTF-8") from error
    chars = len(text)
    nbytes = len(raw)
    over_limit = chars > MAX_MESSAGE_CHARS or nbytes > MAX_MESSAGE_BYTES
    has_marker = FALLBACK_MARKER in text
    if not over_limit and not has_marker:
        return
    reason = (
        f"send_message.text is {chars} chars / {nbytes} UTF-8 bytes; the limit is "
        f"{MAX_MESSAGE_CHARS} chars / {MAX_MESSAGE_BYTES} UTF-8 bytes. Save the full "
        "content to a file, then resend a fallback as: "
        f"'{FALLBACK_MARKER} <summary up to {MAX_SUMMARY_CHARS} chars> | <absolute file path> | "
        "sha256:<64-hex sha256>'. The whole fallback must fit within 500 chars / 1600 UTF-8 bytes."
    )
    if over_limit:
        raise Blocked("byte_limit", reason)
    paths = _extract_abs_paths(text)
    shas = [match.group(0).lower() for match in SHA256_RE.finditer(text)]
    if not paths or not shas:
        raise Blocked(
            "byte_limit",
            reason + " Missing " + ("absolute path" if not paths else "64-hex sha256") + " in the fallback.",
        )
    summary = _strip_handle_tokens(text, paths)
    if not _meaningful(summary):
        raise Blocked(
            "byte_limit",
            reason + " The fallback needs a non-empty summary besides path and sha256.",
        )
    if len(summary) > MAX_SUMMARY_CHARS:
        raise Blocked(
            "byte_limit",
            reason + f" Keep the fallback summary itself at most {MAX_SUMMARY_CHARS} chars.",
        )
    errors: list[str] = []
    matched = False
    for candidate in paths:
        if "\x00" in candidate or _has_control(candidate):
            errors.append(f"{candidate}: path contains control characters")
            continue
        try:
            resolved = resolve_path_checked(candidate, "fallback file")
        except StoragePathError as error:
            errors.append(f"{candidate}: {error}")
            continue
        if not resolved.is_file():
            errors.append(f"{candidate}: not a regular file")
            continue
        try:
            digest = _sha256_file(resolved)
        except OSError as error:
            errors.append(f"{candidate}: unreadable ({error})")
            continue
        if digest in shas:
            matched = True
            break
        errors.append(f"{candidate}: sha256 {digest} does not match any sha256 in the message")
    if not matched:
        raise Blocked(
            "byte_limit",
            reason + " Fallback verification failed: " + "; ".join(errors),
        )


# --- rule 2: MBE role routing and cross-group isolation ----------------------


def _parse_targets(to_value) -> list[str]:
    if isinstance(to_value, str):
        items = [to_value]
    elif isinstance(to_value, list) and to_value:
        items = to_value
    else:
        raise Blocked(
            "invalid_target",
            "send_message.to must be a non-empty string or a non-empty list of strings",
        )
    targets: list[str] = []
    for item in items:
        if not isinstance(item, str) or not item.strip():
            raise Blocked("invalid_target", "send_message.to contains an empty or non-string target")
        targets.append(item.strip())
    return targets


def _check_admin_routing(
    caller: str,
    recipient: str,
    admin,
    lead,
    text: str,
    target_label: str,
) -> None:
    if lead is not None and recipient == admin and caller != admin:
        if not _has_escalation_marker(text):
            raise Blocked(
                "role_routing",
                f"in mbe_with_lead, admin '{admin}' is outside the routine hot path for "
                f"{target_label}; route routine requests to lead '{lead}' or a peer. If "
                "this is an explicit admin exception (cross-company/cross-group conflict, "
                "BLOCKED_FOR_HUMAN/exit 2, irreversible high-risk escalation, "
                "boss-offline HANDOFF), include one explicit marker in the text: "
                "ESCALATE / BLOCKED_FOR_HUMAN / HANDOFF / CROSS_GROUP_CONFLICT / "
                "CROSS_COMPANY_CONFLICT / IRREVERSIBLE.",
            )


def _validate_targets(
    targets: list[str],
    text: str,
    caller: str,
    ctx: dict,
    db_path: Path | None = None,
) -> None:
    by_target = {manifest["target"]: manifest["id"] for manifest in ctx["manifests"]}
    caller_target = next(
        (m["target"] for m in ctx["manifests"] if m["id"] == caller), None
    )
    primary = ctx["primary_group"]
    governance = ctx["runtime"].get("governance") or {}
    admin = governance.get("admin")
    lead = governance.get("lead")
    for target in targets:
        if target == "user":
            continue
        if target.startswith("thread:"):
            thread_ref = target[len("thread:"):].strip()
            if not thread_ref:
                raise Blocked("invalid_target", "thread target requires a non-empty task id")
            owner = None
            if db_path is not None:
                try:
                    owner = core_host.resolve_thread_owner(db_path, thread_ref)
                except Exception:
                    owner = None
            if isinstance(owner, dict) and owner.get("kind") == "group":
                owner_group_id = owner.get("id")
                if not primary or owner_group_id != primary:
                    raise Blocked(
                        "cross_group",
                        f"cross-group send blocked: {target} resolves to group "
                        f"{owner_group_id}, which is not this team's primary group "
                        f"({primary or 'unconfigured'}); only group:<primary_group> is allowed.",
                    )
                continue
            if isinstance(owner, dict) and owner.get("kind") == "bot":
                owner_id = owner.get("id")
                if caller_target is not None and owner_id == caller_target:
                    continue
                if owner_id not in by_target:
                    raise Blocked(
                        "unknown_target",
                        f"recipient {target} is owned by undeclared team bot {owner_id}; "
                        "external and cross-group bot targets are blocked.",
                    )
                recipient = by_target[owner_id]
                _check_admin_routing(
                    caller, recipient, admin, lead, text, f"thread {target}"
                )
                continue
            if _has_escalation_marker(text):
                continue
            raise Blocked(
                "thread_ownership",
                f"thread target {target} ownership could not be resolved from the host "
                "database; fail closed. Only a thread owned by the calling bot or an "
                "explicit escalation marker (ESCALATE / BLOCKED_FOR_HUMAN / HANDOFF / "
                "CROSS_GROUP_CONFLICT / CROSS_COMPANY_CONFLICT / IRREVERSIBLE) is allowed.",
            )
        if target.startswith("group:"):
            group_id = target[len("group:"):].strip()
            if not group_id:
                raise Blocked("invalid_target", "group target requires a non-empty group id")
            if not primary or group_id != primary:
                raise Blocked(
                    "cross_group",
                    f"cross-group send blocked: {target} is not this team's primary group "
                    f"({primary or 'unconfigured'}); only group:<primary_group> is allowed.",
                )
            continue
        if target.startswith("bot:"):
            bot_id = target[len("bot:"):].strip()
            if not bot_id or any(ch.isspace() for ch in bot_id):
                raise Blocked("invalid_target", "bot target requires a bot id like bot:<uuid>")
            if caller_target is not None and bot_id == caller_target:
                raise Blocked(
                    "self_target",
                    f"send_message to your own bot ({bot_id}) is blocked; ask another team bot.",
                )
            if bot_id not in by_target:
                raise Blocked(
                    "unknown_target",
                    f"recipient {target} is not a declared team bot; external and "
                    "cross-group bot targets are blocked.",
                )
            recipient = by_target[bot_id]
            _check_admin_routing(caller, recipient, admin, lead, text, target)
            continue
        raise Blocked(
            "invalid_target",
            f"unsupported send_message target {target!r}; allowed forms: bot:<team-bot-id>, "
            "group:<primary-group>, thread:<task-id>, user.",
        )


# --- rule 3: structured delegation minimal handle ----------------------------


def _clean_value(value: str) -> str:
    return value.strip().strip("`\"'()[]{}<>,;，；。|")


def _norm_key(key) -> str:
    if not isinstance(key, str):
        return ""
    return re.sub(r"[\s_-]+", "", key).lower()


def _collect_strings(value, out: list[str] | None = None) -> list[str]:
    if out is None:
        out = []
    if isinstance(value, str):
        out.append(value)
    elif isinstance(value, dict):
        for item in value.values():
            _collect_strings(item, out)
    elif isinstance(value, list):
        for item in value:
            _collect_strings(item, out)
    return out


def _iter_json_dicts(text: str):
    seen: set[str] = set()
    try:
        decoded = json.loads(text)
    except (TypeError, ValueError):
        decoded = None
    if isinstance(decoded, dict):
        seen.add(text)
        yield decoded
    length = len(text)
    for start in range(length):
        if text[start] != "{":
            continue
        depth = 0
        in_string = False
        quote = ""
        escaped = False
        end = None
        for index in range(start, length):
            ch = text[index]
            if in_string:
                if escaped:
                    escaped = False
                elif ch == "\\":
                    escaped = True
                elif ch == quote:
                    in_string = False
                continue
            if ch in ("\"", "'"):
                in_string = True
                quote = ch
                continue
            if ch == "{":
                depth += 1
            elif ch == "}":
                depth -= 1
                if depth == 0:
                    end = index
                    break
        if end is None:
            continue
        candidate = text[start:end + 1]
        if candidate in seen:
            continue
        try:
            parsed = json.loads(candidate)
        except (TypeError, ValueError):
            continue
        if isinstance(parsed, dict):
            seen.add(candidate)
            yield parsed


def _find_task_fields(data) -> list[tuple]:
    matches: list[tuple] = []

    def walk(node, depth: int = 0) -> None:
        if isinstance(node, dict):
            has_task = False
            task_value = None
            goal_value = None
            for key, value in node.items():
                normalized = _norm_key(key)
                if normalized == "taskid" and not has_task:
                    has_task = True
                    task_value = value
                elif normalized == "goal" and goal_value is None:
                    goal_value = value
            if has_task:
                matches.append((task_value, goal_value))
            for value in node.values():
                walk(value, depth + 1)
        elif isinstance(node, list):
            for item in node:
                walk(item, depth + 1)
        elif isinstance(node, str) and depth < 5:
            stripped = node.strip()
            if "{" in stripped and "}" in stripped:
                try:
                    parsed = json.loads(stripped)
                except (TypeError, ValueError):
                    parsed = None
                if isinstance(parsed, (dict, list)):
                    walk(parsed, depth + 1)

    walk(data)
    return matches


def _decode_unicode_escapes(text: str) -> str:
    try:
        return re.sub(
            r"\\u([0-9a-fA-F]{4})",
            lambda match: chr(int(match.group(1), 16)),
            text,
        )
    except (ValueError, OverflowError):
        return text


def _check_task_value(task_value: str) -> tuple[str, str] | None:
    if not task_value or task_value.lower() in TASK_ID_PLACEHOLDERS:
        return (
            "delegation_handle",
            "structured delegation needs a non-empty task_id value (task_id: <id>), "
            "a goal (goal: <one-line objective>), and a concrete handle: absolute "
            "worktree/artifact path or 40/64-hex SHA.",
        )
    return None


def _check_goal_value(goal_value: str) -> tuple[str, str] | None:
    if not _meaningful(goal_value) or goal_value.lower() in TASK_ID_PLACEHOLDERS:
        return (
            "delegation_handle",
            "structured delegation is missing a non-empty goal (goal: <one-line objective>).",
        )
    return None


def _check_handle(text: str, extra_strings: list[str] | None = None) -> tuple[str, str] | None:
    has_handle = bool(_extract_abs_paths(text)) or bool(SHA_ANCHOR_RE.search(text))
    if not has_handle and extra_strings:
        for decoded in extra_strings:
            if _extract_abs_paths(decoded) or SHA_ANCHOR_RE.search(decoded):
                has_handle = True
                break
    if not has_handle:
        return (
            "delegation_handle",
            "structured delegation is missing a concrete handle: absolute worktree/artifact "
            "path or 40/64-hex SHA.",
        )
    return None


def _check_structured_send(text: str) -> tuple[str, str] | None:
    probe = _decode_unicode_escapes(text)
    raw_task_like = bool(
        TASK_ID_KEY_RE.search(text) or TASK_ID_KEY_RE.search(probe)
    )
    json_like = bool(
        DOUBLE_QUOTED_TASK_KEY_RE.search(text)
        or DOUBLE_QUOTED_TASK_KEY_RE.search(probe)
    )
    json_matches: list[tuple] = []
    decoded_strings: list[str] = []
    if "{" in text:
        for obj in _iter_json_dicts(text):
            decoded_strings.extend(_collect_strings(obj))
            json_matches.extend(_find_task_fields(obj))
    nested_task_like = any(
        TASK_ID_KEY_RE.search(decoded) or DOUBLE_QUOTED_TASK_KEY_RE.search(decoded)
        for decoded in decoded_strings
    )
    if not raw_task_like and not json_matches and not nested_task_like:
        return None
    if json_matches:
        task_ids = [
            _clean_value(task_raw)
            for task_raw, _goal_raw in json_matches
            if isinstance(task_raw, str) and task_raw.strip()
        ]
        if len(set(task_ids)) > 1:
            return (
                "delegation_handle",
                "structured delegation JSON contains conflicting task_id values; provide "
                "one concrete task_id, goal, and handle: absolute path or 40/64-hex SHA.",
            )
        task_raw, goal_raw = json_matches[0]
        task_value = _clean_value(task_raw) if isinstance(task_raw, str) else ""
        error = _check_task_value(task_value)
        if error is not None:
            return error
        goal_value = _clean_value(goal_raw) if isinstance(goal_raw, str) else ""
        error = _check_goal_value(goal_value)
        if error is not None:
            return error
        return _check_handle(text, decoded_strings)
    if json_like or nested_task_like:
        return (
            "delegation_handle",
            "structured delegation JSON containing task_id is malformed or incomplete; "
            "provide valid JSON with non-empty task_id, goal, and a concrete handle: "
            "absolute worktree/artifact path or 40/64-hex SHA.",
        )
    task_match = TASK_ID_VALUE_RE.search(text)
    task_value = _clean_value(task_match.group(1)) if task_match else ""
    error = _check_task_value(task_value)
    if error is not None:
        return error
    goal_match = GOAL_VALUE_RE.search(text)
    goal_value = _clean_value(goal_match.group(1)) if goal_match else ""
    error = _check_goal_value(goal_value)
    if error is not None:
        return error
    return _check_handle(text)


def _check_add_task(tool_input: dict) -> tuple[str, str] | None:
    title = tool_input.get("title")
    brief = tool_input.get("brief")
    folder = tool_input.get("folder")
    if not isinstance(title, str) or not title.strip():
        return ("delegation_handle", "add_task requires a non-empty title (the task handle).")
    if len(title) > MAX_TITLE_CHARS or _has_control(title):
        return (
            "delegation_handle",
            f"add_task.title must be at most {MAX_TITLE_CHARS} chars without control characters.",
        )
    if not isinstance(brief, str) or not brief.strip():
        return ("delegation_handle", "add_task requires a non-empty brief (goal and acceptance).")
    if len(brief) > MAX_BRIEF_CHARS or "\x00" in brief:
        return (
            "delegation_handle",
            f"add_task.brief must be at most {MAX_BRIEF_CHARS} chars and contain no NUL.",
        )
    try:
        title.encode("utf-8")
        brief.encode("utf-8")
    except UnicodeEncodeError:
        return ("delegation_handle", "add_task title/brief must be valid UTF-8.")
    if folder is not None:
        if not isinstance(folder, str) or not folder.strip():
            return ("delegation_handle", "add_task.folder must be a non-empty absolute path.")
        if len(folder) > MAX_FOLDER_CHARS or "\x00" in folder or _has_control(folder):
            return (
                "delegation_handle",
                f"add_task.folder must be at most {MAX_FOLDER_CHARS} chars without control characters.",
            )
        if not folder.startswith("/"):
            return ("delegation_handle", "add_task.folder must be an absolute path.")
        if ".." in folder.split("/"):
            return ("delegation_handle", "add_task.folder must not contain '..' segments.")
        return None
    if not _extract_abs_paths(brief) and not SHA_ANCHOR_RE.search(brief):
        return (
            "delegation_handle",
            "structured delegation requires a concrete handle: an absolute path or "
            "40-or-64-hex SHA token in brief (or an absolute folder path).",
        )
    return None


# --- rule 4: loop and cooldown guards ----------------------------------------


def _text_hash(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _add_task_hash(tool_input: dict) -> str:
    canonical = json.dumps(
        [tool_input.get("title"), tool_input.get("brief"), tool_input.get("folder")],
        ensure_ascii=False,
        separators=(",", ":"),
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _guard_config(args, ctx: dict | None = None) -> dict:
    runtime = ctx.get("runtime") if isinstance(ctx, dict) else None
    profile_comm = runtime.get("comm") if isinstance(runtime, dict) else None
    if not isinstance(profile_comm, dict):
        profile_comm = {}

    def pick(name: str, default):
        cli = getattr(args, name, None)
        if cli is not None:
            return cli
        if name in profile_comm:
            return profile_comm[name]
        return default

    raw = {
        "cooldown_seconds": pick("cooldown_seconds", DEFAULT_COOLDOWN_SECONDS),
        "dedupe_window_seconds": pick(
            "dedupe_window_seconds", DEFAULT_DEDUPE_WINDOW_SECONDS
        ),
        "rate_window_seconds": pick(
            "rate_window_seconds", DEFAULT_RATE_WINDOW_SECONDS
        ),
        "max_calls_per_window": pick(
            "max_calls_per_window", DEFAULT_MAX_CALLS_PER_WINDOW
        ),
    }
    config: dict = {}
    for key in ("cooldown_seconds", "dedupe_window_seconds", "rate_window_seconds"):
        value = raw[key]
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise CommError(
                2, f"invalid guard configuration: {key} must be a finite non-negative number"
            )
        number = float(value)
        if not math.isfinite(number) or number < 0 or number > GUARD_SECONDS_MAX:
            raise CommError(
                2,
                f"invalid guard configuration: {key} must be between 0 and "
                f"{int(GUARD_SECONDS_MAX)} seconds",
            )
        config[key] = number
    value = raw["max_calls_per_window"]
    if isinstance(value, bool) or not isinstance(value, int):
        raise CommError(
            2, "invalid guard configuration: max_calls_per_window must be an integer"
        )
    if value < 1 or value > GUARD_MAX_CALLS_MAX:
        raise CommError(
            2,
            f"invalid guard configuration: max_calls_per_window must be between 1 and "
            f"{GUARD_MAX_CALLS_MAX}",
        )
    config["max_calls_per_window"] = value
    return config


def _load_guard_state(path: Path) -> dict:
    if not path.exists():
        return {"schema": STATE_SCHEMA, "events": []}
    if path.is_symlink() or not path.is_file():
        raise CommError(2, f"guard state file is not a regular file: {path}")
    try:
        raw = path.read_text(encoding="utf-8")
        data = json.loads(raw)
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as error:
        raise CommError(2, f"guard state is unreadable or malformed ({path}): {error}") from error
    if not isinstance(data, dict) or set(data) != {"schema", "events"}:
        raise CommError(2, f"guard state is malformed ({path}): expected schema/events object")
    if data.get("schema") != STATE_SCHEMA:
        raise CommError(2, f"guard state has unknown schema in {path}")
    events = data.get("events")
    if not isinstance(events, list):
        raise CommError(2, f"guard state is malformed ({path}): events must be an array")
    for event in events:
        if not isinstance(event, dict) or set(event) != {"ts", "caller", "tool", "targets", "hash"}:
            raise CommError(2, f"guard state event is malformed in {path}")
        ts = event["ts"]
        if isinstance(ts, bool) or not isinstance(ts, (int, float)) or not math.isfinite(ts):
            raise CommError(2, f"guard state event ts is invalid in {path}")
        if not isinstance(event["caller"], str) or not event["caller"]:
            raise CommError(2, f"guard state event caller is invalid in {path}")
        if event["tool"] not in GUARDED_TOOLS:
            raise CommError(2, f"guard state event tool is invalid in {path}")
        targets = event["targets"]
        if not isinstance(targets, list) or not all(isinstance(item, str) for item in targets):
            raise CommError(2, f"guard state event targets are invalid in {path}")
        if not isinstance(event["hash"], str) or len(event["hash"]) != 64:
            raise CommError(2, f"guard state event hash is invalid in {path}")
    return data


def _evaluate_guard(
    state: dict,
    caller: str,
    tool: str,
    signature: str,
    targets: list[str],
    now: float,
    config: dict,
) -> dict:
    sorted_targets = sorted(targets)
    retention = max(
        STATE_RETENTION_SECONDS,
        config["dedupe_window_seconds"],
        config["rate_window_seconds"],
        config["cooldown_seconds"],
    )
    kept: list[dict] = []
    for event in state["events"]:
        elapsed = max(0.0, now - event["ts"])
        if elapsed <= retention:
            kept.append(event)
    for event in reversed(kept):
        if (
            event["caller"] == caller
            and event["tool"] == tool
            and event["hash"] == signature
            and event["targets"] == sorted_targets
        ):
            elapsed = max(0.0, now - event["ts"])
            if elapsed < config["dedupe_window_seconds"]:
                wait = max(1, math.ceil(config["dedupe_window_seconds"] - elapsed))
                raise Blocked(
                    "loop_duplicate",
                    f"identical {tool} was already sent {int(elapsed)}s ago to "
                    f"{sorted_targets or 'the same task'}; duplicate loop blocked; wait "
                    f"{wait}s or change the content/target instead of resending.",
                )
    if tool == SEND_MESSAGE_TOOL:
        for event in reversed(kept):
            if event["caller"] != caller or event["tool"] != tool:
                continue
            overlap = set(event["targets"]) & set(sorted_targets)
            if overlap:
                elapsed = max(0.0, now - event["ts"])
                if elapsed < config["cooldown_seconds"]:
                    wait = max(1, math.ceil(config["cooldown_seconds"] - elapsed))
                    raise Blocked(
                        "cooldown",
                        f"target(s) {sorted(overlap)} already received a message {int(elapsed)}s "
                        f"ago; cooldown is {config['cooldown_seconds']}s; wait {wait}s or use "
                        "a different target.",
                    )
    recent = [
        event
        for event in kept
        if event["caller"] == caller
        and max(0.0, now - event["ts"]) < config["rate_window_seconds"]
    ]
    if len(recent) >= config["max_calls_per_window"]:
        oldest = min(recent, key=lambda item: item["ts"])
        wait = max(
            1,
            math.ceil(config["rate_window_seconds"] - max(0.0, now - oldest["ts"])),
        )
        raise Blocked(
            "rate_limit",
            f"caller {caller} reached {len(recent)} guarded calls in "
            f"{config['rate_window_seconds']}s (limit {config['max_calls_per_window']}); "
            f"wait {wait}s before sending more.",
        )
    kept.append(
        {
            "ts": round(float(now), 3),
            "caller": caller,
            "tool": tool,
            "targets": sorted_targets,
            "hash": signature,
        }
    )
    return {"schema": STATE_SCHEMA, "events": kept}


def _check_and_record(
    state_dir: Path,
    caller: str,
    tool: str,
    signature: str,
    targets: list[str],
    now: float,
    config: dict,
) -> None:
    if state_dir.exists():
        if state_dir.is_symlink() or not state_dir.is_dir():
            raise CommError(2, f"guard state directory is not a regular directory: {state_dir}")
    else:
        state_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    try:
        os.chmod(state_dir, 0o700)
    except OSError:
        pass
    state_path = state_dir / "guard-state.json"
    lock_path = state_dir / "guard-state.lock"
    if state_path.is_symlink() or (state_path.exists() and not state_path.is_file()):
        raise CommError(2, f"guard state file is not a regular file: {state_path}")
    try:
        with file_lock(lock_path, timeout=LOCK_TIMEOUT, mode=0o600, name="comm.manage guard state"):
            state = _load_guard_state(state_path)
            updated = _evaluate_guard(state, caller, tool, signature, targets, now, config)
            payload = json.dumps(updated, ensure_ascii=False, separators=(",", ":")) + "\n"
            atomic_write_bytes(state_path, payload.encode("utf-8"), mode=0o600)
    except StorageLockTimeout as error:
        raise CommError(2, f"guard state lock timeout: {error}") from error
    except StoragePathError as error:
        raise CommError(2, f"guard state path error: {error}") from error


# --- Claude workspace hook install/status ------------------------------------


def _hook_command(
    bot_key: str,
    profile_path: Path,
    manifests_dir: Path,
    home: Path,
) -> str:
    script = Path(__file__).resolve()
    python = sys.executable or "python3"
    argv = [
        python,
        "-I",
        str(script),
        "hook",
        "run",
        "--bot",
        bot_key,
        "--profile",
        str(profile_path.resolve()),
        "--manifests-dir",
        str(manifests_dir.resolve()),
        "--codync-home",
        str(home.resolve()),
    ]
    return " ".join(shlex.quote(part) for part in argv)


def _validate_settings_file(path: Path) -> dict:
    if path.is_symlink():
        raise CommError(1, f"refusing symlinked Claude settings file: {path}")
    if path.exists():
        if not path.is_file():
            raise CommError(1, f"Claude settings path is not a regular file: {path}")
        try:
            data = json.loads(path.read_text(encoding="utf-8-sig"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError) as error:
            raise CommError(1, f"invalid JSON in {path}: {error}") from error
        if not isinstance(data, dict):
            raise CommError(1, f"{path} must contain a JSON object")
        hooks = data.get("hooks")
        if hooks is not None and not isinstance(hooks, dict):
            raise CommError(1, f"{path}: 'hooks' must be a JSON object")
        return data
    return {}


def _is_comm_handler(handler) -> bool:
    if not isinstance(handler, dict):
        return False
    command = handler.get("command")
    if not isinstance(command, str):
        return False
    try:
        tokens = shlex.split(command)
    except ValueError:
        tokens = command.split()
    if not tokens:
        return False
    has_script = any(
        token.replace("\\", "/").endswith("comm_manage.py")
        or Path(token).name == "comm_manage.py"
        for token in tokens
    )
    return has_script and "hook" in tokens


def _strip_comm_entries(entries) -> list:
    if not isinstance(entries, list):
        return []
    kept = []
    for entry in entries:
        if isinstance(entry, dict) and isinstance(entry.get("hooks"), list):
            remaining = [
                handler for handler in entry["hooks"] if not _is_comm_handler(handler)
            ]
            if remaining:
                updated = dict(entry)
                updated["hooks"] = remaining
                kept.append(updated)
            continue
        if _is_comm_handler(entry):
            continue
        kept.append(entry)
    return kept


def _comm_handlers_in(data: dict):
    hooks = data.get("hooks") if isinstance(data.get("hooks"), dict) else {}
    entries = hooks.get("PreToolUse")
    handlers = []
    if isinstance(entries, list):
        for entry in entries:
            if isinstance(entry, dict) and isinstance(entry.get("hooks"), list):
                handlers.extend(
                    handler
                    for handler in entry["hooks"]
                    if _is_comm_handler(handler)
                )
            elif _is_comm_handler(entry):
                handlers.append(entry)
    return handlers


def _validate_installed_command(
    command: str,
    expected_bot: str | None,
    expected_home: Path | None,
) -> list[str]:
    problems: list[str] = []
    try:
        tokens = shlex.split(command)
    except ValueError:
        return ["installed hook command is not valid shell quoting"]
    script_index = next(
        (
            index
            for index, token in enumerate(tokens)
            if token.replace("\\", "/").endswith("comm_manage.py")
            or Path(token).name == "comm_manage.py"
        ),
        None,
    )
    if script_index is None:
        problems.append("installed hook command has no comm_manage.py script path")
    else:
        script_path = Path(tokens[script_index])
        if not script_path.is_file():
            problems.append(f"installed hook script does not exist: {script_path}")
    try:
        run_index = tokens.index("hook")
    except ValueError:
        run_index = -1
    if (
        run_index < 0
        or run_index + 1 >= len(tokens)
        or tokens[run_index + 1] != "run"
    ):
        problems.append("installed hook command is missing 'hook run'")
        return problems
    options: dict[str, str] = {}
    index = run_index + 2
    while index < len(tokens):
        token = tokens[index]
        if token.startswith("--"):
            if "=" in token:
                name, value = token.split("=", 1)
                options[name] = value
                index += 1
                continue
            if index + 1 < len(tokens):
                options[token] = tokens[index + 1]
                index += 2
            else:
                options[token] = ""
                index += 1
            continue
        index += 1
    bot = options.get("--bot")
    if expected_bot is not None:
        if not bot:
            problems.append("installed hook command is missing --bot")
        elif bot != expected_bot:
            problems.append(
                f"installed hook command --bot {bot!r} does not match target "
                f"profile key {expected_bot!r}"
            )
    profile_arg = options.get("--profile")
    if not profile_arg:
        problems.append("installed hook command is missing --profile")
    else:
        profile_path = Path(profile_arg)
        if not profile_path.is_file():
            problems.append(f"installed hook --profile is missing: {profile_path}")
        else:
            try:
                load_team_profile(profile_path)
            except (ProfileValidationError, OSError, UnicodeDecodeError) as error:
                problems.append(f"installed hook --profile is not loadable: {error}")
    manifests_arg = options.get("--manifests-dir")
    if not manifests_arg:
        problems.append("installed hook command is missing --manifests-dir")
    else:
        manifests_path = Path(manifests_arg)
        if not manifests_path.is_dir():
            problems.append(
                f"installed hook --manifests-dir is missing: {manifests_path}"
            )
        else:
            try:
                _load_manifests(manifests_path)
            except CommError as error:
                problems.append(
                    f"installed hook --manifests-dir is not loadable: {error.message}"
                )
    home_arg = options.get("--codync-home")
    if not home_arg:
        problems.append("installed hook command is missing --codync-home")
    elif expected_home is not None:
        try:
            resolved_home = Path(expected_home).resolve()
            if Path(home_arg).resolve() != resolved_home:
                problems.append(
                    f"installed hook --codync-home {home_arg} does not match "
                    f"resolved home {resolved_home}"
                )
        except OSError as error:
            problems.append(f"installed hook --codync-home cannot be resolved: {error}")
    return problems


def _comm_status(
    path: Path,
    expected_bot: str | None = None,
    expected_home: Path | None = None,
) -> dict:
    data = _validate_settings_file(path)
    handlers = _comm_handlers_in(data)
    found = bool(handlers)
    problems: list[str] = []
    if found:
        for handler in handlers:
            command = handler.get("command")
            if not isinstance(command, str):
                problems.append("installed hook handler has no command string")
                continue
            problems.extend(
                _validate_installed_command(command, expected_bot, expected_home)
            )
    deduped: list[str] = []
    for problem in problems:
        if problem not in deduped:
            deduped.append(problem)
    return {
        "exists": path.is_file(),
        "installed": found,
        "valid": found and not deduped,
        "events": {"PreToolUse": found},
        "missing_events": [] if found else ["PreToolUse"],
        "problems": deduped,
    }


def _install_settings(
    path: Path,
    command: str,
    *,
    expected_bot: str | None = None,
    expected_home: Path | None = None,
) -> tuple[str, dict]:
    data = _validate_settings_file(path)
    existed = path.is_file()
    original_bytes: bytes | None = None
    if existed:
        try:
            original_bytes = path.read_bytes()
        except OSError as error:
            raise CommError(1, f"cannot read {path} before backup: {error}") from error
    hooks = data.get("hooks")
    if not isinstance(hooks, dict):
        hooks = {}
    if "PreToolUse" in hooks and not isinstance(hooks["PreToolUse"], list):
        raise CommError(1, f"{path}: 'hooks.PreToolUse' must be an array")
    before = json.dumps(hooks.get("PreToolUse"), sort_keys=True)
    kept = _strip_comm_entries(hooks.get("PreToolUse"))
    kept.append(
        {
            "matcher": HOOK_MATCHER,
            "hooks": [{"type": "command", "command": command}],
        }
    )
    after = json.dumps(kept, sort_keys=True)
    changed = (not existed) or before != after
    backup_path: Path | None = None
    hooks["PreToolUse"] = kept
    data["hooks"] = hooks
    if changed:
        try:
            if existed and original_bytes is not None:
                backup_path = atomic_exclusive_backup(path, original_bytes, mode=0o600)
            payload = json.dumps(data, ensure_ascii=False, indent=2) + "\n"
            atomic_write_bytes(path, payload.encode("utf-8"), mode=0o600)
        except (OSError, StoragePathError) as error:
            raise CommError(1, f"cannot update Claude settings {path}: {error}") from error
        status = "updated" if existed else "created"
    else:
        status = "unchanged"
    detail = _comm_status(path, expected_bot, expected_home)
    if backup_path is not None:
        detail["backup"] = str(backup_path)
    return status, detail


def _uninstall_settings(
    path: Path,
    *,
    expected_bot: str | None = None,
    expected_home: Path | None = None,
) -> tuple[str, dict]:
    data = _validate_settings_file(path)
    existed = path.is_file()
    if not existed:
        return "missing", _comm_status(path, expected_bot, expected_home)
    hooks = data.get("hooks")
    if not isinstance(hooks, dict):
        return "unchanged", _comm_status(path, expected_bot, expected_home)
    entries = hooks.get("PreToolUse")
    if not isinstance(entries, list):
        return "unchanged", _comm_status(path, expected_bot, expected_home)
    before = json.dumps(entries, sort_keys=True)
    remaining = _strip_comm_entries(entries)
    after = json.dumps(remaining, sort_keys=True)
    if before == after:
        return "unchanged", _comm_status(path, expected_bot, expected_home)
    try:
        original_bytes = path.read_bytes()
    except OSError as error:
        raise CommError(1, f"cannot read {path} before backup: {error}") from error
    try:
        backup_path = atomic_exclusive_backup(path, original_bytes, mode=0o600)
        hooks["PreToolUse"] = remaining
        data["hooks"] = hooks
        payload = json.dumps(data, ensure_ascii=False, indent=2) + "\n"
        atomic_write_bytes(path, payload.encode("utf-8"), mode=0o600)
    except (OSError, StoragePathError) as error:
        raise CommError(1, f"cannot update Claude settings {path}: {error}") from error
    detail = _comm_status(path, expected_bot, expected_home)
    detail["backup"] = str(backup_path)
    return "removed", detail


def _lookup_host_bot_id(home: Path, wanted: str) -> str | None:
    db_path = home / "codync.db"
    if not db_path.is_file() or not wanted:
        return None
    try:
        rows = core_host.load_bot_rows(db_path)
    except Exception:
        return None
    usable = [
        row
        for row in rows
        if row["id"]
        and not row["deleted"]
        and not row["malformed"]
        and row["config"].get("kind") != "group"
        and not row["config"].get("hidden")
    ]
    matches = [row for row in usable if row["id"] == wanted]
    if not matches:
        matches = [
            row
            for row in usable
            if isinstance(row["config"].get("name"), str)
            and row["config"]["name"] == wanted
        ]
    if len(matches) == 1:
        return matches[0]["id"]
    return None


def _match_manifest(ctx: dict, wanted: str, home: Path) -> dict | None:
    for manifest in ctx["manifests"]:
        if manifest["id"] == wanted or manifest["target"] == wanted:
            return manifest
    lookup_id = _lookup_host_bot_id(home, wanted)
    if lookup_id:
        for manifest in ctx["manifests"]:
            if manifest["target"] == lookup_id:
                return manifest
    return None


def _resolve_workspace(home: Path, target: str) -> Path | None:
    bot_id, cwd = core_host.lookup_bot_cwd(home, target)
    if bot_id is not None and cwd is not None and cwd.is_dir():
        return cwd
    default = home / "bots" / target / "workspace"
    if default.is_dir():
        return default
    return None


def _resolve_hook_items(args, ctx: dict, home: Path) -> tuple[list[dict], int]:
    items: list[dict] = []
    exit_code = 0
    if getattr(args, "all", False):
        chosen = list(ctx["manifests"])
    else:
        names = list(getattr(args, "bot", None) or [])
        if not names:
            raise CommError(1, "comm hook: specify --bot TARGET (repeatable) or --all")
        chosen = []
        for name in names:
            manifest = _match_manifest(ctx, name, home)
            if manifest is None:
                items.append(
                    {
                        "target": name,
                        "status": "error",
                        "error": f"cannot resolve team bot/manifest for target: {name}",
                    }
                )
                exit_code = max(exit_code, 2)
            else:
                chosen.append(manifest)
    for manifest in chosen:
        workspace = _resolve_workspace(home, manifest["target"])
        item = {
            "target": manifest["id"],
            "bot": manifest["id"],
            "bot_id": manifest["target"],
            "workspace": str(workspace) if workspace is not None else None,
            "path": str(workspace / CLAUDE_SETTINGS_REL) if workspace is not None else None,
        }
        if workspace is None:
            item["status"] = "error"
            item["error"] = f"bot workspace directory not found for {manifest['target']}"
            exit_code = max(exit_code, 2)
        items.append(item)
    return items, exit_code


def command_hook(args) -> int:
    home = _resolve_home(getattr(args, "codync_home", None))
    profile_path = _profile_path(args, home)
    manifests_dir = _manifests_dir(args, profile_path)
    action = getattr(args, "hook_action", None)
    if action == "run":
        return command_hook_run(args, home, profile_path, manifests_dir)
    ctx = _load_context(profile_path, manifests_dir)
    items, exit_code = _resolve_hook_items(args, ctx, home)
    for item in items:
        if item.get("error"):
            continue
        path = Path(item["path"])
        try:
            if action == "install":
                command = _hook_command(
                    item["bot"], Path(profile_path), Path(manifests_dir), home
                )
                status, detail = _install_settings(
                    path,
                    command,
                    expected_bot=item["bot"],
                    expected_home=home,
                )
                item.update(detail)
                item["status"] = status
                item["command"] = command
            elif action == "uninstall":
                status, detail = _uninstall_settings(
                    path,
                    expected_bot=item["bot"],
                    expected_home=home,
                )
                item.update(detail)
                item["status"] = status
            elif action == "status":
                detail = _comm_status(
                    path,
                    expected_bot=item["bot"],
                    expected_home=home,
                )
                item.update(detail)
                if not detail["installed"]:
                    item["status"] = "missing"
                    exit_code = max(exit_code, 1)
                elif detail["problems"]:
                    item["status"] = "invalid"
                    exit_code = max(exit_code, 1)
                else:
                    item["status"] = "installed"
            else:
                raise CommError(2, f"unknown comm hook action: {action!r}")
        except CommError as error:
            item["status"] = "error"
            item["error"] = error.message
            exit_code = max(exit_code, error.code)
    payload = {"action": action, "bots": items}
    if getattr(args, "json", False):
        print(json.dumps(payload, ensure_ascii=False, sort_keys=True))
    else:
        for item in items:
            if item.get("error"):
                print(
                    f"comm hook {action}: target={item['target']} "
                    f"status=error error={item['error']}"
                )
            elif action == "uninstall":
                print(
                    f"comm hook uninstall: target={item['target']} "
                    f"status={item['status']} path={item['path']}"
                )
            else:
                suffix = ""
                if item.get("problems"):
                    suffix = f" problems={'; '.join(item['problems'])}"
                print(
                    f"comm hook {action}: target={item['target']} "
                    f"bot_id={item['bot_id']} status={item['status']} "
                    f"path={item['path']}{suffix}"
                )
    return exit_code


def _append_audit(home: Path, caller: str, rule: str, blocked: bool) -> None:
    try:
        audit_dir = Path(home) / "comm.manage"
        audit_path = audit_dir / "audit.log"
        if audit_dir.is_symlink():
            return
        if audit_dir.exists() and not audit_dir.is_dir():
            return
        if not audit_dir.exists():
            audit_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        try:
            os.chmod(audit_dir, 0o700)
        except OSError:
            pass
        if audit_path.is_symlink():
            return
        if audit_path.exists() and not audit_path.is_file():
            return
        flags = os.O_WRONLY | os.O_CREAT | os.O_APPEND
        if hasattr(os, "O_NOFOLLOW"):
            flags |= os.O_NOFOLLOW
        try:
            fd = os.open(str(audit_path), flags, 0o600)
        except OSError:
            return
        try:
            try:
                os.chmod(audit_path, 0o600)
            except OSError:
                pass
            record = {
                "ts": time.time(),
                "caller": caller if isinstance(caller, str) and caller else "unknown",
                "rule": rule if isinstance(rule, str) and rule else "error",
                "blocked": bool(blocked),
            }
            line = json.dumps(record, ensure_ascii=False, separators=(",", ":")) + "\n"
            os.write(fd, line.encode("utf-8"))
            try:
                os.fsync(fd)
            except OSError:
                pass
        finally:
            try:
                os.close(fd)
            except OSError:
                pass
    except Exception:
        return


def _run_hook_decision(
    args,
    home: Path,
    profile_path: Path,
    manifests_dir: Path,
    state: dict,
) -> int:
    if getattr(args, "event", "PreToolUse") != "PreToolUse":
        return 0
    raw = sys.stdin.read()
    state["guarded"] = True
    try:
        payload = json.loads(raw)
    except (TypeError, ValueError) as error:
        raise Blocked("payload", f"hook payload is not valid JSON: {error}") from error
    if not isinstance(payload, dict):
        raise Blocked("payload", "hook payload must be a JSON object")
    event = payload.get("hook_event_name")
    if event is not None and event != "PreToolUse":
        state["guarded"] = False
        return 0
    tool = payload.get("tool_name")
    if tool not in GUARDED_TOOLS:
        state["guarded"] = False
        return 0
    tool_input = payload.get("tool_input")
    if not isinstance(tool_input, dict):
        raise Blocked("payload", "tool_input must be a JSON object")
    ctx = _load_context(profile_path, manifests_dir)
    caller = _resolve_caller(payload, args, ctx, home)
    state["caller"] = caller
    config = _guard_config(args, ctx)
    if tool == SEND_MESSAGE_TOOL:
        text = tool_input.get("text")
        if not isinstance(text, str):
            raise Blocked("invalid_input", "send_message.text must be a string")
        _check_message_length(text)
        targets = _parse_targets(tool_input.get("to"))
        _validate_targets(targets, text, caller, ctx, home / "codync.db")
        structured = _check_structured_send(text)
        if structured is not None:
            raise Blocked(*structured)
        signature = _text_hash(text)
        normalized_targets = sorted(targets)
    else:
        structured = _check_add_task(tool_input)
        if structured is not None:
            raise Blocked(*structured)
        signature = _add_task_hash(tool_input)
        normalized_targets = []
    state_dir = (
        Path(args.state_dir)
        if getattr(args, "state_dir", None)
        else home / "comm.manage" / "state"
    )
    _check_and_record(
        state_dir,
        caller,
        tool,
        signature,
        normalized_targets,
        time.time(),
        config,
    )
    return 0


def command_hook_run(args, home: Path, profile_path: Path, manifests_dir: Path) -> int:
    state = {
        "guarded": False,
        "caller": "unknown",
        "rule": "allow",
        "blocked": False,
    }
    try:
        result = _run_hook_decision(args, home, profile_path, manifests_dir, state)
    except Blocked as error:
        state["rule"] = error.rule
        state["blocked"] = True
        raise
    except CommError:
        state["rule"] = "error"
        state["blocked"] = True
        raise
    except KeyboardInterrupt:
        state["rule"] = "error"
        state["blocked"] = True
        raise
    except Exception:
        state["rule"] = "internal_error"
        state["blocked"] = True
        raise
    finally:
        if state["guarded"]:
            try:
                _append_audit(home, state["caller"], state["rule"], state["blocked"])
            except Exception:
                pass
    return result


# --- CLI ---------------------------------------------------------------------


def _add_common(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--profile",
        help="team_profile.json path (default: $CODYNC_HOME/diy/team_profile.json)",
    )
    parser.add_argument(
        "--manifests-dir",
        help="bpc.manage manifest directory (default: <profile dir>/manifests)",
    )
    parser.add_argument(
        "--codync-home",
        help="Codync home directory (default: CODYNC_HOME or ~/.codync)",
    )


def _add_selector(parser: argparse.ArgumentParser) -> None:
    selector = parser.add_mutually_exclusive_group(required=True)
    selector.add_argument(
        "--bot",
        action="append",
        help="Codync bot id/name/profile key (repeatable)",
    )
    selector.add_argument(
        "--all", action="store_true", help="resolve all bots from deployment manifests"
    )


def _add_hook_commands(subparsers) -> None:
    hook_parser = subparsers.add_parser(
        "hook",
        help="run the PreToolUse interceptor or install/check the workspace hook",
    )
    hook_sub = hook_parser.add_subparsers(dest="hook_action", required=True)

    run_parser = hook_sub.add_parser(
        "run",
        help="read a PreToolUse hook payload from stdin; exit 0 allow, exit 2 block",
    )
    run_parser.add_argument(
        "--bot", help="caller profile member key (default: infer from payload cwd)"
    )
    run_parser.add_argument(
        "--event", default="PreToolUse", help="hook event name (only PreToolUse is guarded)"
    )
    run_parser.add_argument("--state-dir", help="guard state directory override")
    run_parser.add_argument(
        "--cooldown-seconds",
        type=float,
        default=None,
        help="per-target cooldown window in seconds (default: profile comm or 0)",
    )
    run_parser.add_argument(
        "--dedupe-window-seconds",
        type=float,
        default=None,
        help="identical-payload duplicate loop window in seconds (default: profile comm or 60)",
    )
    run_parser.add_argument(
        "--rate-window-seconds",
        type=float,
        default=None,
        help="per-caller rate window in seconds (default: profile comm or 60)",
    )
    run_parser.add_argument(
        "--max-calls-per-window",
        type=int,
        default=None,
        help="maximum guarded calls per caller per rate window (default: profile comm or 12)",
    )
    _add_common(run_parser)

    for action, help_text in (
        ("install", "install/refresh the PreToolUse entry in bot workspaces"),
        (
            "uninstall",
            "remove only comm.manage PreToolUse entries from bot workspaces",
        ),
        ("status", "read-only check of the PreToolUse hook installation"),
    ):
        item = hook_sub.add_parser(action, help=help_text)
        _add_selector(item)
        item.add_argument(
            "--json", action="store_true", help="emit machine-readable JSON output"
        )
        _add_common(item)


def _add_comm_commands(subparsers) -> None:
    comm_parser = subparsers.add_parser(
        "comm",
        help="zero-forwarding PreToolUse communication interceptor",
    )
    comm_sub = comm_parser.add_subparsers(dest="comm_command", required=True)
    _add_hook_commands(comm_sub)


def add_comm_parser(subparsers) -> None:
    _add_comm_commands(subparsers)


def dispatch(args) -> int:
    hook_run = getattr(args, "hook_action", None) == "run"
    try:
        return command_hook(args)
    except Blocked as error:
        print(
            f"comm.manage blocked ({error.rule}): {_single_line(error.message)}",
            file=sys.stderr,
        )
        return 2
    except CommError as error:
        print(
            f"comm.manage error: {_single_line(error.message)}",
            file=sys.stderr,
        )
        if hook_run:
            return 2
        return error.code
    except KeyboardInterrupt:
        return 2
    except Exception as error:
        if not hook_run:
            raise
        print(
            "comm.manage error: unexpected hook failure "
            f"({type(error).__name__})",
            file=sys.stderr,
        )
        return 2


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="comm_manage.py",
        description="Zero-forwarding PreToolUse communication interceptor for Codync bots.",
    )
    sub = parser.add_subparsers(dest="comm_command", required=True)
    _add_hook_commands(sub)
    _add_comm_commands(sub)
    return parser


def main(argv=None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    return dispatch(args)


if __name__ == "__main__":
    sys.exit(main())
