"""Canonical shared team profile validator and authorization helpers.

This module is the single semantic validator for `team_profile.json`
(schema id ``bpc.manage/v1``).  ``codync-diy`` sync/check, ``bpc.manage`` and
``blackboard`` all call the functions in this file.  Keep it dependency-free
(standard library only) and Python 3.12 compatible.

The ``blackboard`` block is optional for bpc.manage profiles and required by
the blackboard runtime.  When the block is present, validation
always runs the full cross-reference, lens-capability and global-identifier
checks regardless of who calls it.
"""

from __future__ import annotations

import json
import math
import posixpath
import re
from pathlib import Path
from typing import Any

TEAM_PROFILE_SCHEMA_ID = "bpc.manage/v1"
RUNTIME_PROFILE_TAG = "codync.blackboard/team-profile-runtime/v1"
TEAM_PROFILE_SCHEMA_VERSION = 1
DEFAULT_TEAM_PROFILE_PATH = Path.home() / ".codync" / "diy" / "team_profile.json"
MODES = ("VERDICT_ONLY", "DIRECT_PATCH")
DIRECT_PATCH_ALLOWED_GLOBS = ("README.md", "docs/**")
LENS_CAPABILITY_MODES = {
    "lens:verdict_only": "VERDICT_ONLY",
    "lens:direct_patch": "DIRECT_PATCH",
}
MODE_CAPABILITIES = {value: key for key, value in LENS_CAPABILITY_MODES.items()}
SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9-]{1,47}$")
CAPABILITY_RE = re.compile(r"^(?:worker|lens):[a-z0-9][a-z0-9_-]{0,47}$")
DRIVE_RE = re.compile(r"^[A-Za-z]:")
IDENTITY_ANCHOR_FIELDS = (
    "schema",
    "organization",
    "company",
    "companies",
    "admin",
    "lead",
    "workers",
    "lenses",
    "members",
    "outreach",
    "blackboard",
    "comm",
    "worktree_root",
    "projects",
)
COMM_FIELDS = (
    "cooldown_seconds",
    "dedupe_window_seconds",
    "rate_window_seconds",
    "max_calls_per_window",
)
COMM_SECONDS_MIN = 0.0
COMM_SECONDS_MAX = 86400.0
COMM_MAX_CALLS_MIN = 1
COMM_MAX_CALLS_MAX = 10000
ROLE_ENTRY_FIELDS = (
    "name",
    "title",
    "identity_anchor",
    "interaction_mode",
    "notes",
    "governance_role",
    "capabilities",
    "company",
)
GOVERNANCE_ROLES = ("admin", "lead", "member")
GOVERNANCE_MODES = ("mbe_with_lead", "single_admin")
INTERACTION_MODES = ("x-as-a-service", "collaboration", "facilitating")
OUTREACH_FIELDS = (
    "briefing_mode",
    "chief",
    "allow_cross_group_reach",
    "brief_quota_without_boss",
    "strict_workorder",
    "brief_template",
    "closing_hint_template",
    "closing_nudge_template",
)
WORKTREE_ROOT_FIELD = "worktree_root"
WORKTREE_PROJECTS_FIELD = "projects"
WORKTREE_AM_MODES = ("auto", "required", "off")
WORKTREE_LINK_MODES = ("symlink", "copy")
WORKTREE_PROJECT_FIELDS = (
    "repo",
    "default_branch",
    "remote",
    "am",
    "am_bin",
    "fetch",
    "retention_hours",
    "zombie_hours",
    "bootstrap_links",
)
WORKTREE_LINK_FIELDS = ("source", "target", "mode", "optional")
WORKTREE_HOURS_MIN = 1
WORKTREE_HOURS_MAX = 8760
WORKTREE_LINKS_MAX = 64

LEAD_ACTIONS = frozenset(
    {
        "create_spec",
        "dispatch_workers",
        "schedule_lenses",
        "aggregate",
        "rework",
        "terminal_brief",
    }
)
ADMIN_ACTIONS = frozenset(
    {
        "env_ops",
        "team_ops",
        "cancel",
        "supersede",
        "force_cancel",
        "emergency_supersede",
        "audit",
        "final_closeout",
        "judge",
        "fallback_dispatch",
        "terminal_brief",
    }
)
EMERGENCY_ADMIN_ACTIONS = frozenset({"force_cancel", "emergency_supersede"})


class ProfileValidationError(ValueError):
    """A deterministic team-profile validation failure."""


class ProfileAuthorizationError(Exception):
    """An identity/action authorization failure."""


def _fail(field: str, message: str) -> None:
    raise ProfileValidationError(f"{field}: {message}")


def _require_obj(value: Any, field: str) -> dict:
    if not isinstance(value, dict):
        _fail(field, "must be an object")
    return value


def _check_keys(
    obj: dict,
    field: str,
    *,
    required: tuple[str, ...] = (),
    optional: tuple[str, ...] = (),
    allowed: tuple[str, ...] | None = None,
) -> None:
    allowed_set = set(allowed if allowed is not None else required + optional)
    unknown = sorted(set(obj.keys()) - allowed_set)
    if unknown:
        _fail(field, f"unknown field(s): {', '.join(unknown)}")
    missing = [key for key in required if key not in obj]
    if missing:
        _fail(field, f"missing required field(s): {', '.join(missing)}")


def _check_utf8(value: str, field: str) -> str:
    try:
        value.encode("utf-8")
    except UnicodeEncodeError:
        _fail(field, "string contains an unpaired surrogate and is not valid UTF-8")
    return value


