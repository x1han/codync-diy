#!/usr/bin/env python3
"""bpc.manage: standing-instruction and rules compiler for Codync bots.

Pure Python 3.12 standard library. The compiler validates a team profile and
one bot manifest, resolves fragments and locked sections, renders the standing
instructions deterministically, and compares or deploys them only through the
host's public HTTP API (updateBot).

Exit codes:
  0  success (warnings allowed)
  1  deterministic validation failure or conflict
  2  undecidable input, malformed metadata, or unreadable live state
"""

from __future__ import annotations

import argparse
import difflib
import hashlib
import http.client
import json
import os
import re
import secrets
import sqlite3
import stat
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from pathlib import Path

SCHEMA_ID = "bpc.manage/v1"
ROLE_KINDS = ("admin", "lead", "worker", "lens")
MANIFEST_ROLES = ("admin", "lead", "worker", "lens", "member")
GOVERNANCE_ROLES = ("admin", "lead", "member")
MODE_NAMES = ("x-as-a-service", "collaboration", "facilitating")
MIX_KEYS = ("x_as_a_service", "collaboration", "facilitating")
DEFAULT_MIX = {"x_as_a_service": 80, "collaboration": 15, "facilitating": 5}
DEFAULT_WARN_CHARS = 2600
DEFAULT_MAX_CHARS = 3800
APPLY_HARD_MAX_CHARS = 3800
HOST_UPDATEBOT_LIMIT = 4000
DEFAULT_PORT = 19222
UPDATE_METHOD = "updateBot"
UPDATE_TIMEOUT = 30

WHITELIST = (
    "organization.id",
    "organization.name",
    "company.id",
    "company.name",
    "bot.id",
    "bot.name",
    "bot.governance_role",
    "bot.capabilities",
    "role.kind",
    "role.key",
    "role.title",
    "identity.anchor",
    "interaction.mode",
    "interaction.mix",
)

SCRIPT_PATH = Path(__file__).resolve()
EXTENSION_ROOT = SCRIPT_PATH.parents[1]
REPO_ROOT = SCRIPT_PATH.parents[3]

SLUG_RE = re.compile(r"[a-z0-9][a-z0-9-]{1,47}")
SECTION_ID_RE = re.compile(r"[a-z0-9][a-z0-9-]{0,47}")
ADDRESS_RE = re.compile(r"[a-z0-9][a-z0-9-]{0,47}(#[a-z0-9][a-z0-9-]{0,47})?")
FRAGMENT_REF_RE = re.compile(
    r"(builtin|local):(?!.*\.\.)(?!.*//)[A-Za-z0-9][A-Za-z0-9._/-]*(#[a-z0-9][a-z0-9-]{0,47})?"
)
CAPABILITY_RE = re.compile(r"^(worker|lens):[a-z0-9][a-z0-9_-]{0,47}$")
ON_DEMAND_SUBDIR = Path("bpc.manage") / "on_demand"
OUTREACH_POLICY_FIELDS = (
    "briefing_mode",
    "chief",
    "allow_cross_group_reach",
    "brief_quota_without_boss",
    "strict_workorder",
    "brief_template",
    "closing_hint_template",
    "closing_nudge_template",
)
HARD_RED_LINES_SECTION = "hard-red-lines"
HEADING_RE = re.compile(r"^(#{1,6})\s+(.+?)\s*$")
OPEN_SECTION_RE = re.compile(r"^<!--\s*bpc\.manage:section\s+(.*?)\s*-->$")
CLOSE_SECTION_RE = re.compile(r"^<!--\s*/bpc\.manage:section\s*-->$")
FRONT_MATTER_LINE_RE = re.compile(r"^([A-Za-z_][A-Za-z0-9_-]*)\s*:\s*(.*?)\s*$")


class BpcError(Exception):
    """A controlled failure carrying the SPEC exit code."""

    def __init__(self, code: int, message: str):
        super().__init__(message)
        self.code = code
        self.message = message


def is_int(value) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def canonical(value) -> str:
    return json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":"))


def sha256_text(text: str) -> str:
    try:
        data = text.encode("utf-8")
    except UnicodeEncodeError:
        raise BpcError(
            1, "text contains an unpaired surrogate and is not valid UTF-8"
        )
    return hashlib.sha256(data).hexdigest()


def resolve_path_checked(path, label: str) -> Path:
    """Resolve a path into a controlled failure instead of a raw traceback."""
    candidate = Path(path)
    try:
        return candidate.resolve()
    except (RuntimeError, OSError) as error:
        raise BpcError(2, f"cannot resolve {label} path ({candidate}): {error}")


# --- JSON schema validation (stdlib only, matching schema/*.json) -----------


def check_dict(value, where: str) -> dict:
    if not isinstance(value, dict):
        raise BpcError(1, f"{where}: expected JSON object")
    return value


def check_keys(obj: dict, allowed, required, where: str) -> None:
    for key in required:
        if key not in obj:
            raise BpcError(1, f"{where}: missing required field '{key}'")
    for key in obj:
        if key not in allowed:
            raise BpcError(1, f"{where}: unknown field '{key}'")


def check_string(value, where: str, min_len: int = 1, max_len: int | None = None) -> str:
    if not isinstance(value, str):
        raise BpcError(1, f"{where}: expected string")
    try:
        value.encode("utf-8")
    except UnicodeEncodeError:
        raise BpcError(
            1,
            f"{where}: string contains an unpaired surrogate and is not valid UTF-8",
        )
    if len(value) < min_len:
        raise BpcError(1, f"{where}: string is too short (minimum {min_len})")
    if max_len is not None and len(value) > max_len:
        raise BpcError(1, f"{where}: string is too long (maximum {max_len})")
    return value


def check_slug(value, where: str) -> str:
    if not isinstance(value, str) or not SLUG_RE.fullmatch(value):
        raise BpcError(
            1,
            f"{where}: must be a slug (2-48 lowercase ASCII letters, digits, or hyphens)",
        )
    return value


def check_fragment_ref(value, where: str) -> str:
    if not isinstance(value, str) or not FRAGMENT_REF_RE.fullmatch(value):
        raise BpcError(1, f"{where}: invalid fragment reference {value!r}")
    return value


def check_address(value, where: str) -> str:
    if not isinstance(value, str) or not ADDRESS_RE.fullmatch(value):
        raise BpcError(1, f"{where}: invalid address {value!r}")
    return value


def validate_interaction_mode(mode, where: str, check_sum: bool = True) -> None:
    check_dict(mode, where)
    check_keys(mode, {"default", "mix"}, (), where)
    if "default" in mode and mode["default"] not in MODE_NAMES:
        raise BpcError(1, f"{where}.default: must be one of {', '.join(MODE_NAMES)}")
    if "mix" in mode:
        mix = check_dict(mode["mix"], f"{where}.mix")
        check_keys(mix, set(MIX_KEYS), (), f"{where}.mix")
        for key in MIX_KEYS:
            if key in mix:
                value = mix[key]
                if not is_int(value) or not 0 <= value <= 100:
                    raise BpcError(
                        1, f"{where}.mix.{key}: must be an integer between 0 and 100"
                    )
        if check_sum:
            effective = dict(DEFAULT_MIX)
            effective.update(mix)
            total = sum(effective.values())
            if total != 100:
                raise BpcError(
                    1, f"{where}.mix: percentages must sum to 100 (got {total})"
                )


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def check_capability(value, where: str) -> str:
    if not isinstance(value, str) or not CAPABILITY_RE.fullmatch(value):
        raise BpcError(
            1,
            f"{where}: must be a capability tag like worker:code or lens:verdict_only",
        )
    return value


def validate_company_entry(obj, where: str) -> None:
    company = check_dict(obj, where)
    check_keys(company, {"id", "name", "description"}, ("id", "name"), where)
    check_slug(company["id"], f"{where}.id")
    check_string(company["name"], f"{where}.name", 1, 200)
    if "description" in company:
        check_string(company["description"], f"{where}.description", 1, 1000)


def validate_role_entry(
    entry,
    where: str,
    *,
    require_governance: bool = False,
    expected_governance: str | None = None,
    known_companies: set[str] | None = None,
) -> None:
    check_dict(entry, where)
    check_keys(
        entry,
        {
            "name",
            "title",
            "identity_anchor",
            "interaction_mode",
            "notes",
            "governance_role",
            "capabilities",
            "company",
        },
        ("name", "title", "identity_anchor"),
        where,
    )
    check_string(entry["name"], f"{where}.name", 1, 120)
    check_string(entry["title"], f"{where}.title", 1, 120)
    check_string(entry["identity_anchor"], f"{where}.identity_anchor", 1, 1000)
    if "interaction_mode" in entry:
        validate_interaction_mode(entry["interaction_mode"], f"{where}.interaction_mode")
    if "notes" in entry:
        check_string(entry["notes"], f"{where}.notes", 1, 1000)
    if "governance_role" in entry:
        role = entry["governance_role"]
        if role not in GOVERNANCE_ROLES:
            raise BpcError(
                1,
                f"{where}.governance_role: must be one of {', '.join(GOVERNANCE_ROLES)}",
            )
        if expected_governance is not None and role != expected_governance:
            raise BpcError(
                1,
                f"{where}.governance_role: must be '{expected_governance}' for this role slot",
            )
    elif require_governance:
        raise BpcError(1, f"{where}: missing required field 'governance_role'")
    if "capabilities" in entry:
        capabilities = entry["capabilities"]
        if not isinstance(capabilities, list) or len(capabilities) > 32:
            raise BpcError(1, f"{where}.capabilities: must be an array of at most 32 tags")
        seen = set()
        for index, tag in enumerate(capabilities):
            check_capability(tag, f"{where}.capabilities[{index}]")
            if tag in seen:
                raise BpcError(1, f"{where}.capabilities: duplicate tag {tag!r}")
            seen.add(tag)
    if "company" in entry:
        check_slug(entry["company"], f"{where}.company")
        if known_companies is not None and entry["company"] not in known_companies:
            raise BpcError(
                1,
                f"{where}.company: unknown company id {entry['company']!r}",
            )


def validate_outreach_block(block, where: str) -> None:
    check_dict(block, where)
    check_keys(block, set(OUTREACH_POLICY_FIELDS), (), where)
    for key in ("briefing_mode", "chief"):
        if key in block:
            value = block[key]
            if not isinstance(value, str):
                raise BpcError(1, f"{where}.{key}: expected string")
            try:
                value.encode("utf-8")
            except UnicodeEncodeError:
                raise BpcError(
                    1,
                    f"{where}.{key}: string contains an unpaired surrogate and is not valid UTF-8",
                )
            if key == "briefing_mode":
                check_string(value, f"{where}.{key}", 1, 64)
            else:
                check_string(value, f"{where}.{key}", 0, 200)
    for key in ("allow_cross_group_reach", "strict_workorder"):
        if key in block and not isinstance(block[key], bool):
            raise BpcError(1, f"{where}.{key}: expected boolean")
    if "brief_quota_without_boss" in block:
        value = block["brief_quota_without_boss"]
        if not is_int(value) or not 0 <= value <= 1000:
            raise BpcError(
                1,
                f"{where}.brief_quota_without_boss: must be an integer between 0 and 1000",
            )
    for key in ("brief_template", "closing_hint_template", "closing_nudge_template"):
        if key in block:
            check_string(block[key], f"{where}.{key}", 1, 4000)