def _nonempty_str(value: Any, field: str, max_len: int = 200) -> str:
    if not isinstance(value, str):
        _fail(field, "must be a string")
    _check_utf8(value, field)
    if value == "" or value.strip() == "":
        _fail(field, "must be a non-empty string")
    if len(value) > max_len:
        _fail(field, f"must be at most {max_len} characters")
    return value


def _is_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _slug(value: Any, field: str) -> str:
    if not isinstance(value, str) or not SLUG_RE.fullmatch(value):
        _fail(field, "must be a slug (2-48 lowercase ASCII letters, digits, or hyphens)")
    return value


def _validate_relative_path(path: Any, field: str, *, allow_dot: bool = False) -> str:
    if not isinstance(path, str) or path == "":
        _fail(field, "must be a non-empty string")
    if "\x00" in path:
        _fail(field, "must not contain NUL")
    if allow_dot and path == ".":
        return path
    if path.startswith("/"):
        _fail(field, "must be a relative POSIX path (no leading '/')")
    if "\\" in path:
        _fail(field, "must not contain backslashes")
    if DRIVE_RE.match(path):
        _fail(field, "must not contain a drive prefix")
    parts = path.split("/")
    for part in parts:
        if part == "":
            _fail(field, "must not contain empty path segments")
        if part == ".":
            _fail(field, "must not contain '.' path segments")
        if part == "..":
            _fail(field, "must not contain '..' path segments")
    if posixpath.normpath(path) != path:
        _fail(field, "must be a normalized POSIX relative path")
    return path


def validate_repo_path(path: Any, field: str = "path", *, allow_dot: bool = False) -> str:
    return _validate_relative_path(path, field, allow_dot=allow_dot)


def validate_glob_pattern(pattern: Any, field: str = "glob") -> str:
    if not isinstance(pattern, str) or pattern == "":
        _fail(field, "must be a non-empty string")
    if len(pattern) > 500:
        _fail(field, "must be at most 500 characters")
    if "\x00" in pattern:
        _fail(field, "must not contain NUL")
    if pattern.startswith("/"):
        _fail(field, "must be a relative POSIX pattern")
    if "\\" in pattern:
        _fail(field, "must not contain backslashes")
    if DRIVE_RE.match(pattern):
        _fail(field, "must not contain a drive prefix")
    parts = pattern.split("/")
    for part in parts:
        if part in ("", ".", ".."):
            _fail(field, "must not contain empty, '.' or '..' segments")
        i = 0
        while i < len(part):
            if part[i] == "[":
                j = part.find("]", i + 1)
                if j == -1 or j == i + 1:
                    _fail(field, "contains an invalid character class")
                i = j + 1
            else:
                i += 1
    return pattern


def _validate_glob_list(value: Any, field: str, *, allow_empty: bool) -> list[str]:
    if not isinstance(value, list):
        _fail(field, "must be an array")
    if not allow_empty and len(value) == 0:
        _fail(field, "must not be empty")
    if len(value) > 128:
        _fail(field, "must have at most 128 items")
    seen: set[str] = set()
    for idx, pattern in enumerate(value):
        validate_glob_pattern(pattern, f"{field}[{idx}]")
        if pattern in seen:
            _fail(field, "items must be unique")
        seen.add(pattern)
    return list(value)


def _has_control_chars(value: str) -> bool:
    return any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in value)


def _validate_absolute_or_tilde_path(value: Any, field: str, max_len: int = 1000) -> str:
    if not isinstance(value, str):
        _fail(field, "must be a string")
    _check_utf8(value, field)
    if value == "" or value.strip() == "":
        _fail(field, "must be a non-empty string")
    if len(value) > max_len:
        _fail(field, f"must be at most {max_len} characters")
    if "\x00" in value or _has_control_chars(value):
        _fail(field, "must not contain NUL or control characters")
    if ".." in re.split(r"[/\\]", value):
        _fail(field, "must not contain '..' path segments")
    if not (value.startswith("/") or value == "~" or value.startswith("~/")):
        _fail(field, "must be an absolute path or start with '~/'")
    return value


def _validate_git_branch(value: Any, field: str) -> str:
    if not isinstance(value, str):
        _fail(field, "must be a string")
    _check_utf8(value, field)
    if value == "" or value.strip() == "":
        _fail(field, "must be a non-empty string")
    if len(value) > 250:
        _fail(field, "must be at most 250 characters")
    if _has_control_chars(value) or any(ch in value for ch in " ~^:?*[\\"):
        _fail(field, "must be a valid git branch name")
    if (
        value.startswith("-")
        or value.startswith("/")
        or value.endswith("/")
        or value.endswith(".")
        or value == "@"
        or "//" in value
        or ".." in value
        or "@{" in value
    ):
        _fail(field, "must be a valid git branch name")
    for part in value.split("/"):
        if part == "" or part.startswith(".") or part.endswith(".lock"):
            _fail(field, "must be a valid git branch name")
    return value


def _validate_remote_name(value: Any, field: str) -> str:
    if not isinstance(value, str):
        _fail(field, "must be a string")
    _check_utf8(value, field)
    if value == "" or value.strip() == "":
        _fail(field, "must be a non-empty string")
    if len(value) > 200:
        _fail(field, "must be at most 200 characters")
    if _has_control_chars(value) or any(ch.isspace() for ch in value):
        _fail(field, "must not contain whitespace or control characters")
    if value.startswith("-") or ".." in value:
        _fail(field, "must be a valid git remote name")
    return value