def _validate_bb_glob_list(value, where, *, allow_empty):
    if not isinstance(value, list):
        raise BpcError(1, f"{where}: must be an array")
    if not allow_empty and len(value) < 1:
        raise BpcError(1, f"{where}: must not be empty")
    if len(value) > 128:
        raise BpcError(1, f"{where}: must have at most 128 items")
    seen = set()
    for index, item in enumerate(value):
        item_where = f"{where}[{index}]"
        if not isinstance(item, str) or not item or len(item) > 500:
            raise BpcError(1, f"{item_where}: must be a non-empty string")
        if (
            item.startswith("/")
            or re.match(r"^[A-Za-z]:", item)
            or "\\" in item
            or "\x00" in item
            or "//" in item
            or item.endswith("/")
            or ".." in item.split("/")
            or "." in item.split("/")
        ):
            raise BpcError(1, f"{item_where}: invalid repository-relative glob")
        if item in seen:
            raise BpcError(1, f"{where}: items must be unique")
        seen.add(item)


def validate_blackboard_block(block, where: str) -> None:
    block = check_dict(block, where)
    check_keys(
        block,
        {
            "primary_group",
            "quiet_when_human_away",
            "terminal_brief_max_chars",
            "lenses",
            "transport",
        },
        (
            "primary_group",
            "quiet_when_human_away",
            "terminal_brief_max_chars",
            "lenses",
            "transport",
        ),
        where,
    )
    check_string(block["primary_group"], f"{where}.primary_group", 1, 200)
    if not isinstance(block["quiet_when_human_away"], bool):
        raise BpcError(1, f"{where}.quiet_when_human_away: expected boolean")
    brief_max = block["terminal_brief_max_chars"]
    if not is_int(brief_max) or not 1 <= brief_max <= 150:
        raise BpcError(
            1,
            f"{where}.terminal_brief_max_chars: must be an integer between 1 and 150",
        )
    transport = check_dict(block["transport"], f"{where}.transport")
    check_keys(
        transport,
        {
            "allow_message_bot_for_formal_deliverables",
            "allow_brief_in_pair_groups",
        },
        (
            "allow_message_bot_for_formal_deliverables",
            "allow_brief_in_pair_groups",
        ),
        f"{where}.transport",
    )
    for key in (
        "allow_message_bot_for_formal_deliverables",
        "allow_brief_in_pair_groups",
    ):
        if transport[key] is not False:
            raise BpcError(1, f"{where}.transport.{key}: must be false")
    lenses = check_dict(block["lenses"], f"{where}.lenses")
    if not 1 <= len(lenses) <= 32:
        raise BpcError(1, f"{where}.lenses: must map 1..32 lens ids")
    for lens_id, lens in lenses.items():
        check_slug(lens_id, f"{where}.lenses key")
        lw = f"{where}.lenses['{lens_id}']"
        lens = check_dict(lens, lw)
        check_keys(
            lens,
            {"bot", "mode", "scope_globs", "allowed_patch_globs", "rubric_path"},
            ("bot", "scope_globs", "allowed_patch_globs"),
            lw,
        )
        check_slug(lens["bot"], f"{lw}.bot")
        mode = lens.get("mode")
        if mode is not None and mode not in ("VERDICT_ONLY", "DIRECT_PATCH"):
            raise BpcError(1, f"{lw}.mode: must be VERDICT_ONLY or DIRECT_PATCH")
        scope = lens["scope_globs"]
        allowed = lens["allowed_patch_globs"]
        _validate_bb_glob_list(scope, f"{lw}.scope_globs", allow_empty=False)
        _validate_bb_glob_list(allowed, f"{lw}.allowed_patch_globs", allow_empty=True)
        if mode == "VERDICT_ONLY" and allowed:
            raise BpcError(1, f"{lw}.allowed_patch_globs: must be empty for VERDICT_ONLY lenses")
        if mode == "DIRECT_PATCH" and not allowed:
            raise BpcError(1, f"{lw}.allowed_patch_globs: must not be empty for DIRECT_PATCH lenses")
        if "rubric_path" in lens:
            rubric = lens["rubric_path"]
            if (
                not isinstance(rubric, str)
                or not rubric
                or len(rubric) > 1000
                or rubric.startswith("/")
                or re.match(r"^[A-Za-z]:", rubric)
                or "\\" in rubric
                or "\x00" in rubric
                or "//" in rubric
                or rubric.endswith("/")
                or ".." in rubric.split("/")
            ):
                raise BpcError(1, f"{lw}.rubric_path: invalid repository-relative path")


def validate_profile(profile) -> None:
    check_dict(profile, "team_profile")
    check_keys(
        profile,
        {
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
        },
        ("schema",),
        "team_profile",
    )
    if profile["schema"] != SCHEMA_ID:
        raise BpcError(1, f"team_profile.schema: must be '{SCHEMA_ID}'")
    if "company" not in profile:
        raise BpcError(1, "team_profile: missing required field 'company'")
    validate_company_entry(profile["company"], "team_profile.company")
    if "organization" in profile:
        validate_company_entry(profile["organization"], "team_profile.organization")
    known_companies = {profile["company"]["id"]}
    if "companies" in profile:
        companies = profile["companies"]
        if not isinstance(companies, list) or len(companies) < 1:
            raise BpcError(1, "team_profile.companies: must be a non-empty array")
        seen_ids = set()
        active_match = False
        for index, item in enumerate(companies):
            where = f"team_profile.companies[{index}]"
            validate_company_entry(item, where)
            if item["id"] in seen_ids:
                raise BpcError(1, f"{where}.id: duplicate company id {item['id']!r}")
            seen_ids.add(item["id"])
            if (
                item["id"] == profile["company"]["id"]
                and item["name"] == profile["company"]["name"]
            ):
                active_match = True
        known_companies |= seen_ids
        if not active_match:
            raise BpcError(
                1,
                "team_profile.companies: must include the active company (matching id and name)",
            )

    uses_members = "members" in profile
    if uses_members:
        members = check_dict(profile["members"], "team_profile.members")
        if len(members) < 1:
            raise BpcError(1, "team_profile.members: must contain at least one member")
        for key, entry in members.items():
            check_slug(key, "team_profile.members key")
            validate_role_entry(
                entry,
                f"team_profile.members['{key}']",
                require_governance=True,
                known_companies=known_companies,
            )
    if "admin" in profile:
        validate_role_entry(
            profile["admin"],
            "team_profile.admin",
            expected_governance="admin",
            known_companies=known_companies,
        )
    elif not uses_members:
        raise BpcError(1, "team_profile: missing required field 'admin'")
    if "lead" in profile:
        validate_role_entry(
            profile["lead"],
            "team_profile.lead",
            expected_governance="lead",
            known_companies=known_companies,
        )
    if "workers" in profile:
        workers = check_dict(profile["workers"], "team_profile.workers")
        if len(workers) < 1:
            raise BpcError(1, "team_profile.workers: must contain at least one worker")
        for key, entry in workers.items():
            check_slug(key, "team_profile.workers key")
            validate_role_entry(
                entry,
                f"team_profile.workers['{key}']",
                expected_governance="member",
                known_companies=known_companies,
            )
    elif not uses_members:
        raise BpcError(1, "team_profile: missing required field 'workers'")
    if "lenses" in profile:
        lenses = check_dict(profile["lenses"], "team_profile.lenses")
        for key, entry in lenses.items():
            check_slug(key, "team_profile.lenses key")
            validate_role_entry(
                entry,
                f"team_profile.lenses['{key}']",
                expected_governance="member",
                known_companies=known_companies,
            )
    elif not uses_members:
        raise BpcError(1, "team_profile: missing required field 'lenses'")
    if "outreach" in profile:
        validate_outreach_block(profile["outreach"], "team_profile.outreach")
    if "blackboard" in profile:
        validate_blackboard_block(profile["blackboard"], "team_profile.blackboard")


def validate_manifest(manifest) -> None:
    check_dict(manifest, "manifest")
    check_keys(
        manifest,
        {
            "schema",
            "id",
            "company",
            "role",
            "interaction_mode",
            "includes",
            "on_demand",
            "on_demand_install_root",
            "policy",
            "overrides",
            "budget",
            "deploy",
        },
        ("schema", "id", "company", "role", "includes", "deploy"),
        "manifest",
    )
    if manifest["schema"] != SCHEMA_ID:
        raise BpcError(1, f"manifest.schema: must be '{SCHEMA_ID}'")
    check_slug(manifest["id"], "manifest.id")
    check_slug(manifest["company"], "manifest.company")
    if manifest["role"] not in MANIFEST_ROLES:
        raise BpcError(1, f"manifest.role: must be one of {', '.join(MANIFEST_ROLES)}")
    if "interaction_mode" in manifest:
        validate_interaction_mode(
            manifest["interaction_mode"], "manifest.interaction_mode", check_sum=False
        )
    if "policy" in manifest:
        check_fragment_ref(manifest["policy"], "manifest.policy")
    if "on_demand_install_root" in manifest:
        check_string(
            manifest["on_demand_install_root"], "manifest.on_demand_install_root", 1, 1000
        )
        if "{{" in manifest["on_demand_install_root"] or "}}" in manifest["on_demand_install_root"]:
            raise BpcError(
                1,
                "manifest.on_demand_install_root: variable syntax is not allowed",
            )

    includes = manifest["includes"]
    if not isinstance(includes, list):
        raise BpcError(1, "manifest.includes: must be an array")
    if manifest["role"] != "member" and len(includes) < 1:
        raise BpcError(1, "manifest.includes: must be a non-empty array")
    seen_includes = set()
    for index, ref in enumerate(includes):
        check_fragment_ref(ref, f"manifest.includes[{index}]")
        if ref in seen_includes:
            raise BpcError(1, f"manifest.includes[{index}]: duplicate item {ref!r}")
        seen_includes.add(ref)

    on_demand = manifest.get("on_demand", [])
    if not isinstance(on_demand, list):
        raise BpcError(1, "manifest.on_demand: expected array")
    seen_on_demand = set()
    seen_on_demand_ids = set()
    for index, entry in enumerate(on_demand):
        where = f"manifest.on_demand[{index}]"
        check_dict(entry, where)
        check_keys(entry, {"id", "ref", "triggers", "summary"}, ("id", "ref", "triggers"), where)
        check_slug(entry["id"], f"{where}.id")
        if entry["id"] in seen_on_demand_ids:
            raise BpcError(1, f"{where}.id: duplicate on_demand id {entry['id']!r}")
        seen_on_demand_ids.add(entry["id"])
        check_fragment_ref(entry["ref"], f"{where}.ref")
        for field in ("id", "ref", "summary"):
            if field in entry and isinstance(entry[field], str):
                if "{{" in entry[field] or "}}" in entry[field]:
                    raise BpcError(
                        1, f"{where}.{field}: variable syntax is not allowed in pointer text"
                    )
        triggers = entry["triggers"]
        if not isinstance(triggers, list) or not 1 <= len(triggers) <= 32:
            raise BpcError(1, f"{where}.triggers: must contain 1 to 32 strings")
        seen_triggers = set()
        for t_index, trigger in enumerate(triggers):
            check_string(trigger, f"{where}.triggers[{t_index}]", 1, 120)
            if "{{" in trigger or "}}" in trigger:
                raise BpcError(
                    1, f"{where}.triggers[{t_index}]: variable syntax is not allowed in pointer text"
                )
            if trigger in seen_triggers:
                raise BpcError(1, f"{where}.triggers: duplicate trigger {trigger!r}")
            seen_triggers.add(trigger)
        if "summary" in entry:
            check_string(entry["summary"], f"{where}.summary", 1, 400)
        key = canonical(entry)
        if key in seen_on_demand:
            raise BpcError(1, f"{where}: duplicate on_demand entry")
        seen_on_demand.add(key)

    overrides = manifest.get("overrides", [])
    if not isinstance(overrides, list):
        raise BpcError(1, "manifest.overrides: expected array")
    for index, entry in enumerate(overrides):
        where = f"manifest.overrides[{index}]"
        check_dict(entry, where)
        check_keys(entry, {"target", "with", "reason"}, ("target", "with", "reason"), where)
        check_address(entry["target"], f"{where}.target")
        check_fragment_ref(entry["with"], f"{where}.with")
        check_string(entry["reason"], f"{where}.reason", 1, 500)
        if not entry["reason"].strip():
            raise BpcError(1, f"{where}.reason: must not be blank")

    budget = manifest.get("budget", {})
    check_dict(budget, "manifest.budget")
    check_keys(budget, {"warn_chars", "max_chars"}, (), "manifest.budget")
    for key in ("warn_chars", "max_chars"):
        if key in budget:
            value = budget[key]
            if not is_int(value) or not 1 <= value <= 3800:
                raise BpcError(
                    1, f"manifest.budget.{key}: must be an integer between 1 and 3800"
                )
    warn_chars = budget.get("warn_chars", DEFAULT_WARN_CHARS)
    max_chars = budget.get("max_chars", DEFAULT_MAX_CHARS)
    if warn_chars > max_chars:
        raise BpcError(
            1,
            f"manifest.budget: warn_chars ({warn_chars}) must not exceed max_chars ({max_chars})",
        )

    deploy = check_dict(manifest["deploy"], "manifest.deploy")
    check_keys(deploy, {"target", "via"}, ("target",), "manifest.deploy")
    check_string(deploy["target"], "manifest.deploy.target", 1, 200)
    if "via" in deploy and deploy["via"] != UPDATE_METHOD:
        raise BpcError(
            1, f"manifest.deploy.via: must be '{UPDATE_METHOD}' (private APIs are forbidden)"
        )


# --- interaction mode resolution ---------------------------------------------


def resolve_interaction(manifest: dict, role_entry: dict) -> dict:
    layers = []
    if manifest.get("interaction_mode") is not None:
        layers.append(manifest["interaction_mode"])
    if role_entry.get("interaction_mode") is not None:
        layers.append(role_entry["interaction_mode"])
    default_mode = "x-as-a-service"
    for layer in layers:
        if "default" in layer:
            default_mode = layer["default"]
            break
    mix = dict(DEFAULT_MIX)
    # Lower layers apply first; manifest keys override individual percentage keys.
    for layer in reversed(layers):
        if "mix" in layer:
            mix.update(layer["mix"])
    total = sum(mix.values())
    if total != 100:
        raise BpcError(
            1, f"interaction mix percentages must sum to 100 (got {total})"
        )
    return {"default": default_mode, "mix": mix}


def scan_profile_source_values(profile: dict) -> None:
    """Reject variable syntax in every injected source value."""
    def check_value(value, where):
        if isinstance(value, str) and ("{{" in value or "}}" in value):
            raise BpcError(
                1, f"{where}: source value must not contain '{{{{' or '}}}}'"
            )

    check_value(profile["company"]["id"], "team_profile.company.id")
    check_value(profile["company"]["name"], "team_profile.company.name")
    if "organization" in profile:
        check_value(profile["organization"]["id"], "team_profile.organization.id")
        check_value(profile["organization"]["name"], "team_profile.organization.name")
    for index, item in enumerate(profile.get("companies", [])):
        check_value(item["id"], f"team_profile.companies[{index}].id")
        check_value(item["name"], f"team_profile.companies[{index}].name")
    entries = []
    if "admin" in profile:
        entries.append(("team_profile.admin", profile["admin"]))
    if "lead" in profile:
        entries.append(("team_profile.lead", profile["lead"]))
    entries += [(f"team_profile.workers['{k}']", v) for k, v in profile.get("workers", {}).items()]
    entries += [(f"team_profile.lenses['{k}']", v) for k, v in profile.get("lenses", {}).items()]
    entries += [(f"team_profile.members['{k}']", v) for k, v in profile.get("members", {}).items()]
    for where, entry in entries:
        for field in ("name", "title", "identity_anchor"):
            check_value(entry[field], f"{where}.{field}")


def select_role_binding(profile: dict, manifest: dict) -> dict:
    """Resolve the role entry, governance role, capabilities, and templates."""
    role_kind = manifest["role"]
    manifest_id = manifest["id"]
    members = profile.get("members", {}) or {}

    def member_for(expected_governance, capability_prefix=None):
        entry = members.get(manifest_id)
        if not isinstance(entry, dict):
            return None
        if entry.get("governance_role") != expected_governance:
            return None
        if capability_prefix is not None and not any(
            tag.startswith(capability_prefix) for tag in entry.get("capabilities", [])
        ):
            return None
        return entry

    inferred = "member"
    allowed_templates = {role_kind} if role_kind != "member" else set()
    if role_kind == "admin":
        if "admin" in profile:
            role_key, role_entry, inferred = "admin", profile["admin"], "admin"
        else:
            entry = member_for("admin")
            if entry is None:
                raise BpcError(
                    1,
                    f"team_profile.admin is missing and no member '{manifest_id}' has governance_role 'admin'",
                )
            role_key, role_entry, inferred = manifest_id, entry, "admin"
        allowed_templates = {"admin"}
    elif role_kind == "lead":
        if "lead" in profile:
            role_key, role_entry, inferred = "lead", profile["lead"], "lead"
        else:
            entry = member_for("lead")
            if entry is None:
                raise BpcError(
                    1, "optional role 'lead' is not configured in team_profile"
                )
            role_key, role_entry, inferred = manifest_id, entry, "lead"
        allowed_templates = {"lead"}
    elif role_kind == "worker":
        workers = profile.get("workers", {}) or {}
        if manifest_id in workers:
            role_key, role_entry, inferred = manifest_id, workers[manifest_id], "member"
        elif manifest_id in profile.get("lenses", {}) or manifest_id not in members:
            raise BpcError(
                1,
                f"role binding 'worker' is missing team_profile.workers['{manifest_id}']",
            )
        else:
            entry = member_for("member", "worker:")
            if entry is None:
                raise BpcError(
                    1,
                    f"role binding 'worker' is missing team_profile.workers['{manifest_id}']",
                )
            role_key, role_entry, inferred = manifest_id, entry, "member"
        allowed_templates = {"worker"}
    elif role_kind == "lens":
        lenses = profile.get("lenses", {}) or {}
        if manifest_id in lenses:
            role_key, role_entry, inferred = manifest_id, lenses[manifest_id], "member"
        elif manifest_id in profile.get("workers", {}) or manifest_id not in members:
            raise BpcError(
                1,
                f"role binding 'lens' is missing team_profile.lenses['{manifest_id}']",
            )
        else:
            entry = member_for("member", "lens:")
            if entry is None:
                raise BpcError(
                    1,
                    f"role binding 'lens' is missing team_profile.lenses['{manifest_id}']",
                )
            role_key, role_entry, inferred = manifest_id, entry, "member"
        allowed_templates = {"lens"}
    else:
        if manifest_id not in members:
            raise BpcError(
                1,
                f"role binding 'member' is missing team_profile.members['{manifest_id}']",
            )
        role_key, role_entry = manifest_id, members[manifest_id]
        inferred = role_entry["governance_role"]
        capabilities = role_entry.get("capabilities", [])
        if inferred == "admin":
            allowed_templates = {"admin"}
        elif inferred == "lead":
            allowed_templates = {"lead"}
        else:
            has_worker = any(tag.startswith("worker:") for tag in capabilities)
            has_lens = any(tag.startswith("lens:") for tag in capabilities)
            if has_worker:
                allowed_templates.add("worker")
            if has_lens:
                allowed_templates.add("lens")
            if not allowed_templates:
                raise BpcError(
                    1,
                    f"member '{manifest_id}' has no worker:* or lens:* capability to select a role template",
                )
    if role_entry.get("company") and role_entry["company"] != manifest["company"]:
        raise BpcError(
            1,
            f"role entry company '{role_entry['company']}' does not match manifest.company '{manifest['company']}'",
        )
    governance_role = role_entry.get("governance_role", inferred)
    capabilities = list(role_entry.get("capabilities", []))
    default_template = "admin" if "admin" in allowed_templates and role_kind == "member" else None
    if role_kind == "member":
        if governance_role == "admin":
            default_template = "admin"
        elif governance_role == "lead":
            default_template = "lead"
        else:
            default_template = "worker" if "worker" in allowed_templates else "lens"
    else:
        default_template = role_kind
    return {
        "role_key": role_key,
        "role_entry": role_entry,
        "governance_role": governance_role,
        "capabilities": capabilities,
        "allowed_templates": allowed_templates,
        "default_template": default_template,
    }


def build_variables(
    profile: dict,
    manifest: dict,
    role_entry: dict,
    role_key: str,
    interaction: dict,
    binding: dict,
) -> dict:
    mix = interaction["mix"]
    mix_text = (
        f"x-as-a-service {mix['x_as_a_service']}% / "
        f"collaboration {mix['collaboration']}% / "
        f"facilitating {mix['facilitating']}%"
    )
    organization = profile.get("organization") or profile["company"]
    capabilities = binding["capabilities"]
    values = {
        "organization.id": organization["id"],
        "organization.name": organization["name"],
        "company.id": profile["company"]["id"],
        "company.name": profile["company"]["name"],
        "bot.id": manifest["id"],
        "bot.name": role_entry["name"],
        "bot.governance_role": binding["governance_role"],
        "bot.capabilities": ", ".join(capabilities) if capabilities else "(none)",
        "role.kind": manifest["role"],
        "role.key": role_key,
        "role.title": role_entry["title"],
        "identity.anchor": role_entry["identity_anchor"],
        "interaction.mode": interaction["default"],
        "interaction.mix": mix_text,
    }
    for name in WHITELIST:
        value = values.get(name)
        if not isinstance(value, str) or value == "":
            raise BpcError(1, f"missing or empty value for required variable '{name}'")
        if "{{" in value or "}}" in value:
            raise BpcError(
                1, f"value for variable '{name}' must not contain '{{{{' or '}}}}'"
            )
    return values


# --- variable scanning (single pass) -----------------------------------------


def substitute_line(text: str, values: dict, ref: str, lineno: int) -> str:
    out = []
    i = 0
    n = len(text)
    last_variable = None
    while i < n:
        if text.startswith("{{", i):
            end = text.find("}}", i + 2)
            if end == -1:
                candidate = text[i + 2 :].strip().split()[0] if text[i + 2 :].strip() else ""
                raise BpcError(
                    1,
                    f"{ref}:{lineno}: unpaired '{{{{' for variable '{candidate}'",
                )
            inner = text[i + 2 : end]
            if "{{" in inner:
                raise BpcError(
                    1, f"{ref}:{lineno}: nested or unpaired '{{{{' near '{inner.strip()}'"
                )
            name = inner.strip()
            if name not in WHITELIST:
                raise BpcError(
                    1, f"{ref}:{lineno}: unknown variable '{name}'"
                )
            value = values.get(name)
            if value is None or value == "":
                raise BpcError(
                    1, f"{ref}:{lineno}: missing or empty value for variable '{name}'"
                )
            out.append(value)
            last_variable = name
            i = end + 2
            continue
        if text.startswith("}}", i):
            if last_variable is not None:
                detail = f"after variable '{last_variable}'"
            else:
                detail = f"in text '{text[:40]}'"
            raise BpcError(
                1, f"{ref}:{lineno}: unpaired '}}}}' {detail}"
            )
        out.append(text[i])
        i += 1
    return "".join(out)


def check_fragment_variables(fragment: "Fragment", values: dict) -> None:
    for item in fragment.items:
        for lineno, line in item.lines:
            substitute_line(line, values, fragment.ref, lineno)


# --- fragment parsing -------------------------------------------------------


@dataclass
class TextItem:
    lines: list[tuple[int, str]]


@dataclass
class Section:
    id: str
    locked: bool
    heading_level: int
    line: int
    lines: list[tuple[int, str]]


@dataclass
class Fragment:
    ref: str
    path: Path
    id: str
    role: str | None
    locked: bool
    items: list  # TextItem | Section
    sections: dict[str, Section]