def _validate_command_value(value: Any, field: str, max_len: int = 1000) -> str:
    if not isinstance(value, str):
        _fail(field, "must be a string")
    _check_utf8(value, field)
    if value == "" or value.strip() == "":
        _fail(field, "must be a non-empty string")
    if len(value) > max_len:
        _fail(field, f"must be at most {max_len} characters")
    if "\x00" in value or _has_control_chars(value):
        _fail(field, "must not contain NUL or control characters")
    return value


def _validate_worktree_link_path(value: Any, field: str, *, is_source: bool) -> str:
    path = _validate_relative_path(value, field)
    if _has_control_chars(path):
        _fail(field, "must not contain control characters")
    parts = path.split("/")
    if is_source and parts and parts[0] == ".git":
        _fail(field, "must not reference .git")
    if any(part == ".git" for part in parts):
        _fail(field, "must not reference .git")
    return path


def _validate_worktree_link(entry: Any, field: str) -> dict:
    entry = _require_obj(entry, field)
    _check_keys(entry, field, required=("source", "target"), allowed=WORKTREE_LINK_FIELDS)
    source = _validate_worktree_link_path(
        entry["source"], f"{field}.source", is_source=True
    )
    target = _validate_worktree_link_path(
        entry["target"], f"{field}.target", is_source=False
    )
    mode = entry.get("mode", "symlink")
    if not isinstance(mode, str) or mode not in WORKTREE_LINK_MODES:
        _fail(f"{field}.mode", f"must be one of {', '.join(WORKTREE_LINK_MODES)}")
    optional = entry.get("optional", False)
    if not isinstance(optional, bool):
        _fail(f"{field}.optional", "must be a boolean")
    return {
        "source": source,
        "target": target,
        "mode": mode,
        "optional": optional,
    }


def _validate_worktree_project(entry: Any, field: str) -> dict:
    entry = _require_obj(entry, field)
    _check_keys(
        entry,
        field,
        required=("repo",),
        allowed=WORKTREE_PROJECT_FIELDS,
    )
    repo = _validate_absolute_or_tilde_path(entry["repo"], f"{field}.repo")
    default_branch = _validate_git_branch(
        entry.get("default_branch", "main"), f"{field}.default_branch"
    )
    remote = _validate_remote_name(entry.get("remote", "origin"), f"{field}.remote")
    am = entry.get("am", "auto")
    if not isinstance(am, str) or am not in WORKTREE_AM_MODES:
        _fail(f"{field}.am", f"must be one of {', '.join(WORKTREE_AM_MODES)}")
    am_bin = _validate_command_value(entry.get("am_bin", "am"), f"{field}.am_bin")
    fetch = entry.get("fetch", True)
    if not isinstance(fetch, bool):
        _fail(f"{field}.fetch", "must be a boolean")
    retention = entry.get("retention_hours", 24)
    if (
        not _is_int(retention)
        or retention < WORKTREE_HOURS_MIN
        or retention > WORKTREE_HOURS_MAX
    ):
        _fail(
            f"{field}.retention_hours",
            f"must be an integer between {WORKTREE_HOURS_MIN} and {WORKTREE_HOURS_MAX}",
        )
    zombie = entry.get("zombie_hours", 24)
    if (
        not _is_int(zombie)
        or zombie < WORKTREE_HOURS_MIN
        or zombie > WORKTREE_HOURS_MAX
    ):
        _fail(
            f"{field}.zombie_hours",
            f"must be an integer between {WORKTREE_HOURS_MIN} and {WORKTREE_HOURS_MAX}",
        )
    links_raw = entry.get("bootstrap_links", [])
    if not isinstance(links_raw, list):
        _fail(f"{field}.bootstrap_links", "must be an array")
    if len(links_raw) > WORKTREE_LINKS_MAX:
        _fail(
            f"{field}.bootstrap_links",
            f"must have at most {WORKTREE_LINKS_MAX} items",
        )
    links = []
    for idx, raw in enumerate(links_raw):
        links.append(_validate_worktree_link(raw, f"{field}.bootstrap_links[{idx}]"))
    return {
        "repo": repo,
        "default_branch": default_branch,
        "remote": remote,
        "am": am,
        "am_bin": am_bin,
        "fetch": fetch,
        "retention_hours": retention,
        "zombie_hours": zombie,
        "bootstrap_links": links,
    }


def _validate_worktree_projects(value: Any, field: str) -> dict:
    projects = _require_obj(value, field)
    out: dict = {}
    for key, raw in projects.items():
        if not isinstance(key, str):
            _fail(f"{field} key", "must be a string")
        _slug(key, f"{field} key")
        out[key] = _validate_worktree_project(raw, f"{field}['{key}']")
    return out


def _validate_company(entry: Any, field: str) -> dict:
    entry = _require_obj(entry, field)
    _check_keys(entry, field, required=("id", "name"), optional=("description",))
    _slug(entry["id"], f"{field}.id")
    _nonempty_str(entry["name"], f"{field}.name", 200)
    if "description" in entry:
        _nonempty_str(entry["description"], f"{field}.description", 1000)
    return entry