def _fence_marker(line: str):
    match = re.match(r"^ {0,3}(`{3,}|~{3,})(.*)$", line)
    if not match:
        return None
    return match.group(1), match.group(2)


def parse_fragment(path: Path, ref: str) -> Fragment:
    try:
        raw = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        raise BpcError(1, f"{ref}: dangling fragment reference (file not found)")
    except IsADirectoryError:
        raise BpcError(1, f"{ref}: fragment reference is not a file")
    except UnicodeDecodeError as error:
        raise BpcError(2, f"{ref}: fragment is not valid UTF-8: {error}")
    except OSError as error:
        raise BpcError(2, f"{ref}: cannot read fragment: {error}")

    raw_lines = raw.splitlines()
    meta: dict[str, str] = {}
    start_index = 0
    if raw_lines and raw_lines[0].strip() == "---":
        close_index = None
        for index in range(1, len(raw_lines)):
            if raw_lines[index].strip() == "---":
                close_index = index
                break
        if close_index is None:
            raise BpcError(2, f"{ref}:1: malformed front matter (missing closing ---)")
        for index in range(1, close_index):
            lineno = index + 1
            line = raw_lines[index]
            if "{{" in line or "}}" in line:
                raise BpcError(
                    1, f"{ref}:{lineno}: variable syntax is not allowed in fragment metadata"
                )
            stripped = line.strip()
            if not stripped or stripped.startswith("#"):
                continue
            match = FRONT_MATTER_LINE_RE.match(stripped)
            if not match:
                raise BpcError(2, f"{ref}:{lineno}: malformed front matter line")
            key, value = match.group(1), match.group(2)
            if key not in ("id", "role", "locked"):
                raise BpcError(2, f"{ref}:{lineno}: unknown front matter key '{key}'")
            if key in meta:
                raise BpcError(2, f"{ref}:{lineno}: duplicate front matter key '{key}'")
            meta[key] = value
        start_index = close_index + 1

    if "id" not in meta:
        raise BpcError(1, f"{ref}:1: fragment front matter is missing required 'id'")
    fragment_id = meta["id"]
    if not SLUG_RE.fullmatch(fragment_id):
        raise BpcError(
            1, f"{ref}: invalid fragment id {fragment_id!r} (expected slug)"
        )
    locked_raw = meta.get("locked", "false")
    if locked_raw not in ("true", "false"):
        raise BpcError(
            2,
            f"{ref}: invalid front matter locked value {locked_raw!r} (expected true or false)",
        )
    fragment_locked = locked_raw == "true"
    role = meta.get("role")
    if role is not None and role not in ROLE_KINDS:
        raise BpcError(1, f"{ref}: invalid fragment role {role!r}")

    body = [(index + 1, raw_lines[index]) for index in range(start_index, len(raw_lines))]
    items: list = []
    sections: dict[str, Section] = {}
    text_lines: list[tuple[int, str]] = []
    current: Section | None = None
    fence_char: str | None = None
    fence_len = 0
    index = 0

    def flush_text():
        nonlocal text_lines
        if text_lines:
            items.append(TextItem(text_lines))
            text_lines = []

    def flush_section():
        nonlocal current
        if current is not None:
            items.append(current)
            current = None

    while index < len(body):
        lineno, line = body[index]
        fence = _fence_marker(line)
        if fence_char is not None:
            if fence and fence[0][0] == fence_char and len(fence[0]) >= fence_len and not fence[1].strip():
                fence_char = None
                fence_len = 0
            if current is not None:
                current.lines.append((lineno, line))
            else:
                text_lines.append((lineno, line))
            index += 1
            continue
        if fence:
            fence_char = fence[0][0]
            fence_len = len(fence[0])
            if current is not None:
                current.lines.append((lineno, line))
            else:
                text_lines.append((lineno, line))
            index += 1
            continue

        stripped = line.strip()
        open_match = OPEN_SECTION_RE.match(stripped)
        if open_match:
            if "{{" in line or "}}" in line:
                raise BpcError(
                    1, f"{ref}:{lineno}: variable syntax is not allowed in fragment metadata"
                )
            attrs: dict[str, str] = {}
            parts = open_match.group(1).split()
            if len(parts) != 2:
                raise BpcError(2, f"{ref}:{lineno}: malformed section marker")
            for part in parts:
                if "=" not in part:
                    raise BpcError(2, f"{ref}:{lineno}: malformed section marker attribute")
                key, value = part.split("=", 1)
                if key not in ("id", "locked") or key in attrs or not value:
                    raise BpcError(2, f"{ref}:{lineno}: malformed section marker attribute")
                attrs[key] = value
            if set(attrs) != {"id", "locked"}:
                raise BpcError(2, f"{ref}:{lineno}: malformed section marker (requires id and locked)")
            section_id = attrs["id"]
            if not SECTION_ID_RE.fullmatch(section_id):
                raise BpcError(2, f"{ref}:{lineno}: malformed section id {section_id!r}")
            if attrs["locked"] not in ("true", "false"):
                raise BpcError(
                    2, f"{ref}:{lineno}: invalid section locked value {attrs['locked']!r}"
                )
            section_locked = attrs["locked"] == "true"
            if section_id in sections:
                raise BpcError(
                    2, f"{ref}:{lineno}: duplicate section id '{section_id}' in fragment '{fragment_id}'"
                )
            if fragment_locked and not section_locked:
                raise BpcError(
                    2,
                    f"{ref}:{lineno}: contradictory lock metadata (fragment locked=true, section '{section_id}' locked=false)",
                )
            if index + 1 >= len(body):
                raise BpcError(2, f"{ref}:{lineno}: section marker must be followed by a heading")
            next_lineno, next_line = body[index + 1]
            heading = HEADING_RE.match(next_line.strip())
            if not heading or _fence_marker(next_line) is not None:
                raise BpcError(
                    2, f"{ref}:{lineno}: section marker must be immediately followed by a heading"
                )
            flush_section()
            flush_text()
            current = Section(
                id=section_id,
                locked=section_locked,
                heading_level=len(heading.group(1)),
                line=lineno,
                lines=[(next_lineno, next_line)],
            )
            sections[section_id] = current
            index += 2
            continue

        if CLOSE_SECTION_RE.match(stripped):
            if current is None:
                raise BpcError(2, f"{ref}:{lineno}: section close marker without an open section")
            flush_section()
            index += 1
            continue

        if "bpc.manage:section" in stripped:
            raise BpcError(2, f"{ref}:{lineno}: malformed section marker")

        if current is not None:
            heading = HEADING_RE.match(stripped)
            if heading and len(heading.group(1)) <= current.heading_level:
                flush_section()
            else:
                current.lines.append((lineno, line))
                index += 1
                continue

        text_lines.append((lineno, line))
        index += 1

    flush_section()
    flush_text()
    return Fragment(
        ref=ref,
        path=path,
        id=fragment_id,
        role=role,
        locked=fragment_locked,
        items=items,
        sections=sections,
    )


def parse_fragment_ref(ref: str) -> tuple[str, str, str | None]:
    if not FRAGMENT_REF_RE.fullmatch(ref):
        raise BpcError(1, f"invalid fragment reference: {ref!r}")
    scheme = ref.split(":", 1)[0]
    rest = ref[len(scheme) + 1 :]
    if "#" in rest:
        rel_path, section_id = rest.split("#", 1)
    else:
        rel_path, section_id = rest, None
    return scheme, rel_path, section_id


def resolve_fragment_path(ref: str, local_root: Path, builtin_root: Path) -> tuple[Path, str | None]:
    scheme, rel_path, section_id = parse_fragment_ref(ref)
    root = resolve_path_checked(
        builtin_root if scheme == "builtin" else local_root,
        f"fragment root for {ref}",
    )
    candidate = resolve_path_checked(root / rel_path, f"fragment reference {ref}")
    try:
        candidate.relative_to(root)
    except ValueError:
        raise BpcError(1, f"{ref}: fragment reference escapes its root")
    if not candidate.exists():
        raise BpcError(1, f"{ref}: dangling fragment reference (file not found)")
    if not candidate.is_file():
        raise BpcError(1, f"{ref}: fragment reference is not a file")
    return candidate, section_id


def load_fragment_ref(
    ref: str,
    local_root: Path,
    builtin_root: Path,
    manifest_role: str,
    allowed_templates: set[str] | None = None,
) -> tuple[Fragment, Section | None]:
    path, section_id = resolve_fragment_path(ref, local_root, builtin_root)
    fragment = parse_fragment(path, ref)
    if fragment.role is not None:
        allowed = set(allowed_templates) if allowed_templates is not None else {manifest_role}
        if fragment.role not in allowed:
            if manifest_role == "member":
                raise BpcError(
                    1,
                    f"{ref}: fragment role '{fragment.role}' does not match selected template for role 'member' (allowed: {', '.join(sorted(allowed))})",
                )
            raise BpcError(
                1,
                f"{ref}: fragment role '{fragment.role}' does not match manifest role '{manifest_role}'",
            )
    if section_id is not None:
        section = fragment.sections.get(section_id)
        if section is None:
            raise BpcError(
                1,
                f"{ref}: dangling section reference (fragment '{fragment.id}' has no section '{section_id}')",
            )
        return fragment, section
    return fragment, None


def section_locked(fragment: Fragment, section: Section) -> bool:
    return fragment.locked or section.locked


def fragment_has_locked_section(fragment: Fragment) -> bool:
    return any(section_locked(fragment, section) for section in fragment.sections.values())


# --- compile plan and rendering ---------------------------------------------


@dataclass
class Unit:
    ref: str
    fragment: Fragment
    section: Section | None
    kind: str  # "whole" or "section"


@dataclass
class Definition:
    address: str
    ref: str
    fragment: Fragment
    section: Section | None
    locked: bool


@dataclass
class OverridePlan:
    target: str
    with_ref: str
    reason: str
    fragment: Fragment
    section: Section | None


@dataclass
class CompileResult:
    profile: dict
    manifest: dict
    role_entry: dict
    interaction: dict
    text: str
    chars: int
    estimated_tokens: int
    bundle_sha256: str
    warn_chars: int
    max_chars: int
    warnings: list[str]
    target: str
    manifest_path: Path
    local_root: Path
    builtin_root: Path
    governance_role: str
    capabilities: list[str]
    install_root: Path | None
    on_demand_plan: list[dict]


def build_compile_plan(
    manifest: dict,
    values: dict,
    local_root: Path,
    builtin_root: Path,
    allowed_templates: set[str],
    effective_includes: list[str],
    policy_fragment: Fragment | None,
):
    units: list[Unit] = []
    definitions: dict[str, list[Definition]] = {}

    def skip_template_section(fragment: Fragment, section: Section) -> bool:
        return (
            policy_fragment is not None
            and fragment.role is not None
            and section.id == HARD_RED_LINES_SECTION
        )

    for ref in effective_includes:
        fragment, section = load_fragment_ref(
            ref, local_root, builtin_root, manifest["role"], allowed_templates
        )
        if section is None:
            unit = Unit(ref=ref, fragment=fragment, section=None, kind="whole")
            defs = [
                Definition(
                    address=fragment.id,
                    ref=ref,
                    fragment=fragment,
                    section=None,
                    locked=fragment.locked,
                )
            ]
            for sec in fragment.sections.values():
                if skip_template_section(fragment, sec):
                    continue
                defs.append(
                    Definition(
                        address=f"{fragment.id}#{sec.id}",
                        ref=ref,
                        fragment=fragment,
                        section=sec,
                        locked=section_locked(fragment, sec),
                    )
                )
        else:
            unit = Unit(ref=ref, fragment=fragment, section=section, kind="section")
            if skip_template_section(fragment, section):
                defs = []
            else:
                defs = [
                    Definition(
                        address=f"{fragment.id}#{section.id}",
                        ref=ref,
                        fragment=fragment,
                        section=section,
                        locked=section_locked(fragment, section),
                    )
                ]
        units.append(unit)
        for definition in defs:
            definitions.setdefault(definition.address, []).append(definition)
        check_fragment_variables(fragment, values)

    policy_ref = manifest.get("policy")
    if policy_fragment is not None:
        policy_defs = [
            Definition(
                address=policy_fragment.id,
                ref=policy_ref or policy_fragment.ref,
                fragment=policy_fragment,
                section=None,
                locked=True,
            )
        ]
        for sec in policy_fragment.sections.values():
            policy_defs.append(
                Definition(
                    address=f"{policy_fragment.id}#{sec.id}",
                    ref=policy_ref or policy_fragment.ref,
                    fragment=policy_fragment,
                    section=sec,
                    locked=True,
                )
            )
        for definition in policy_defs:
            definitions.setdefault(definition.address, []).append(definition)

    by_target: dict[str, list[dict]] = {}
    for entry in manifest.get("overrides", []):
        by_target.setdefault(entry["target"], []).append(entry)

    overrides: dict[str, OverridePlan] = {}
    locked_addresses = {
        address
        for address, defs in definitions.items()
        if any(definition.locked for definition in defs)
    }
    claimed_replacement_addresses: dict[str, str] = {}
    for target, entries in by_target.items():
        signatures = {(entry["with"], entry["reason"]) for entry in entries}
        if len(signatures) > 1:
            raise BpcError(
                2, f"conflicting override declarations for target '{target}'"
            )
        entry = entries[0]
        if target not in definitions:
            raise BpcError(
                1, f"override target '{target}' is dangling (not defined by includes)"
            )
        target_defs = definitions[target]
        if any(definition.locked for definition in target_defs):
            raise BpcError(1, f"override target '{target}' is locked")
        if "#" not in target:
            for definition in target_defs:
                if fragment_has_locked_section(definition.fragment):
                    raise BpcError(
                        1,
                        f"override target '{target}' would replace locked content in fragment",
                    )
        replacement_fragment, replacement_section = load_fragment_ref(
            entry["with"],
            local_root,
            builtin_root,
            manifest["role"],
            allowed_templates,
        )
        check_fragment_variables(replacement_fragment, values)
        if replacement_section is not None:
            if section_locked(replacement_fragment, replacement_section):
                raise BpcError(
                    1,
                    f"override replacement '{entry['with']}' redefines locked content",
                )
            replacement_addresses = {
                f"{replacement_fragment.id}#{replacement_section.id}"
            }
        else:
            if replacement_fragment.locked or fragment_has_locked_section(
                replacement_fragment
            ):
                raise BpcError(
                    1,
                    f"override replacement '{entry['with']}' redefines locked content",
                )
            replacement_addresses = {replacement_fragment.id} | {
                f"{replacement_fragment.id}#{sec.id}"
                for sec in replacement_fragment.sections.values()
            }
        clash = sorted(replacement_addresses & locked_addresses)
        if clash:
            raise BpcError(
                1,
                f"override replacement '{entry['with']}' redefines locked id(s): {', '.join(clash)}",
            )
        other_collisions = sorted(
            address
            for address in replacement_addresses
            if address in definitions and address != target
        )
        if other_collisions:
            raise BpcError(
                1,
                f"override replacement '{entry['with']}' redefines address(es) without an override: {', '.join(other_collisions)}",
            )
        for address in sorted(replacement_addresses):
            previous_target = claimed_replacement_addresses.get(address)
            if previous_target is not None and previous_target != target:
                raise BpcError(
                    1,
                    f"duplicate replacement address '{address}' from overrides for '{previous_target}' and '{target}'",
                )
            claimed_replacement_addresses[address] = target
        overrides[target] = OverridePlan(
            target=target,
            with_ref=entry["with"],
            reason=entry["reason"],
            fragment=replacement_fragment,
            section=replacement_section,
        )

    for target in overrides:
        if "#" in target:
            continue
        for other in overrides:
            if other != target and other.startswith(target + "#"):
                raise BpcError(
                    2,
                    f"conflicting override declarations: '{target}' and '{other}' overlap",
                )

    for address, defs in definitions.items():
        if len(defs) > 1:
            if any(definition.locked for definition in defs):
                raise BpcError(1, f"locked conflict for address '{address}'")
            if address not in overrides:
                raise BpcError(
                    1,
                    f"duplicate address '{address}' without a declared override",
                )

    return units, definitions, overrides


def _trim_rendered(lines: list[str]) -> list[str]:
    start = 0
    end = len(lines)
    while start < end and lines[start].strip() == "":
        start += 1
    while end > start and lines[end - 1].strip() == "":
        end -= 1
    return lines[start:end]


def render_compiled(
    units: list[Unit],
    overrides: dict[str, OverridePlan],
    values: dict,
    manifest: dict,
    policy_fragment: Fragment | None = None,
    installed_paths: dict[str, str] | None = None,
) -> str:
    blocks: list[str] = []
    emitted: set[str] = set()
    policy_emitted = False

    def emit_lines(fragment: Fragment, raw_lines: list[tuple[int, str]]) -> None:
        rendered = [
            substitute_line(line, values, fragment.ref, lineno)
            for lineno, line in raw_lines
        ]
        trimmed = _trim_rendered(rendered)
        if trimmed:
            blocks.append("\n".join(trimmed))

    def emit_section(fragment: Fragment, section: Section) -> None:
        emit_lines(fragment, section.lines)

    def emit_policy() -> None:
        nonlocal policy_emitted
        if policy_emitted or policy_fragment is None:
            return
        for item in policy_fragment.items:
            if isinstance(item, TextItem):
                emit_lines(policy_fragment, item.lines)
            else:
                emit_section(policy_fragment, item)
        policy_emitted = True

    def emit_replacement(plan: OverridePlan) -> None:
        if plan.section is not None:
            emit_section(plan.fragment, plan.section)
            return
        for item in plan.fragment.items:
            if isinstance(item, TextItem):
                emit_lines(plan.fragment, item.lines)
            else:
                emit_section(plan.fragment, item)

    for unit in units:
        fragment = unit.fragment
        if unit.kind == "whole":
            if fragment.id in overrides:
                plan = overrides[fragment.id]
                if fragment.id not in emitted:
                    emit_replacement(plan)
                    emitted.add(fragment.id)
                continue
            for item in fragment.items:
                if isinstance(item, TextItem):
                    emit_lines(fragment, item.lines)
                else:
                    if (
                        policy_fragment is not None
                        and fragment.role is not None
                        and item.id == HARD_RED_LINES_SECTION
                    ):
                        emit_policy()
                        continue
                    address = f"{fragment.id}#{item.id}"
                    if address in overrides:
                        plan = overrides[address]
                        if address not in emitted:
                            emit_replacement(plan)
                            emitted.add(address)
                    else:
                        emit_section(fragment, item)
        else:
            section = unit.section
            if (
                policy_fragment is not None
                and fragment.role is not None
                and section.id == HARD_RED_LINES_SECTION
            ):
                emit_policy()
                continue
            address = f"{fragment.id}#{section.id}"
            if address in overrides:
                plan = overrides[address]
                if address not in emitted:
                    emit_replacement(plan)
                    emitted.add(address)
            else:
                emit_section(fragment, section)

    if policy_fragment is not None and not policy_emitted:
        emit_policy()

    on_demand = manifest.get("on_demand", [])
    if on_demand:
        paths = installed_paths or {}
        lines = ["## On-demand pointers", ""]
        for entry in on_demand:
            triggers = ", ".join(entry["triggers"])
            installed = paths.get(entry["id"])
            if not installed:
                raise BpcError(
                    2, f"on_demand pointer '{entry['id']}' has no resolved install path"
                )
            line = f"- {entry['id']}: triggers [{triggers}] -> {installed}"
            if entry.get("summary"):
                line += f" - {entry['summary']}"
            lines.append(line)
        blocks.append("\n".join(lines))

    compiled = "\n\n".join(block for block in blocks if block)
    if compiled:
        compiled += "\n"
    return compiled


def resolve_on_demand_install_root(
    explicit: str | None,
    manifest: dict,
    local_root: Path,
    codync_home_arg: str | None = None,
) -> Path:
    if explicit:
        candidate = Path(explicit)
    elif manifest.get("on_demand_install_root"):
        raw = Path(manifest["on_demand_install_root"])
        candidate = raw if raw.is_absolute() else local_root / raw
    else:
        if codync_home_arg is None and not os.environ.get("CODYNC_HOME"):
            raise BpcError(
                2,
                "cannot determine on_demand install root: pass --install-root, set manifest.on_demand_install_root, or provide --codync-home/CODYNC_HOME",
            )
        home = resolve_codync_home(codync_home_arg)
        db_path = home / "codync.db"
        if not db_path.is_file():
            raise BpcError(
                2,
                f"cannot determine on_demand install root: host database not found at {db_path}",
            )
        bot_id, _name, _description = resolve_live_target(
            db_path, manifest["deploy"]["target"], "on_demand install root"
        )
        config = fetch_bot_config(db_path, bot_id) or {}
        cwd = config.get("cwd")
        if isinstance(cwd, str) and cwd.strip():
            candidate = Path(cwd)
        else:
            candidate = home / "bots" / bot_id / "workspace"
    resolved = resolve_path_checked(candidate, "on_demand install root")
    ensure_outside_repo(resolved, "on_demand install root")
    return resolved


def safe_installed_path(install_root: Path, entry_id: str) -> Path:
    rel = ON_DEMAND_SUBDIR / f"{entry_id}.md"
    current = install_root
    for part in rel.parts:
        current = current / part
        if os.path.islink(current):
            raise BpcError(
                2, f"on_demand target path contains a symlink (refused): {current}"
            )
    target = install_root / rel
    resolved = resolve_path_checked(target, f"on_demand target for '{entry_id}'")
    try:
        resolved.relative_to(install_root)
    except ValueError:
        raise BpcError(
            2, f"on_demand target for '{entry_id}' escapes the install root"
        )
    if os.path.islink(target):
        raise BpcError(
            2, f"on_demand target is a symlink (refused): {target}"
        )
    return target


def read_on_demand_source(
    ref: str, local_root: Path, builtin_root: Path
) -> tuple[Path, str | None, bytes, str]:
    path, section_id = resolve_fragment_path(ref, local_root, builtin_root)
    try:
        data = path.read_bytes()
    except OSError as error:
        raise BpcError(2, f"{ref}: cannot read on_demand source: {error}")
    try:
        data.decode("utf-8")
    except UnicodeDecodeError as error:
        raise BpcError(2, f"{ref}: on_demand source is not valid UTF-8: {error}")
    return path, section_id, data, sha256_bytes(data)


def verify_on_demand_installed(entry_id: str, source_sha: str, target: Path) -> None:
    if target.is_symlink():
        raise BpcError(2, f"on_demand target is a symlink (refused): {target}")
    if not target.exists():
        raise BpcError(
            1,
            f"on_demand pointer '{entry_id}' is not installed at {target} (run install-on-demand)",
        )
    if not target.is_file():
        raise BpcError(1, f"on_demand target is not a regular file: {target}")
    try:
        data = target.read_bytes()
    except OSError as error:
        raise BpcError(2, f"cannot read installed on_demand target {target}: {error}")
    try:
        data.decode("utf-8")
    except UnicodeDecodeError as error:
        raise BpcError(2, f"installed on_demand target is not valid UTF-8: {error}")
    if os.name == "posix" and (stat.S_IMODE(target.stat().st_mode) & 0o222):
        raise BpcError(
            1,
            f"installed on_demand target for '{entry_id}' is writable; expected read-only (0444): {target}",
        )
    observed = sha256_bytes(data)
    if observed != source_sha:
        raise BpcError(
            1,
            f"on_demand target for '{entry_id}' hash mismatch: source_sha256={source_sha} installed_sha256={observed} path={target}",
        )