def _validate_interaction_mode(value: Any, field: str) -> None:
    mode = _require_obj(value, field)
    _check_keys(mode, field, allowed=("default", "mix"))
    if "default" in mode and mode["default"] not in INTERACTION_MODES:
        _fail(f"{field}.default", f"must be one of {', '.join(INTERACTION_MODES)}")
    if "mix" in mode:
        mix = _require_obj(mode["mix"], f"{field}.mix")
        keys = ("x_as_a_service", "collaboration", "facilitating")
        _check_keys(mix, f"{field}.mix", allowed=keys)
        effective = {"x_as_a_service": 80, "collaboration": 15, "facilitating": 5}
        for key, item in mix.items():
            if not _is_int(item) or not 0 <= item <= 100:
                _fail(f"{field}.mix.{key}", "must be an integer between 0 and 100")
            effective[key] = item
        if sum(effective.values()) != 100:
            _fail(f"{field}.mix", "percentages must sum to 100")


def _validate_role_entry(
    entry: Any,
    field: str,
    *,
    require_governance: bool = False,
    expected_governance: str | None = None,
    known_companies: set[str] | None = None,
) -> dict:
    entry = _require_obj(entry, field)
    _check_keys(
        entry,
        field,
        required=("name", "title", "identity_anchor"),
        allowed=ROLE_ENTRY_FIELDS,
    )
    _nonempty_str(entry["name"], f"{field}.name", 120)
    _nonempty_str(entry["title"], f"{field}.title", 120)
    _nonempty_str(entry["identity_anchor"], f"{field}.identity_anchor", 1000)
    if "interaction_mode" in entry:
        _validate_interaction_mode(entry["interaction_mode"], f"{field}.interaction_mode")
    if "notes" in entry:
        _nonempty_str(entry["notes"], f"{field}.notes", 1000)
    if "governance_role" in entry:
        role = entry["governance_role"]
        if role not in GOVERNANCE_ROLES:
            _fail(f"{field}.governance_role", f"must be one of {', '.join(GOVERNANCE_ROLES)}")
        if expected_governance is not None and role != expected_governance:
            _fail(f"{field}.governance_role", f"must be '{expected_governance}' for this role slot")
    elif require_governance:
        _fail(field, "missing required field 'governance_role'")
    if "capabilities" in entry:
        capabilities = entry["capabilities"]
        if not isinstance(capabilities, list) or len(capabilities) > 32:
            _fail(f"{field}.capabilities", "must be an array of at most 32 tags")
        seen: set[str] = set()
        for idx, tag in enumerate(capabilities):
            if not isinstance(tag, str) or not CAPABILITY_RE.fullmatch(tag):
                _fail(
                    f"{field}.capabilities[{idx}]",
                    "must be a capability tag like worker:code or lens:verdict_only",
                )
            if tag in seen:
                _fail(f"{field}.capabilities", f"duplicate tag {tag!r}")
            seen.add(tag)
    if "company" in entry:
        _slug(entry["company"], f"{field}.company")
        if known_companies is not None and entry["company"] not in known_companies:
            _fail(f"{field}.company", f"unknown company id {entry['company']!r}")
    return entry


def _validate_outreach_block(block: Any, field: str) -> None:
    block = _require_obj(block, field)
    _check_keys(block, field, allowed=OUTREACH_FIELDS)
    for key in ("briefing_mode", "chief"):
        if key in block:
            value = block[key]
            max_len = 64 if key == "briefing_mode" else 200
            if not isinstance(value, str):
                _fail(f"{field}.{key}", f"must be a string of at most {max_len} characters")
            _check_utf8(value, f"{field}.{key}")
            if len(value) > max_len:
                _fail(f"{field}.{key}", f"must be a string of at most {max_len} characters")
            if key == "briefing_mode" and value == "":
                _fail(f"{field}.{key}", "must be a non-empty string")
    for key in ("allow_cross_group_reach", "strict_workorder"):
        if key in block and not isinstance(block[key], bool):
            _fail(f"{field}.{key}", "must be a boolean")
    if "brief_quota_without_boss" in block:
        value = block["brief_quota_without_boss"]
        if not _is_int(value) or not 0 <= value <= 1000:
            _fail(f"{field}.brief_quota_without_boss", "must be an integer between 0 and 1000")
    for key in ("brief_template", "closing_hint_template", "closing_nudge_template"):
        if key in block:
            _nonempty_str(block[key], f"{field}.{key}", 4000)


def _validate_comm_block(block: Any, field: str) -> dict:
    block = _require_obj(block, field)
    _check_keys(block, field, allowed=COMM_FIELDS)
    normalized: dict = {}
    for key in ("cooldown_seconds", "dedupe_window_seconds", "rate_window_seconds"):
        if key not in block:
            continue
        value = block[key]
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            _fail(f"{field}.{key}", "must be a finite number of seconds")
        try:
            number = float(value)
        except (OverflowError, ValueError, TypeError):
            _fail(f"{field}.{key}", "must be a finite number of seconds")
        if not math.isfinite(number) or number < COMM_SECONDS_MIN or number > COMM_SECONDS_MAX:
            _fail(
                f"{field}.{key}",
                f"must be a finite number between {int(COMM_SECONDS_MIN)} and {int(COMM_SECONDS_MAX)} seconds",
            )
        normalized[key] = number
    if "max_calls_per_window" in block:
        value = block["max_calls_per_window"]
        if not _is_int(value) or not COMM_MAX_CALLS_MIN <= value <= COMM_MAX_CALLS_MAX:
            _fail(
                f"{field}.max_calls_per_window",
                f"must be an integer between {COMM_MAX_CALLS_MIN} and {COMM_MAX_CALLS_MAX}",
            )
        normalized["max_calls_per_window"] = value
    return normalized