def load_json(path: Path, label: str) -> dict:
    try:
        raw = Path(path).read_text(encoding="utf-8")
    except FileNotFoundError:
        raise BpcError(1, f"{label} file not found: {path}")
    except UnicodeDecodeError as error:
        raise BpcError(1, f"{label} file is not valid UTF-8: {path}: {error}")
    except OSError as error:
        raise BpcError(1, f"cannot read {label} file {path}: {error}")
    try:
        data = json.loads(raw)
    except json.JSONDecodeError as error:
        raise BpcError(1, f"{label} is not valid JSON ({path}): {error}")
    if not isinstance(data, dict):
        raise BpcError(1, f"{label} must be a JSON object")
    return data


def compile_project(
    profile_path: str,
    manifest_path: str,
    local_root: str | None = None,
    builtin_root: str | None = None,
    install_root: str | None = None,
    codync_home: str | None = None,
    verify_installed: bool = True,
) -> CompileResult:
    profile = load_json(Path(profile_path), "team_profile")
    manifest = load_json(Path(manifest_path), "manifest")
    validate_profile(profile)
    validate_manifest(manifest)

    if manifest["company"] != profile["company"]["id"]:
        raise BpcError(
            1,
            f"manifest.company '{manifest['company']}' does not match team_profile.company.id '{profile['company']['id']}'",
        )

    binding = select_role_binding(profile, manifest)
    role_entry = binding["role_entry"]
    role_key = binding["role_key"]

    scan_profile_source_values(profile)
    interaction = resolve_interaction(manifest, role_entry)
    values = build_variables(
        profile, manifest, role_entry, role_key, interaction, binding
    )

    budget = manifest.get("budget", {})
    warn_chars = budget.get("warn_chars", DEFAULT_WARN_CHARS)
    max_chars = budget.get("max_chars", DEFAULT_MAX_CHARS)
    if not is_int(warn_chars) or not is_int(max_chars):
        raise BpcError(1, "manifest.budget: thresholds must be integers")
    if max_chars > APPLY_HARD_MAX_CHARS:
        raise BpcError(
            1,
            f"manifest.budget.max_chars ({max_chars}) exceeds hard maximum {APPLY_HARD_MAX_CHARS}",
        )
    if warn_chars > max_chars:
        raise BpcError(
            1,
            f"manifest.budget: warn_chars ({warn_chars}) must not exceed max_chars ({max_chars})",
        )

    builtin_path = (
        resolve_path_checked(builtin_root, "--builtin-root")
        if builtin_root
        else EXTENSION_ROOT
    )
    manifest_path_obj = resolve_path_checked(manifest_path, "manifest")
    local_path = (
        resolve_path_checked(local_root, "--local-root")
        if local_root
        else manifest_path_obj.parent
    )

    allowed_templates = set(binding["allowed_templates"])
    effective_includes = list(manifest["includes"])
    if manifest["role"] == "member":
        has_template = any(
            re.fullmatch(
                r"builtin:templates/roles/(admin|lead|worker|lens)\.md(#.*)?",
                ref,
            )
            for ref in effective_includes
        )
        if not has_template:
            effective_includes.insert(
                0, f"builtin:templates/roles/{binding['default_template']}.md"
            )

    policy_fragment = None
    if manifest.get("policy"):
        policy_ref = manifest["policy"]
        policy_path, policy_section = resolve_fragment_path(
            policy_ref, local_path, builtin_path
        )
        policy_fragment = parse_fragment(policy_path, policy_ref)
        if policy_fragment.role is not None and policy_fragment.role not in allowed_templates:
            raise BpcError(
                1,
                f"{policy_ref}: fragment role '{policy_fragment.role}' does not match selected template for role '{manifest['role']}'",
            )
        if policy_section is not None:
            raise BpcError(
                1,
                f"{policy_ref}: policy must reference a whole fragment (no #section)",
            )
        if not policy_fragment.locked:
            raise BpcError(
                1, f"{policy_ref}: policy fragment must be locked: true"
            )
        check_fragment_variables(policy_fragment, values)

    units, _definitions, overrides = build_compile_plan(
        manifest,
        values,
        local_path,
        builtin_path,
        allowed_templates,
        effective_includes,
        policy_fragment,
    )

    on_demand_plan: list[dict] = []
    installed_paths: dict[str, str] = {}
    resolved_install_root = None
    if manifest.get("on_demand"):
        resolved_install_root = resolve_on_demand_install_root(
            install_root, manifest, local_path, codync_home
        )
        for entry in manifest["on_demand"]:
            source_path, section_id, data, source_sha = read_on_demand_source(
                entry["ref"], local_path, builtin_path
            )
            target = safe_installed_path(resolved_install_root, entry["id"])
            installed_paths[entry["id"]] = str(target)
            on_demand_plan.append(
                {
                    "id": entry["id"],
                    "ref": entry["ref"],
                    "source_path": source_path,
                    "section_id": section_id,
                    "source_bytes": data,
                    "source_sha256": source_sha,
                    "target_path": target,
                }
            )
            if verify_installed:
                verify_on_demand_installed(entry["id"], source_sha, target)

    text = render_compiled(
        units,
        overrides,
        values,
        manifest,
        policy_fragment=policy_fragment,
        installed_paths=installed_paths,
    )
    chars = len(text)
    if chars > max_chars:
        raise BpcError(
            1,
            f"compiled output is {chars} characters, exceeding max_chars {max_chars}",
        )
    warnings = []
    if chars > warn_chars:
        warnings.append(
            f"compiled output is {chars} characters, above warn_chars {warn_chars} (max_chars {max_chars})"
        )
    estimated_tokens = (chars + 3) // 4
    return CompileResult(
        profile=profile,
        manifest=manifest,
        role_entry=role_entry,
        interaction=interaction,
        text=text,
        chars=chars,
        estimated_tokens=estimated_tokens,
        bundle_sha256=sha256_text(text),
        warn_chars=warn_chars,
        max_chars=max_chars,
        warnings=warnings,
        target=manifest["deploy"]["target"],
        manifest_path=manifest_path_obj,
        local_root=local_path,
        builtin_root=builtin_path,
        governance_role=binding["governance_role"],
        capabilities=binding["capabilities"],
        install_root=resolved_install_root,
        on_demand_plan=on_demand_plan,
    )


# --- local host state (read-only) -------------------------------------------


def resolve_codync_home(explicit: str | None) -> Path:
    if explicit:
        return Path(explicit)
    env = os.environ.get("CODYNC_HOME")
    if env:
        return Path(env)
    return Path(os.path.expanduser("~")) / ".codync"


def get_port() -> int:
    raw = os.environ.get("CODYNC_PORT")
    if raw is None or raw == "":
        return DEFAULT_PORT
    try:
        port = int(raw)
    except ValueError:
        raise BpcError(2, "CODYNC_PORT must be an integer between 1 and 65535")
    if not 1 <= port <= 65535:
        raise BpcError(2, "CODYNC_PORT must be an integer between 1 and 65535")
    return port


def load_token(codync_home: Path) -> str:
    token_path = codync_home / "token"
    try:
        token = token_path.read_text(encoding="utf-8").strip()
    except (OSError, UnicodeDecodeError) as error:
        raise BpcError(2, f"host token is unreadable ({token_path}): {error}")
    if not token:
        raise BpcError(2, f"host token is empty ({token_path})")
    return token


def connect_ro(db_path: Path) -> sqlite3.Connection:
    path = Path(db_path)
    if not path.is_file():
        raise BpcError(2, f"host database not found: {db_path}")
    quoted = urllib.parse.quote(str(resolve_path_checked(path, "host database")), safe="/")
    try:
        return sqlite3.connect(f"file:{quoted}?mode=ro", uri=True)
    except sqlite3.Error as error:
        raise BpcError(2, f"cannot open host database read-only: {error}")


def load_bot_rows(db_path: Path) -> list[dict]:
    connection = connect_ro(db_path)
    try:
        rows = connection.execute("select id, deleted, config from bots").fetchall()
    except sqlite3.Error as error:
        raise BpcError(2, f"cannot read bots table from host database: {error}")
    finally:
        connection.close()
    parsed = []
    for bot_id, deleted, config in rows:
        if not isinstance(bot_id, str) or bot_id.startswith("thread-"):
            continue
        malformed = False
        try:
            cfg = json.loads(config) if config else {}
            if not isinstance(cfg, dict):
                cfg = {}
                malformed = True
        except (TypeError, ValueError):
            cfg = {}
            malformed = True
        parsed.append(
            {
                "id": bot_id,
                "deleted": bool(deleted),
                "config": cfg,
                "malformed": malformed,
            }
        )
    return parsed


def _row_to_live(row: dict, target: str, label: str) -> tuple[str, str, str]:
    if row["deleted"]:
        raise BpcError(2, f"{label}: target bot '{target}' is deleted")
    if row["malformed"]:
        raise BpcError(2, f"{label}: target bot config is malformed: {row['id']}")
    config = row["config"]
    if config.get("kind") == "group":
        raise BpcError(2, f"{label}: target '{target}' is a group, not a bot")
    if config.get("hidden"):
        raise BpcError(2, f"{label}: target '{target}' is hidden")
    description = config.get("description", "")
    if description is None:
        description = ""
    if not isinstance(description, str):
        raise BpcError(2, f"{label}: target bot description is not a string")
    name = config.get("name") or row["id"]
    if not isinstance(name, str):
        name = row["id"]
    return row["id"], name, description


def resolve_live_target(db_path: Path, target: str, label: str) -> tuple[str, str, str]:
    rows = load_bot_rows(db_path)
    wanted = (target or "").strip().lower()
    if not wanted:
        raise BpcError(2, f"{label}: deploy.target is empty")
    exact_id = [row for row in rows if row["id"].lower() == wanted]
    if exact_id:
        if len(exact_id) > 1:
            raise BpcError(2, f"{label}: target '{target}' is ambiguous")
        return _row_to_live(exact_id[0], target, label)
    candidates = []
    for row in rows:
        if row["deleted"] or row["malformed"]:
            continue
        config = row["config"]
        if config.get("kind") == "group" or config.get("hidden"):
            continue
        name = config.get("name")
        if not isinstance(name, str) or not name:
            continue
        candidates.append((row, name))
    by_name = [(row, name) for row, name in candidates if name.lower() == wanted]
    matches = by_name or [
        (row, name) for row, name in candidates if wanted in name.lower().split()
    ]
    if not matches:
        raise BpcError(2, f"{label}: no live bot matches deploy.target '{target}'")
    if len(matches) > 1:
        ids = ", ".join(row["id"] for row, _name in matches)
        raise BpcError(2, f"{label}: target '{target}' is ambiguous: {ids}")
    return _row_to_live(matches[0][0], target, label)


def fetch_bot_config(config_db: Path, bot_id: str) -> dict | None:
    connection = connect_ro(config_db)
    try:
        row = connection.execute(
            "select config from bots where id = ?", (bot_id,)
        ).fetchone()
    except sqlite3.Error as error:
        raise BpcError(2, f"cannot read bot {bot_id} from host database: {error}")
    finally:
        connection.close()
    if row is None:
        return None
    raw = row[0]
    try:
        parsed = json.loads(raw) if raw else {}
    except (TypeError, ValueError):
        raise BpcError(2, f"host database has malformed config for bot {bot_id}")
    if not isinstance(parsed, dict):
        raise BpcError(2, f"host database has malformed config for bot {bot_id}")
    return parsed


def resolve_live_bot_by_id(db_path: Path, bot_id: str, label: str) -> tuple[str, str, str]:
    rows = load_bot_rows(db_path)
    matches = [row for row in rows if row["id"] == bot_id]
    if not matches:
        raise BpcError(2, f"{label}: no live bot with id '{bot_id}'")
    return _row_to_live(matches[0], bot_id, label)


def readback_description(db_path: Path, bot_id: str, label: str = "apply") -> str:
    config = fetch_bot_config(db_path, bot_id)
    if config is None:
        raise BpcError(
            2, f"{label}: cannot read back instructions for bot {bot_id} from host database"
        )
    description = config.get("description", "")
    if description is None:
        return ""
    if not isinstance(description, str):
        raise BpcError(
            2, f"{label}: readback description for bot {bot_id} is not a string"
        )
    return description


# --- public host API (updateBot only, no proxy, no redirects) ----------------


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def host_api(port: int, token: str, method: str, body: dict, timeout: int = UPDATE_TIMEOUT) -> dict:
    if method != UPDATE_METHOD:
        raise BpcError(2, f"refusing host API method {method!r}: only '{UPDATE_METHOD}' is allowed")
    url = f"http://127.0.0.1:{port}/api/{method}"
    request = urllib.request.Request(
        url,
        data=json.dumps(body).encode("utf-8"),
        headers={
            "Authorization": "Bearer " + token,
            "Content-Type": "application/json",
        },
        method="POST",
    )
    opener = urllib.request.build_opener(
        urllib.request.ProxyHandler({}), _NoRedirect()
    )
    def redact(value: str) -> str:
        return value.replace(token, "[REDACTED]") if token else value

    try:
        with opener.open(request, timeout=timeout) as response:
            status = response.status
            raw = response.read().decode("utf-8")
    except urllib.error.HTTPError as error:
        try:
            detail = error.read().decode("utf-8", "replace")[:300]
        except Exception:
            detail = ""
        raise BpcError(
            2, f"host refused {method}: HTTP {error.code} {redact(detail)}".strip()
        )
    except (urllib.error.URLError, http.client.HTTPException, OSError, ValueError) as error:
        raise BpcError(2, f"host {method} failed: {redact(str(error))}")
    if not 200 <= status < 300:
        raise BpcError(2, f"host refused {method}: HTTP {status}")
    try:
        parsed = json.loads(raw) if raw.strip() else {}
    except ValueError as error:
        raise BpcError(2, f"host {method} returned invalid JSON: {error}")
    if not isinstance(parsed, dict):
        raise BpcError(2, f"host {method} returned non-object JSON")
    return parsed


# --- atomic writes and rollback snapshots -----------------------------------


def ensure_outside_repo(path: Path, label: str) -> None:
    repo = resolve_path_checked(REPO_ROOT, "repository root")
    lexical = Path(os.path.abspath(str(path)))
    resolved = resolve_path_checked(path, label)
    candidates = [lexical, resolved]
    for candidate in candidates:
        try:
            candidate.relative_to(repo)
        except ValueError:
            continue
        raise BpcError(
            2, f"refusing to write {label} inside the public repository: {path}"
        )


def atomic_write_file(path: Path, data: bytes, mode: int) -> Path:
    path = Path(path)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
    except OSError as error:
        raise BpcError(2, f"cannot create output directory {path.parent}: {error}")
    try:
        fd, temp_name = tempfile.mkstemp(
            prefix="." + path.name + ".", suffix=".tmp", dir=str(path.parent)
        )
    except OSError as error:
        raise BpcError(2, f"cannot create temporary output file in {path.parent}: {error}")
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(temp_name, mode)
        os.replace(temp_name, path)
    except BaseException as error:
        try:
            os.unlink(temp_name)
        except OSError:
            pass
        if isinstance(error, OSError):
            raise BpcError(2, f"cannot write {path}: {error}")
        raise
    return path


def write_snapshot(
    state_dir: Path,
    target: str,
    bot_id: str,
    previous: str,
    result: CompileResult,
) -> Path:
    return write_snapshot_values(
        state_dir, target, bot_id, previous, result.text, result.chars, result.bundle_sha256
    )


def write_snapshot_values(
    state_dir: Path,
    target: str,
    bot_id: str,
    previous: str,
    next_text: str,
    next_chars: int | None = None,
    next_sha256: str | None = None,
) -> Path:
    ensure_outside_repo(state_dir, "rollback state")
    try:
        state_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        os.chmod(state_dir, 0o700)
    except OSError as error:
        raise BpcError(2, f"cannot prepare state directory {state_dir}: {error}")
    payload = {
        "schema": "bpc.manage/rollback/v1",
        "created_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "target": target,
        "bot_id": bot_id,
        "previous_chars": len(previous),
        "previous_sha256": sha256_text(previous),
        "previous_description": previous,
        "compiled_chars": next_chars if next_chars is not None else len(next_text),
        "compiled_sha256": next_sha256 if next_sha256 is not None else sha256_text(next_text),
    }
    data = (
        json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True) + "\n"
    ).encode("utf-8")
    try:
        fd, temp_name = tempfile.mkstemp(
            prefix=".snapshot-", suffix=".tmp", dir=str(state_dir)
        )
    except OSError as error:
        raise BpcError(2, f"cannot write rollback snapshot: {error}")
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(temp_name, 0o600)
        for _attempt in range(10):
            stamp = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime())
            name = f"snapshot-{stamp}-{secrets.token_hex(4)}.json"
            path = state_dir / name
            if path.exists():
                continue
            os.replace(temp_name, path)
            return path
        raise BpcError(2, "cannot allocate a unique rollback snapshot file name")
    except BaseException as error:
        try:
            os.unlink(temp_name)
        except OSError:
            pass
        if isinstance(error, BpcError):
            raise
        if isinstance(error, OSError):
            raise BpcError(2, f"cannot write rollback snapshot: {error}")
        raise


# --- command handlers --------------------------------------------------------


def emit_warnings(warnings: list[str]) -> None:
    for warning in warnings:
        print(f"WARNING: {warning}", file=sys.stderr)


def _compile_from_args(args, **kwargs) -> CompileResult:
    return compile_project(
        args.profile,
        args.manifest,
        args.local_root,
        args.builtin_root,
        install_root=getattr(args, "install_root", None),
        codync_home=getattr(args, "codync_home", None),
        **kwargs,
    )


def cmd_validate_profile(args) -> int:
    path = Path(args.profile)
    try:
        raw = path.read_bytes()
    except FileNotFoundError:
        raise BpcError(1, f"team_profile file not found: {path}")
    except OSError as error:
        raise BpcError(1, f"cannot read team_profile file {path}: {error}")
    profile = load_json(path, "team_profile")
    validate_profile(profile)
    scan_profile_source_values(profile)
    print(f"validate-profile: ok profile_sha256={sha256_bytes(raw)}")
    return 0


def cmd_validate(args) -> int:
    result = _compile_from_args(args)
    emit_warnings(result.warnings)
    status = "warn" if result.warnings else "ok"
    print(
        f"validate: ok manifest={result.manifest['id']} role={result.manifest['role']} "
        f"chars={result.chars} estimated_tokens={result.estimated_tokens} "
        f"bundle_sha256={result.bundle_sha256} budget={status} "
        f"on_demand={len(result.on_demand_plan)}"
    )
    return 0


def cmd_build(args) -> int:
    result = _compile_from_args(args)
    emit_warnings(result.warnings)
    out_path = Path(args.out)
    ensure_outside_repo(out_path, "compiled instructions")
    atomic_write_file(out_path, result.text.encode("utf-8"), 0o600)
    status = "warn" if result.warnings else "ok"
    print(
        f"build: wrote {out_path} chars={result.chars} "
        f"estimated_tokens={result.estimated_tokens} "
        f"bundle_sha256={result.bundle_sha256} budget={status}"
    )
    return 0


def cmd_install_on_demand(args) -> int:
    result = _compile_from_args(args, verify_installed=False)
    emit_warnings(result.warnings)
    plan = result.on_demand_plan
    if not plan:
        print("install-on-demand: nothing to install")
        return 0
    statuses = []
    for item in plan:
        target = item["target_path"]
        if target.is_symlink():
            raise BpcError(2, f"on_demand target is a symlink (refused): {target}")
        if target.exists() and not target.is_file():
            raise BpcError(1, f"on_demand target is not a regular file: {target}")
        unchanged = False
        if target.is_file():
            try:
                existing = target.read_bytes()
            except OSError as error:
                raise BpcError(2, f"cannot read on_demand target {target}: {error}")
            mode_ok = not (
                os.name == "posix"
                and (stat.S_IMODE(target.stat().st_mode) & 0o222)
            )
            unchanged = existing == item["source_bytes"] and mode_ok
        statuses.append(unchanged)
    if args.dry_run:
        would_install = sum(1 for unchanged in statuses if not unchanged)
        for item, unchanged in zip(plan, statuses):
            status = "unchanged" if unchanged else "install"
            print(
                f"install-on-demand: dry-run id={item['id']} status={status} "
                f"path={item['target_path']} sha256={item['source_sha256']}"
            )
        print(
            f"install-on-demand: dry-run would_install={would_install} "
            f"unchanged={len(plan) - would_install}"
        )
        return 0
    installed = 0
    unchanged_count = 0
    for item, unchanged in zip(plan, statuses):
        target = item["target_path"]
        if unchanged:
            unchanged_count += 1
            print(
                f"install-on-demand: unchanged id={item['id']} path={target} "
                f"sha256={item['source_sha256']} mode=0444"
            )
        else:
            atomic_write_file(target, item["source_bytes"], 0o444)
            verify_on_demand_installed(item["id"], item["source_sha256"], target)
            installed += 1
            print(
                f"install-on-demand: installed id={item['id']} path={target} "
                f"sha256={item['source_sha256']} mode=0444"
            )
    print(
        f"install-on-demand: ok installed={installed} unchanged={unchanged_count}"
    )
    return 0


def _read_text_file(path: str, label: str) -> str:
    try:
        return Path(path).read_text(encoding="utf-8")
    except FileNotFoundError:
        raise BpcError(2, f"cannot read {label} file (not found): {path}")
    except UnicodeDecodeError as error:
        raise BpcError(2, f"cannot read {label} file (not valid UTF-8): {path}: {error}")
    except OSError as error:
        raise BpcError(2, f"cannot read {label} file {path}: {error}")


def cmd_diff(args) -> int:
    if args.left or args.right:
        if not (args.left and args.right) or args.profile or args.manifest or args.against or args.live:
            raise BpcError(
                2, "diff file mode requires --left and --right with no other inputs"
            )
        old_text = _read_text_file(args.left, "left")
        new_text = _read_text_file(args.right, "right")
        old_label, new_label = args.left, args.right
    else:
        if not (args.profile and args.manifest):
            raise BpcError(
                2, "diff requires --against/--live with --profile/--manifest, or --left/--right"
            )
        if args.live and args.against:
            raise BpcError(2, "diff accepts only one of --against or --live")
        if not args.live and not args.against:
            raise BpcError(2, "diff requires --against, --live, or --left/--right")
        result = _compile_from_args(args)
        emit_warnings(result.warnings)
        if args.live:
            codync_home = resolve_codync_home(args.codync_home)
            load_token(codync_home)
            bot_id, _name, live_text = resolve_live_target(
                codync_home / "codync.db", result.target, "diff"
            )
            old_text = live_text
            new_text = result.text
            old_label = f"live:{bot_id}"
            new_label = f"compiled:{result.manifest['id']}"
        else:
            old_text = _read_text_file(args.against, "snapshot")
            new_text = result.text
            old_label = args.against
            new_label = f"compiled:{result.manifest['id']}"

    old_sha = sha256_text(old_text)
    new_sha = sha256_text(new_text)
    if old_text == new_text:
        print(f"diff: identical sha256={old_sha} chars={len(old_text)}")
        return 0
    diff_lines = list(
        difflib.unified_diff(
            old_text.splitlines(),
            new_text.splitlines(),
            fromfile=old_label,
            tofile=new_label,
            lineterm="",
        )
    )
    if diff_lines:
        print("\n".join(diff_lines))
    body_lines = diff_lines[2:] if len(diff_lines) >= 2 else []
    added = sum(1 for line in body_lines if line.startswith("+"))
    removed = sum(1 for line in body_lines if line.startswith("-"))
    print(
        f"diff: changed old_sha256={old_sha} new_sha256={new_sha} "
        f"added={added} removed={removed}"
    )
    return 1