def _role_capabilities(profile: dict, bot: str) -> list[str] | None:
    """Return merged capability tags for a bot/member key if declared, else None."""
    found = False
    caps: list[str] = []

    def collect(entry: Any) -> None:
        nonlocal found
        if not isinstance(entry, dict):
            return
        found = True
        for cap in entry.get("capabilities") or []:
            if cap not in caps:
                caps.append(cap)

    members = profile.get("members")
    if isinstance(members, dict) and bot in members:
        collect(members[bot])
    for slot in ("admin", "lead"):
        if slot == bot:
            collect(profile.get(slot))
    for mapping_name in ("workers", "lenses"):
        mapping = profile.get(mapping_name)
        if isinstance(mapping, dict) and bot in mapping:
            collect(mapping[bot])
    return caps if found else None


def _resolve_identities(profile: dict) -> tuple[str, str | None, list[dict], list[tuple[str, str]]]:
    """Resolve admin, optional lead, workers, and known lens bots from the profile."""
    admins: list[str] = []
    leads: list[str] = []
    workers_by_id: dict[str, list[str]] = {}
    lens_bots: list[tuple[str, str]] = []
    members = profile.get("members")
    if isinstance(members, dict):
        for key, entry in members.items():
            gov = entry.get("governance_role")
            if gov == "admin":
                admins.append(key)
            elif gov == "lead":
                leads.append(key)
            caps = entry.get("capabilities") or []
            if any(cap.startswith("worker:") for cap in caps):
                workers_by_id[key] = list(caps)
            if any(cap.startswith("lens:") for cap in caps):
                lens_bots.append((key, key))
    if "admin" in profile and "admin" not in admins:
        admins.append("admin")
    if "lead" in profile and "lead" not in leads:
        leads.append("lead")
    legacy_workers = profile.get("workers")
    if isinstance(legacy_workers, dict):
        for key, entry in legacy_workers.items():
            caps = list(entry.get("capabilities") or [])
            if key in workers_by_id:
                for cap in caps:
                    if cap not in workers_by_id[key]:
                        workers_by_id[key].append(cap)
            else:
                workers_by_id[key] = caps
    legacy_lenses = profile.get("lenses")
    if isinstance(legacy_lenses, dict):
        for key, entry in legacy_lenses.items():
            # A physical bot may hold both worker and lens roles in the legacy
            # shape too; its lens key/bot remains a known lens bot even when
            # the same key is also a worker id.
            if not any(existing == key for _, existing in lens_bots):
                lens_bots.append((key, key))
    if len(admins) != 1:
        _fail("team_profile", "exactly one admin identity is required")
    if len(leads) > 1:
        _fail("team_profile", "at most one lead identity is allowed")
    if not workers_by_id:
        _fail("team_profile.workers", "at least one worker identity is required")
    admin = admins[0]
    lead = leads[0] if leads else None
    if lead is not None and lead == admin:
        _fail("team_profile", "lead identity must differ from admin identity")
    workers = [
        {"id": wid, "capabilities": workers_by_id[wid]}
        for wid in sorted(workers_by_id)
    ]
    return admin, lead, workers, lens_bots


def _validate_blackboard_block(
    profile: dict,
    block: Any,
    *,
    admin: str,
    lead: str | None,
    lens_bots: list[tuple[str, str]],
) -> dict:
    field = "team_profile.blackboard"
    block = _require_obj(block, field)
    _check_keys(
        block,
        field,
        required=(
            "primary_group",
            "quiet_when_human_away",
            "terminal_brief_max_chars",
            "lenses",
            "transport",
        ),
    )
    _nonempty_str(block["primary_group"], f"{field}.primary_group", 200)
    if not isinstance(block["quiet_when_human_away"], bool):
        _fail(f"{field}.quiet_when_human_away", "must be a boolean")
    brief_max = block["terminal_brief_max_chars"]
    if not _is_int(brief_max) or brief_max < 1 or brief_max > 150:
        _fail(f"{field}.terminal_brief_max_chars", "must be an integer between 1 and 150")
    transport = _require_obj(block["transport"], f"{field}.transport")
    _check_keys(
        transport,
        f"{field}.transport",
        required=(
            "allow_message_bot_for_formal_deliverables",
            "allow_brief_in_pair_groups",
        ),
    )
    for key in (
        "allow_message_bot_for_formal_deliverables",
        "allow_brief_in_pair_groups",
    ):
        value = transport[key]
        if not isinstance(value, bool):
            _fail(f"{field}.transport.{key}", "must be a boolean")
        if value is True:
            _fail(f"{field}.transport.{key}", "must be false")

    lenses = block["lenses"]
    if not isinstance(lenses, dict) or len(lenses) < 1 or len(lenses) > 32:
        _fail(f"{field}.lenses", "must map 1..32 lens ids to lens configs")
    known_bots = {bot for _, bot in lens_bots}
    seen_ids: set[str] = set()
    normalized_lenses: list[dict] = []
    for lens_id, raw in lenses.items():
        _slug(lens_id, f"{field}.lenses key")
        if lens_id in seen_ids:
            _fail(f"{field}.lenses", "lens ids must be unique")
        seen_ids.add(lens_id)
        lf = f"{field}.lenses['{lens_id}']"
        lens = _require_obj(raw, lf)
        _check_keys(
            lens,
            lf,
            required=("bot", "scope_globs", "allowed_patch_globs"),
            optional=("mode", "rubric_path"),
        )
        bot = _slug(lens["bot"], f"{lf}.bot")
        if bot not in known_bots:
            _fail(f"{lf}.bot", f"unknown lens bot/member {bot!r}")
        caps = _role_capabilities(profile, bot) or []
        declared_modes = sorted(
            {LENS_CAPABILITY_MODES[cap] for cap in caps if cap in LENS_CAPABILITY_MODES}
        )
        explicit_mode = lens.get("mode")
        if explicit_mode is not None and explicit_mode not in MODES:
            _fail(f"{lf}.mode", "must be VERDICT_ONLY or DIRECT_PATCH")
        if explicit_mode is not None:
            mode = explicit_mode
            if caps and MODE_CAPABILITIES[mode] not in caps:
                _fail(f"{lf}.mode", f"bot {bot!r} lacks capability {MODE_CAPABILITIES[mode]!r}")
        elif len(declared_modes) == 1:
            mode = declared_modes[0]
        elif not declared_modes:
            _fail(f"{lf}.mode", f"cannot derive lens mode for bot {bot!r}; set mode explicitly")
        else:
            _fail(f"{lf}.mode", f"bot {bot!r} declares multiple lens modes; set mode explicitly")
        scope_globs = _validate_glob_list(
            lens["scope_globs"], f"{lf}.scope_globs", allow_empty=False
        )
        allowed_globs = _validate_glob_list(
            lens["allowed_patch_globs"], f"{lf}.allowed_patch_globs", allow_empty=True
        )
        if mode == "VERDICT_ONLY" and allowed_globs:
            _fail(f"{lf}.allowed_patch_globs", "must be empty for VERDICT_ONLY lenses")
        if mode == "DIRECT_PATCH" and not allowed_globs:
            _fail(f"{lf}.allowed_patch_globs", "must not be empty for DIRECT_PATCH lenses")
        if mode == "DIRECT_PATCH":
            for idx, pattern in enumerate(allowed_globs):
                if pattern not in DIRECT_PATCH_ALLOWED_GLOBS:
                    _fail(
                        f"{lf}.allowed_patch_globs[{idx}]",
                        "must be one of the low-risk DIRECT_PATCH allowlist: "
                        + ", ".join(DIRECT_PATCH_ALLOWED_GLOBS),
                    )
        out_lens = {
            "id": lens_id,
            "bot": bot,
            "mode": mode,
            "scope_globs": scope_globs,
            "allowed_patch_globs": allowed_globs,
        }
        if "rubric_path" in lens:
            validate_repo_path(lens["rubric_path"], f"{lf}.rubric_path")
            out_lens["rubric_path"] = lens["rubric_path"]
        normalized_lenses.append(out_lens)
    if not normalized_lenses:
        _fail(f"{field}.lenses", "must configure at least one lens")
    return {
        "primary_group": block["primary_group"],
        "governance": {
            "admin": admin,
            "mode": "mbe_with_lead" if lead is not None else "single_admin",
            "fallback_commander": "admin",
            "quiet_when_human_away": block["quiet_when_human_away"],
            "terminal_brief_max_chars": brief_max,
            **({"lead": lead} if lead is not None else {}),
        },
        "lenses": normalized_lenses,
        "transport": dict(transport),
    }


def _is_runtime_profile(profile: Any) -> bool:
    return (
        isinstance(profile, dict)
        and profile.get("runtime_schema") == RUNTIME_PROFILE_TAG
        and profile.get("schema") == TEAM_PROFILE_SCHEMA_ID
        and isinstance(profile.get("governance"), dict)
        and isinstance(profile.get("workers"), list)
        and isinstance(profile.get("lenses"), list)
        and isinstance(profile.get("transport"), dict)
    )


def governance_mode(profile: dict) -> str:
    """Derive the governance mode from lead presence, never a trusted field.

    Raw profiles count the legacy ``lead`` slot and any member with
    ``governance_role == "lead"`` (deduping the legacy key ``"lead"``).
    Runtime profiles derive the mode from ``governance.lead`` presence only.
    """
    if not isinstance(profile, dict):
        _fail("team_profile", "must be an object")
    if _is_runtime_profile(profile):
        governance = profile.get("governance")
        lead = governance.get("lead") if isinstance(governance, dict) else None
        if isinstance(lead, str) and lead.strip():
            return "mbe_with_lead"
        return "single_admin"
    lead_ids: set[str] = set()
    if "lead" in profile:
        legacy = profile["lead"]
        if not isinstance(legacy, dict):
            _fail("team_profile.lead", "must be an object")
        role = legacy.get("governance_role")
        if role is not None and role != "lead":
            _fail("team_profile.lead.governance_role", "must be 'lead'")
        lead_ids.add("lead")
    members = profile.get("members")
    if isinstance(members, dict):
        for key, entry in members.items():
            if not isinstance(entry, dict):
                continue
            role = entry.get("governance_role")
            if key == "lead" and role is not None and role != "lead" and "lead" in profile:
                _fail("team_profile", "conflicting lead identity declarations")
            if role == "lead":
                lead_ids.add(key)
    if len(lead_ids) > 1:
        _fail("team_profile", "at most one lead identity is allowed")
    return "mbe_with_lead" if lead_ids else "single_admin"