def cmd_check_live(args) -> int:
    result = _compile_from_args(args)
    emit_warnings(result.warnings)
    codync_home = resolve_codync_home(args.codync_home)
    load_token(codync_home)
    bot_id, _name, live_text = resolve_live_target(
        codync_home / "codync.db", result.target, "check-live"
    )
    live_sha = sha256_text(live_text)
    if live_text == result.text:
        print(
            f"check-live: match target={result.target} bot_id={bot_id} "
            f"chars={len(live_text)} sha256={live_sha}"
        )
        return 0
    print(
        f"check-live: drift target={result.target} bot_id={bot_id} "
        f"expected_sha256={result.bundle_sha256} live_sha256={live_sha} "
        f"expected_chars={result.chars} live_chars={len(live_text)}"
    )
    return 1


def cmd_apply(args) -> int:
    result = _compile_from_args(args)
    emit_warnings(result.warnings)
    if result.chars > APPLY_HARD_MAX_CHARS:
        raise BpcError(
            1,
            f"compiled output is {result.chars} characters, exceeding apply hard limit {APPLY_HARD_MAX_CHARS}",
        )
    codync_home = resolve_codync_home(args.codync_home)
    token = load_token(codync_home)
    port = get_port()
    db_path = codync_home / "codync.db"
    bot_id, _name, previous = resolve_live_target(db_path, result.target, "apply")
    if previous == result.text:
        print(
            f"apply: already matches target={result.target} bot_id={bot_id} "
            f"chars={result.chars} sha256={result.bundle_sha256}"
        )
        return 0
    if args.dry_run:
        print(
            f"apply: dry-run target={result.target} bot_id={bot_id} "
            f"current_chars={len(previous)} compiled_chars={result.chars} "
            f"current_sha256={sha256_text(previous)} "
            f"compiled_sha256={result.bundle_sha256}"
        )
        return 0
    state_dir = (
        Path(args.state_dir)
        if args.state_dir
        else codync_home / "bpc.manage" / "state"
    )
    snapshot = write_snapshot(
        state_dir, result.target, bot_id, previous, result
    )
    try:
        host_api(
            port,
            token,
            UPDATE_METHOD,
            {"id": bot_id, "description": result.text},
        )
    except BpcError as error:
        raise BpcError(
            error.code,
            f"{error.message} (rollback snapshot: {snapshot})",
        )
    observed = readback_description(db_path, bot_id)
    if observed != result.text:
        raise BpcError(
            1,
            f"apply: readback mismatch after updateBot for bot {bot_id}: "
            f"expected_sha256={result.bundle_sha256} "
            f"observed_sha256={sha256_text(observed)} "
            f"(rollback snapshot: {snapshot})",
        )
    print(
        f"apply: updated target={result.target} bot_id={bot_id} "
        f"chars={result.chars} sha256={result.bundle_sha256} "
        f"previous_sha256={sha256_text(previous)} snapshot={snapshot}"
    )
    return 0


def load_rollback_snapshot(path: str) -> dict:
    snapshot_path = Path(path)
    try:
        raw = snapshot_path.read_text(encoding="utf-8")
    except FileNotFoundError:
        raise BpcError(2, f"cannot read rollback snapshot (not found): {path}")
    except UnicodeDecodeError as error:
        raise BpcError(2, f"cannot read rollback snapshot (not valid UTF-8): {path}: {error}")
    except OSError as error:
        raise BpcError(2, f"cannot read rollback snapshot {path}: {error}")
    try:
        data = json.loads(raw)
    except json.JSONDecodeError as error:
        raise BpcError(1, f"rollback snapshot is not valid JSON ({path}): {error}")
    if not isinstance(data, dict):
        raise BpcError(1, "rollback snapshot must be a JSON object")
    if data.get("schema") != "bpc.manage/rollback/v1":
        raise BpcError(
            1, "rollback snapshot schema must be 'bpc.manage/rollback/v1'"
        )
    for field in ("target", "bot_id", "previous_description", "previous_sha256"):
        if field not in data:
            raise BpcError(1, f"rollback snapshot: missing required field '{field}'")
    for field in ("target", "bot_id", "previous_sha256"):
        if not isinstance(data[field], str) or not data[field]:
            raise BpcError(1, f"rollback snapshot.{field}: expected non-empty string")
    if not isinstance(data["previous_description"], str):
        raise BpcError(1, "rollback snapshot.previous_description: expected string")
    computed_sha = sha256_text(data["previous_description"])
    if data["previous_sha256"] != computed_sha:
        raise BpcError(
            1,
            f"rollback snapshot.previous_sha256 mismatch: declared={data['previous_sha256']} computed={computed_sha}",
        )
    if "previous_chars" in data:
        if not is_int(data["previous_chars"]) or data["previous_chars"] != len(
            data["previous_description"]
        ):
            raise BpcError(
                1,
                f"rollback snapshot.previous_chars mismatch: declared={data['previous_chars']} computed={len(data['previous_description'])}",
            )
    return data


def cmd_rollback(args) -> int:
    snapshot = load_rollback_snapshot(args.snapshot)
    codync_home = resolve_codync_home(args.codync_home)
    token = load_token(codync_home)
    port = get_port()
    db_path = codync_home / "codync.db"
    target = snapshot["target"]
    bot_id = snapshot["bot_id"]
    resolve_live_bot_by_id(db_path, bot_id, "rollback")
    current = readback_description(db_path, bot_id, "rollback")
    restore = snapshot["previous_description"]
    restore_sha = sha256_text(restore)
    if current == restore:
        print(
            f"rollback: already matches target={target} bot_id={bot_id} "
            f"chars={len(restore)} sha256={restore_sha}"
        )
        return 0
    if args.dry_run:
        print(
            f"rollback: dry-run target={target} bot_id={bot_id} "
            f"current_chars={len(current)} restore_chars={len(restore)} "
            f"current_sha256={sha256_text(current)} restore_sha256={restore_sha}"
        )
        return 0
    state_dir = (
        Path(args.state_dir)
        if args.state_dir
        else codync_home / "bpc.manage" / "state"
    )
    new_snapshot = write_snapshot_values(
        state_dir,
        target,
        bot_id,
        current,
        restore,
        len(restore),
        restore_sha,
    )
    try:
        host_api(
            port,
            token,
            UPDATE_METHOD,
            {"id": bot_id, "description": restore},
        )
    except BpcError as error:
        raise BpcError(
            error.code,
            f"{error.message} (new rollback snapshot: {new_snapshot})",
        )
    observed = readback_description(db_path, bot_id, "rollback")
    if observed != restore:
        raise BpcError(
            1,
            f"rollback: readback mismatch after updateBot for bot {bot_id}: "
            f"expected_sha256={restore_sha} observed_sha256={sha256_text(observed)} "
            f"(new rollback snapshot: {new_snapshot})",
        )
    print(
        f"rollback: restored target={target} bot_id={bot_id} "
        f"chars={len(restore)} sha256={restore_sha} "
        f"previous_sha256={sha256_text(current)} snapshot={new_snapshot}"
    )
    return 0


# --- CLI --------------------------------------------------------------------


def add_compile_options(parser: argparse.ArgumentParser, required: bool = True) -> None:
    parser.add_argument(
        "--profile",
        required=required,
        help="path to team_profile.json",
    )
    parser.add_argument(
        "--manifest",
        required=required,
        help="path to the bot manifest JSON file",
    )
    parser.add_argument(
        "--local-root",
        help="root directory for local: fragment references (default: manifest directory)",
    )
    parser.add_argument(
        "--builtin-root",
        help="root directory for builtin: fragment references (default: extension root)",
    )
    parser.add_argument(
        "--install-root",
        help="root directory for installed read-only on_demand documents",
    )
    parser.add_argument(
        "--codync-home", help="Codync home directory (default: CODYNC_HOME or ~/.codync)"
    )


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="bpc.manage",
        description="Validate, compile, install on_demand docs, diff, check-live, apply, and rollback Codync bot standing instructions.",
    )
    subparsers = parser.add_subparsers(dest="command", required=True)

    validate_profile = subparsers.add_parser(
        "validate-profile", help="validate team_profile.json only"
    )
    validate_profile.add_argument("--profile", required=True, help="path to team_profile.json")

    validate = subparsers.add_parser(
        "validate", help="validate profile, manifest, fragments, locks, variables, installed on_demand docs, and budget"
    )
    add_compile_options(validate)

    build = subparsers.add_parser(
        "build", help="compile standing instructions to a local file"
    )
    add_compile_options(build)
    build.add_argument("--out", required=True, help="output markdown file path")

    install_on_demand = subparsers.add_parser(
        "install-on-demand",
        help="install read-only on_demand documents to the bot-readable install root",
    )
    add_compile_options(install_on_demand)
    install_on_demand.add_argument(
        "--dry-run", action="store_true", help="show planned installs without writing"
    )

    diff = subparsers.add_parser(
        "diff", help="deterministically diff compiled output against a snapshot, live bot, or file pair"
    )
    add_compile_options(diff, required=False)
    diff.add_argument("--against", help="local snapshot file to compare against")
    diff.add_argument(
        "--live", action="store_true", help="compare compiled output against the live bot"
    )
    diff.add_argument("--left", help="left file for file-to-file diff")
    diff.add_argument("--right", help="right file for file-to-file diff")

    check_live = subparsers.add_parser(
        "check-live", help="read-only drift check against the live bot"
    )
    add_compile_options(check_live)

    apply = subparsers.add_parser(
        "apply", help="validate, snapshot, deploy via host updateBot, and read back"
    )
    add_compile_options(apply)
    apply.add_argument(
        "--state-dir",
        help="local rollback snapshot directory (default: <codync-home>/bpc.manage/state)",
    )
    apply.add_argument(
        "--dry-run", action="store_true", help="validate and show planned change without writing"
    )

    rollback = subparsers.add_parser(
        "rollback", help="restore a bot description from a bpc.manage/rollback/v1 snapshot via updateBot"
    )
    rollback.add_argument(
        "--snapshot", required=True, help="path to a bpc.manage/rollback/v1 snapshot JSON file"
    )
    rollback.add_argument(
        "--codync-home", help="Codync home directory (default: CODYNC_HOME or ~/.codync)"
    )
    rollback.add_argument(
        "--state-dir",
        help="local rollback snapshot directory (default: <codync-home>/bpc.manage/state)",
    )
    rollback.add_argument(
        "--dry-run", action="store_true", help="validate snapshot and show planned change without writing"
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        if args.command == "validate-profile":
            return cmd_validate_profile(args)
        if args.command == "validate":
            return cmd_validate(args)
        if args.command == "build":
            return cmd_build(args)
        if args.command == "install-on-demand":
            return cmd_install_on_demand(args)
        if args.command == "diff":
            return cmd_diff(args)
        if args.command == "check-live":
            return cmd_check_live(args)
        if args.command == "apply":
            return cmd_apply(args)
        if args.command == "rollback":
            return cmd_rollback(args)
        raise BpcError(2, f"unknown command: {args.command}")
    except BpcError as error:
        print(f"bpc.manage: error: {error.message}", file=sys.stderr)
        return error.code


if __name__ == "__main__":
    sys.exit(main())