def validate_team_profile(
    profile: Any,
    *,
    allow_runtime: bool = True,
    require_blackboard: bool = True,
) -> dict:
    """Validate a shared team profile and return the normalized runtime view.

    ``require_blackboard=False`` is used by bpc.manage callers:
    the ``blackboard`` block may be absent, but when present it is always fully
    validated (cross-references, lens capabilities, global identifier
    uniqueness).  The blackboard runtime calls with the default ``True``.
    """
    if allow_runtime and _is_runtime_profile(profile):
        return profile
    profile = _require_obj(profile, "team_profile")
    _check_keys(profile, "team_profile", allowed=IDENTITY_ANCHOR_FIELDS)
    if profile.get("schema") != TEAM_PROFILE_SCHEMA_ID:
        _fail("team_profile.schema", f"must be {TEAM_PROFILE_SCHEMA_ID!r}")
    if "company" not in profile:
        _fail("team_profile", "missing required field 'company'")
    company = _validate_company(profile["company"], "team_profile.company")
    if "organization" in profile:
        _validate_company(profile["organization"], "team_profile.organization")
    known_companies = {company["id"]}
    if "companies" in profile:
        companies = profile["companies"]
        if not isinstance(companies, list) or len(companies) < 1:
            _fail("team_profile.companies", "must be a non-empty array")
        seen_ids: set[str] = set()
        active_match = False
        for idx, item in enumerate(companies):
            field = f"team_profile.companies[{idx}]"
            _validate_company(item, field)
            if item["id"] in seen_ids:
                _fail(field, f"duplicate company id {item['id']!r}")
            seen_ids.add(item["id"])
            if item["id"] == company["id"] and item["name"] == company["name"]:
                active_match = True
        known_companies |= seen_ids
        if not active_match:
            _fail(
                "team_profile.companies",
                "must include the active company (matching id and name)",
            )

    worktree_root = None
    if WORKTREE_ROOT_FIELD in profile:
        worktree_root = _validate_absolute_or_tilde_path(
            profile[WORKTREE_ROOT_FIELD], "team_profile.worktree_root"
        )
    projects = None
    if WORKTREE_PROJECTS_FIELD in profile:
        projects = _validate_worktree_projects(
            profile[WORKTREE_PROJECTS_FIELD], "team_profile.projects"
        )

    uses_members = "members" in profile
    if uses_members:
        members = _require_obj(profile["members"], "team_profile.members")
        if len(members) < 1:
            _fail("team_profile.members", "must contain at least one member")
        for key, entry in members.items():
            _slug(key, "team_profile.members key")
            _validate_role_entry(
                entry,
                f"team_profile.members['{key}']",
                require_governance=True,
                known_companies=known_companies,
            )
    if "admin" in profile:
        _validate_role_entry(
            profile["admin"],
            "team_profile.admin",
            expected_governance="admin",
            known_companies=known_companies,
        )
    elif not uses_members:
        _fail("team_profile", "missing required field 'admin'")
    if "lead" in profile:
        _validate_role_entry(
            profile["lead"],
            "team_profile.lead",
            expected_governance="lead",
            known_companies=known_companies,
        )
    if "workers" in profile:
        workers = _require_obj(profile["workers"], "team_profile.workers")
        if len(workers) < 1:
            _fail("team_profile.workers", "must contain at least one worker")
        for key, entry in workers.items():
            _slug(key, "team_profile.workers key")
            _validate_role_entry(
                entry,
                f"team_profile.workers['{key}']",
                expected_governance="member",
                known_companies=known_companies,
            )
    elif not uses_members:
        _fail("team_profile", "missing required field 'workers'")
    if "lenses" in profile:
        lenses = _require_obj(profile["lenses"], "team_profile.lenses")
        for key, entry in lenses.items():
            _slug(key, "team_profile.lenses key")
            _validate_role_entry(
                entry,
                f"team_profile.lenses['{key}']",
                expected_governance="member",
                known_companies=known_companies,
            )
    elif not uses_members:
        _fail("team_profile", "missing required field 'lenses'")
    if "outreach" in profile:
        _validate_outreach_block(profile["outreach"], "team_profile.outreach")
    comm = None
    if "comm" in profile:
        comm = _validate_comm_block(profile["comm"], "team_profile.comm")

    if "blackboard" not in profile:
        if require_blackboard:
            _fail(
                "team_profile",
                "missing required field 'blackboard' (required by blackboard runtime)",
            )
        return {
            "schema": TEAM_PROFILE_SCHEMA_ID,
            "governance": {"mode": governance_mode(profile)},
            "company": company,
            **({"organization": profile["organization"]} if "organization" in profile else {}),
            **({"companies": profile.get("companies", [])}),
            **({"outreach": profile["outreach"]} if "outreach" in profile else {}),
            **({"comm": comm} if comm is not None else {}),
            **({"worktree_root": worktree_root} if worktree_root is not None else {}),
            **({"projects": projects} if projects is not None else {}),
        }

    admin, lead, workers, lens_bots = _resolve_identities(profile)
    rb = _validate_blackboard_block(
        profile, profile["blackboard"], admin=admin, lead=lead, lens_bots=lens_bots
    )
    # Role/member identifiers share one global namespace. The same physical bot
    # may hold multiple roles (for example worker + lens), but its role entity
    # identifiers (admin, lead, worker ids, lens ids) must be globally unique.
    identifiers: list[tuple[str, str]] = [("admin", admin)]
    if lead is not None:
        identifiers.append(("lead", lead))
    identifiers.extend(("worker", worker["id"]) for worker in workers)
    identifiers.extend(("lens", lens["id"]) for lens in rb["lenses"])
    seen_identifiers: dict[str, str] = {}
    for kind, ident in identifiers:
        if ident in seen_identifiers:
            _fail(
                "team_profile.identities",
                f"duplicate role/member identifier {ident!r} used by "
                f"{seen_identifiers[ident]} and {kind}",
            )
        seen_identifiers[ident] = kind
    return {
        "schema": TEAM_PROFILE_SCHEMA_ID,
        "runtime_schema": RUNTIME_PROFILE_TAG,
        "primary_group": rb["primary_group"],
        "governance": rb["governance"],
        "workers": workers,
        "lenses": rb["lenses"],
        "transport": rb["transport"],
        "company": company,
        **({"organization": profile["organization"]} if "organization" in profile else {}),
        **({"companies": profile.get("companies", [])}),
        **({"outreach": profile["outreach"]} if "outreach" in profile else {}),
        **({"comm": comm} if comm is not None else {}),
        **({"worktree_root": worktree_root} if worktree_root is not None else {}),
        **({"projects": projects} if projects is not None else {}),
    }


def _strict_json_object(pairs: list[tuple[str, Any]]) -> dict:
    out: dict = {}
    for key, value in pairs:
        if key in out:
            raise ProfileValidationError(f"duplicate JSON key in team profile: {key!r}")
        out[key] = value
    return out


def load_team_profile(path: str | Path | None = None, *, required: bool = True) -> dict | None:
    """Load and validate the shared team profile; fail closed when required."""
    profile_path = (
        Path(path).expanduser() if path is not None else DEFAULT_TEAM_PROFILE_PATH
    )
    if not profile_path.is_file():
        if required:
            raise ProfileValidationError(f"team profile not found: {profile_path}")
        return None
    try:
        raw = profile_path.read_text(encoding="utf-8")
    except OSError as exc:
        raise ProfileValidationError(f"cannot read team profile {profile_path}: {exc}") from exc
    try:
        profile = json.loads(raw, object_pairs_hook=_strict_json_object)
    except json.JSONDecodeError as exc:
        raise ProfileValidationError(f"team profile is not valid JSON: {exc}") from exc
    return validate_team_profile(profile, allow_runtime=False)


def default_commander(profile: dict) -> str:
    """Return the default commander: configured lead, otherwise admin."""
    runtime = validate_team_profile(profile)
    lead = runtime["governance"].get("lead")
    return lead if lead is not None else runtime["governance"]["admin"]


def validate_identity(profile: dict, identity: Any) -> str:
    """Validate that an identity belongs to the profile; return it."""
    runtime = validate_team_profile(profile)
    if not isinstance(identity, str) or identity == "":
        raise ProfileAuthorizationError("identity must be a non-empty string")
    known = {runtime["governance"]["admin"]}
    lead = runtime["governance"].get("lead")
    if lead is not None:
        known.add(lead)
    known.update(worker["id"] for worker in runtime["workers"])
    known.update(lens["id"] for lens in runtime["lenses"])
    known.update(lens["bot"] for lens in runtime["lenses"])
    if identity not in known:
        raise ProfileAuthorizationError(f"unknown team identity: {identity}")
    return identity


def role_of(profile: dict, identity: Any) -> str | None:
    """Return 'admin', 'lead', or None for an identity."""
    runtime = validate_team_profile(profile)
    governance = runtime["governance"]
    if identity == governance["admin"]:
        return "admin"
    if governance.get("lead") is not None and identity == governance["lead"]:
        return "lead"
    return None


def authorize_action(
    profile: dict,
    actor_id: Any,
    action: Any,
    control: dict | None = None,
) -> bool:
    """Authorize an action using commander-first task-control semantics."""
    runtime = validate_team_profile(profile)
    if not isinstance(action, str) or action not in (LEAD_ACTIONS | ADMIN_ACTIONS):
        raise ProfileValidationError(f"unknown authorization action: {action!r}")
    if not isinstance(actor_id, str) or actor_id == "":
        raise ProfileAuthorizationError("actor_id must be a non-empty string")
    governance = runtime["governance"]
    if actor_id == governance["admin"]:
        role = "admin"
    elif governance.get("lead") is not None and actor_id == governance["lead"]:
        role = "lead"
    else:
        raise ProfileAuthorizationError(f"actor {actor_id} is not admin or lead")
    lead = governance.get("lead")

    if action in LEAD_ACTIONS:
        if control is not None:
            commander = control.get("commander_id") if isinstance(control, dict) else None
            if not isinstance(control, dict) or commander != actor_id:
                raise ProfileAuthorizationError(
                    f"{role} {actor_id} is not the current commander "
                    f"({commander!r}) for {action}"
                )
            return True
        if role == "lead":
            return True
        if lead is None:
            return True
        raise ProfileAuthorizationError(
            f"admin {actor_id} cannot perform lead action {action} while an "
            "active lead exists without an explicit control handoff"
        )

    if role == "admin":
        return True
    if action in EMERGENCY_ADMIN_ACTIONS:
        raise ProfileAuthorizationError(
            f"lead {actor_id} cannot perform emergency admin action {action}"
        )
    raise ProfileAuthorizationError(f"lead {actor_id} cannot perform admin action {action}")
