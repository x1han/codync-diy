"""Shared profile -> locked, crash-recoverable projection, check, doctor, maintenance.

Consumers: the root ``codync-diy`` CLI (``tools/cli.py``) and the legacy
``ops/codync-diy.py`` wrapper.  All projection writes go through the shared
storage primitives; validation goes through ``core.profile``.

Non-dry-run ``sync`` holds a per-``CODYNC_HOME`` exclusive file lock, renders
the blackboard and state bytes before touching any target, creates
exclusive backups, atomically writes each projection output, and writes
``diy/projections.json`` last as the commit point.  A crash before that commit
may leave already-written outputs and/or best-effort backups on disk; rerunning
``sync`` converges deterministically (already-new outputs report ``changed=no``)
and records only backups created by the successful run in ``projections.json``.
"""

from __future__ import annotations

import errno
import html
import importlib.util
import json
import os
import re
import shutil
import socket
import sqlite3
import stat
import subprocess
import sys
import tempfile
import time
from contextlib import contextmanager
from datetime import datetime, timezone
from importlib import resources
from pathlib import Path

from . import host as _host
from .profile import (
    ProfileValidationError,
    governance_mode,
    validate_team_profile,
)
from .storage import (
    StorageLockTimeout,
    StoragePathError,
    atomic_exclusive_backup,
    atomic_write_bytes as _shared_atomic_write_bytes,
    file_lock,
    path_is_within,
    resolve_path_checked,
)

VERSION = "0.8.0"
SYNC_LOCK_TIMEOUT = 30.0
AUDIT_HOURS_MIN = 1
AUDIT_HOURS_MAX = 720
AUDIT_ADMIN_HOT_PATH_SHARE_THRESHOLD = 0.30
AUDIT_MAIN_CHAT_EXEC_WARN_THRESHOLD = 5
AUDIT_TRUNCATED_SUMMARY_CHARS = 201
AUDIT_GROUP_BOT_MSG_BYTES_THRESHOLD = 1800
AUDIT_SEQ_DISPLAY_LIMIT = 20
INTAKE_SYNC_STATE_VERSION = 1
INTAKE_SYNC_LATEST_VERSION = 1
INTAKE_SYNC_ARCHIVE_THRESHOLD = 1600
INTAKE_SYNC_LATEST_LIMIT = 50
INTAKE_SYNC_PREVIEW_MAX_CHARS = 80
INTAKE_SYNC_LOCK_TIMEOUT = 1.0
INTAKE_SYNC_TIMER_UNIT = "codync-diy-intake.timer"
RETIRED_OUTREACH_TIMER_UNIT = "codync-outreach-deliver.timer"
HOST_CONNECTIVITY_TIMEOUT = 1.0
INTAKE_TOOL_NONCE_PREFIXES = (
    "outreach-brief-",
    "outreach-deliver-",
    "outreach-heartbeat-",
    "outreach-stuck-",
    "outreach-close-",
    "reach-",
    "speak-",
)
AUDIT_THREAD_GROUP_PREFIXES = ("thread-", "groupchat-", "thread-room-")
# Documented heuristic: a path-like token with a slash/backslash and a
# filename extension (for example artifacts/report.md or C:\tmp\a.log).
AUDIT_ARTIFACT_PATH_RE = re.compile(
    r"(?<![\w.-])(?:[A-Za-z]:)?(?:[^\s/\x5c`'\"()\[\]{}<>]+[/\x5c]|[/\x5c])+"
    r"[^\s/\x5c`'\"()\[\]{}<>]+\.[A-Za-z][A-Za-z0-9]{0,7}(?![A-Za-z0-9])"
)
AUDIT_COMMAND_PREFIX = r"(?:^|[;&|()\n`]\s*)(?:(?:sudo|env|command|time|xargs)\s+)*"
AUDIT_MUTATION_VERB_RE = re.compile(
    AUDIT_COMMAND_PREFIX
    + r"(?:rm|mv|cp|mkdir|rmdir|touch|chmod|chown|truncate|tee|dd)"
    r"(?=\s|$|[;&|()\n])"
)
AUDIT_SED_INPLACE_RE = re.compile(
    AUDIT_COMMAND_PREFIX + r"sed\b[^\n;&|]*?(?:\s-i\S*|\s--in-place\b)"
)
AUDIT_PERL_INPLACE_RE = re.compile(
    AUDIT_COMMAND_PREFIX + r"perl\b[^\n;&|]*?(?:\s-i\S*)"
)
AUDIT_GIT_MUTATION_RE = re.compile(
    AUDIT_COMMAND_PREFIX
    + r"git\b[^\n;&|]*?\s(?:commit|push|reset|checkout|merge|rebase)"
    r"(?=\s|$|[;&|()\n])"
)
AUDIT_GIT_TAG_RE = re.compile(
    AUDIT_COMMAND_PREFIX + r"git\b(?P<rest>[^\n;&|]*)"
)
AUDIT_REDIRECT_EXCLUDE_RE = re.compile(
    r"2\s*>\s*&1|(?:[0-9]+|&)?\s*>>?\s*/dev/null(?![A-Za-z0-9_./-])"
)
AUDIT_REDIRECT_RE = re.compile(r"(?<![<>&-])>>?")
AUDIT_GIT_TAG_READONLY_FLAGS = frozenset(
    {
        "-l",
        "-v",
        "--list",
        "-n",
        "--contains",
        "--no-contains",
        "--points-at",
        "--merged",
        "--no-merged",
        "--sort",
        "--format",
        "--column",
        "--omit-empty",
        "--verify",
    }
)
AUDIT_GIT_TAG_MUTATION_FLAGS = frozenset(
    {
        "-a",
        "-s",
        "-u",
        "-f",
        "-d",
        "-m",
        "-F",
        "-e",
        "--annotate",
        "--sign",
        "--local-user",
        "--force",
        "--delete",
        "--message",
        "--file",
        "--edit",
        "--cleanup",
    }
)
AUDIT_UNANSWERED_WAVE_WINDOW_MS = 10 * 60 * 1000
AUDIT_UNANSWERED_TARGET_WINDOW_MS = 10 * 60 * 1000
AUDIT_UNANSWERED_REPORT_LINK_LOOKBACK_MS = 24 * 3600 * 1000
AUDIT_UNANSWERED_CLAUSE_SPLIT_RE = re.compile(r"[。！？!?；;，,\n]+")
AUDIT_UNANSWERED_THANKS_CC_RE = re.compile(
    r"(?:感谢|谢谢|多谢|致谢|抄送|供参考|知悉|已同步|同步给|已处理|已修复|已确认"
    r"|\bcc\b|\bfyi\b|\bthanks?\b|\bthank\s+you\b|\bthx\b)",
    re.IGNORECASE,
)
AUDIT_UNANSWERED_TASK_TITLE_RE = re.compile(r'<task_brief\b[^>]*\btitle="([^"]*)"')
BLACKBOARD_BINDINGS_SCHEMA = "codync-diy/blackboard-bindings/v1"
PROJECTIONS_SCHEMA = "codync-diy/projections/v1"
SAFE_COMPONENT_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
BUNDLE_SHA_RE = re.compile(r"bundle_sha256=([0-9a-f]{64})")
IDENTITY_RE = re.compile(r"^(?:admin|lead)$")


def _filesystem_package_root() -> Path | None:
    try:
        root = resources.files("core")
    except (ModuleNotFoundError, TypeError):
        return None
    if isinstance(root, Path):
        return root.parent
    return None


PACKAGE_ROOT = _filesystem_package_root()


@contextmanager
def package_root_path():
    """Yield a filesystem root holding core/, extensions/, and schemas/.

    Filesystem checkouts/installs yield the real package root.  Archive (zip)
    imports materialize the whole package root for the context lifetime so
    extension scripts keep their sibling modules and templates.
    """
    try:
        root = resources.files("core").parent
    except (ModuleNotFoundError, TypeError) as error:
        raise CliError(2, f"cannot locate packaged resources: {error}") from error
    if isinstance(root, Path):
        yield root
        return
    with resources.as_file(root) as extracted:
        yield Path(extracted)


_WT_MANAGE_MODULE = None


def load_wt_manage():
    """Load extensions/wt.manage/wt_manage.py once, zip-safe."""
    global _WT_MANAGE_MODULE
    if _WT_MANAGE_MODULE is None:
        try:
            with package_root_path() as root:
                script = root / "extensions" / "wt.manage" / "wt_manage.py"
                if not script.is_file():
                    raise CliError(
                        2, f"cannot load wt.manage module: {script} is missing"
                    )
                spec = importlib.util.spec_from_file_location(
                    "codync_diy_wt_manage", script
                )
                if spec is None or spec.loader is None:
                    raise CliError(2, f"cannot load wt.manage module: {script}")
                module = importlib.util.module_from_spec(spec)
                spec.loader.exec_module(module)
                if not callable(getattr(module, "add_wt_parser", None)) or not callable(
                    getattr(module, "dispatch", None)
                ):
                    raise CliError(
                        2,
                        f"cannot load wt.manage module: {script} is missing add_wt_parser/dispatch",
                    )
            _WT_MANAGE_MODULE = module
        except CliError:
            raise
        except (Exception, SystemExit) as error:
            raise CliError(2, f"cannot load wt.manage module: {error}") from error
    return _WT_MANAGE_MODULE


_COMM_MANAGE_MODULE = None


def load_comm_manage():
    """Load extensions/comm.manage/comm_manage.py once, zip-safe."""
    global _COMM_MANAGE_MODULE
    if _COMM_MANAGE_MODULE is None:
        try:
            with package_root_path() as root:
                script = root / "extensions" / "comm.manage" / "comm_manage.py"
                if not script.is_file():
                    raise CliError(
                        2, f"cannot load comm.manage module: {script} is missing"
                    )
                spec = importlib.util.spec_from_file_location(
                    "codync_diy_comm_manage", script
                )
                if spec is None or spec.loader is None:
                    raise CliError(2, f"cannot load comm.manage module: {script}")
                module = importlib.util.module_from_spec(spec)
                spec.loader.exec_module(module)
                if not callable(getattr(module, "add_comm_parser", None)) or not callable(
                    getattr(module, "dispatch", None)
                ):
                    raise CliError(
                        2,
                        f"cannot load comm.manage module: {script} is missing add_comm_parser/dispatch",
                    )
            _COMM_MANAGE_MODULE = module
        except CliError:
            raise
        except (Exception, SystemExit) as error:
            raise CliError(2, f"cannot load comm.manage module: {error}") from error
    return _COMM_MANAGE_MODULE


class CliError(Exception):
    def __init__(self, code: int, message: str):
        super().__init__(message)
        self.code = code
        self.message = message


def sha256_bytes(data: bytes) -> str:
    import hashlib

    return hashlib.sha256(data).hexdigest()


def canonical_json(value) -> bytes:
    return json.dumps(
        value, ensure_ascii=False, sort_keys=True, separators=(",", ":")
    ).encode("utf-8")


def pretty_json_bytes(value) -> bytes:
    return (
        json.dumps(value, ensure_ascii=False, indent=2, sort_keys=True) + "\n"
    ).encode("utf-8")


def resolve_codync_home(explicit) -> Path:
    if explicit:
        return Path(explicit)
    env = os.environ.get("CODYNC_HOME")
    if env:
        return Path(env)
    return Path(os.path.expanduser("~")) / ".codync"


def redact(text: str, codync_home: Path) -> str:
    """Remove the host token and host absolute paths from displayed text."""
    result = text
    token_path = codync_home / "token"
    try:
        token = token_path.read_text(encoding="utf-8").strip()
    except OSError:
        token = ""
    if token:
        result = result.replace(token, "[REDACTED]")
    home_text = str(codync_home)
    if home_text and home_text != "/":
        result = result.replace(home_text, "$CODYNC_HOME")
    package_text = str(PACKAGE_ROOT) if PACKAGE_ROOT is not None else ""
    if package_text and package_text != "/":
        result = result.replace(package_text, "$REPO")
    return result


def atomic_write_bytes(path: Path, data: bytes, mode: int) -> None:
    _shared_atomic_write_bytes(path, data, mode)


def backup_existing(path: Path, stamp: str | None = None) -> Path:
    return atomic_exclusive_backup(path, path.read_bytes(), stamp=stamp)


def run_bpc(args: list[str], codync_home: Path) -> tuple[int, str, str]:
    env = dict(os.environ)
    env["CODYNC_HOME"] = str(codync_home)
    with package_root_path() as root:
        script = root / "extensions" / "bpc.manage" / "scripts" / "bpc_manage.py"
        proc = subprocess.run(
            [sys.executable, str(script)] + args,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            env=env,
        )
    return proc.returncode, proc.stdout, proc.stderr


def load_profile(
    path: Path, *, require_blackboard: bool = False
) -> tuple[dict, str]:
    try:
        raw = path.read_bytes()
    except FileNotFoundError:
        raise CliError(2, f"team profile not found: {path}")
    except OSError as error:
        raise CliError(2, f"cannot read team profile {path}: {error}")
    try:
        data = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as error:
        raise CliError(1, f"team profile is not valid JSON: {error}")
    if not isinstance(data, dict):
        raise CliError(1, "team profile must be a JSON object")
    effective = bool(require_blackboard) or ("blackboard" in data)
    try:
        validate_team_profile(
            data, allow_runtime=False, require_blackboard=effective
        )
    except ProfileValidationError as error:
        raise CliError(1, str(error)) from error
    return data, sha256_bytes(raw)


def load_manifests(manifests_dir: Path) -> list[tuple[Path, dict, str]]:
    if not manifests_dir.is_dir():
        raise CliError(2, f"manifests directory not found: {manifests_dir}")
    files = sorted(manifests_dir.glob("*.json"))
    if not files:
        raise CliError(2, f"no manifest JSON files in {manifests_dir}")
    result = []
    for path in files:
        try:
            raw = path.read_bytes()
            data = json.loads(raw.decode("utf-8"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError) as error:
            raise CliError(1, f"manifest {path.name} is unreadable or invalid: {error}")
        if not isinstance(data, dict):
            raise CliError(1, f"manifest {path.name} must be a JSON object")
        result.append((path, data, sha256_bytes(raw)))
    return result


def lookup_bot_cwd(codync_home: Path, target: str) -> tuple[str | None, Path | None]:
    """Read-only lookup of a live bot's config.cwd from the host database."""
    return _host.lookup_bot_cwd(codync_home, target)


def resolve_install_root(
    manifest_path: Path, manifest: dict, codync_home: Path, local_root: Path | None
) -> Path | None:
    """Compute the on-demand install root the same way for sync and check.

    Returns None when the manifest itself pins ``on_demand_install_root`` so
    bpc.manage resolves it relative to its own local root.
    """
    if manifest.get("on_demand_install_root"):
        return None
    target = manifest.get("deploy", {}).get("target", "")
    if not isinstance(target, str):
        target = ""
    bot_id, cwd = lookup_bot_cwd(codync_home, target)
    if cwd is not None:
        return cwd
    directory = bot_id or manifest.get("id")
    if not isinstance(directory, str) or not SAFE_COMPONENT_RE.match(directory):
        raise CliError(
            2, "cannot determine a safe bot install directory for manifest target"
        )
    return codync_home / "bots" / directory / "workspace"


def bpc_base_args(
    profile: Path,
    manifest_path: Path,
    manifest: dict,
    codync_home: Path,
    local_root: Path | None,
    builtin_root: Path | None,
) -> list[str]:
    args = [
        "--profile",
        str(profile),
        "--manifest",
        str(manifest_path),
    ]
    if local_root is not None:
        args += ["--local-root", str(local_root)]
    if builtin_root is not None:
        args += ["--builtin-root", str(builtin_root)]
    install_root = resolve_install_root(
        manifest_path, manifest, codync_home, local_root
    )
    if install_root is not None:
        args += ["--install-root", str(install_root)]
    return args


def parse_bundle_sha(text: str) -> str | None:
    match = BUNDLE_SHA_RE.search(text)
    return match.group(1) if match else None


def _merge_member(
    entries: dict,
    key: str,
    entry: dict,
    governance_role: str,
    default_key: str,
) -> None:
    caps = list(entry.get("capabilities") or [])
    if not caps:
        if governance_role == "member" and default_key.startswith("worker:"):
            caps = [default_key]
        elif governance_role == "member" and default_key.startswith("lens:"):
            caps = [default_key]
    record = entries.get(key)
    if record is None:
        entries[key] = {
            "name": entry.get("name", ""),
            "title": entry.get("title", ""),
            "governance_role": governance_role,
            "capabilities": list(caps),
        }
        return
    for cap in caps:
        if cap not in record["capabilities"]:
            record["capabilities"].append(cap)
    if record["governance_role"] == "member" and governance_role != "member":
        record["governance_role"] = governance_role


def build_blackboard_doc(profile: dict, profile_sha256: str) -> dict:
    entries: dict[str, dict] = {}
    admin = profile.get("admin")
    if isinstance(admin, dict):
        _merge_member(entries, "admin", admin, "admin", "admin")
    lead = profile.get("lead")
    if isinstance(lead, dict):
        _merge_member(entries, "lead", lead, "lead", "lead")
    workers = profile.get("workers")
    if isinstance(workers, dict):
        for key in sorted(workers):
            entry = workers[key]
            if isinstance(entry, dict):
                _merge_member(entries, key, entry, "member", "worker:code")
    lenses = profile.get("lenses")
    if isinstance(lenses, dict):
        for key in sorted(lenses):
            entry = lenses[key]
            if isinstance(entry, dict):
                _merge_member(entries, key, entry, "member", "lens:verdict_only")
    members = profile.get("members")
    if isinstance(members, dict):
        for key in sorted(members):
            entry = members[key]
            if not isinstance(entry, dict):
                continue
            gov = entry.get("governance_role", "member")
            _merge_member(entries, key, entry, gov, "")
    out_members = {}
    for key in sorted(entries):
        record = entries[key]
        caps = record["capabilities"]
        roles = []
        if record["governance_role"] in ("admin", "lead"):
            roles.append("coordinator")
        if any(cap.startswith("worker:") for cap in caps):
            roles.append("developer")
        if any(cap.startswith("lens:") for cap in caps):
            roles.append("verifier")
        lenses = [cap.split(":", 1)[1] for cap in caps if cap.startswith("lens:")]
        out_members[key] = {
            "name": record["name"],
            "title": record["title"],
            "governance_role": record["governance_role"],
            "capabilities": caps,
            "blackboard_roles": roles,
            "lenses": lenses,
        }
    organization = profile.get("organization")
    if not isinstance(organization, dict):
        organization = profile.get("company")
    company = profile.get("company")
    doc = {
        "schema": BLACKBOARD_BINDINGS_SCHEMA,
        "source_sha256": profile_sha256,
        "organization": {
            "id": organization.get("id", ""),
            "name": organization.get("name", ""),
        },
        "company": {
            "id": company.get("id", "") if isinstance(company, dict) else "",
            "name": company.get("name", "") if isinstance(company, dict) else "",
        },
        "members": out_members,
    }
    companies = profile.get("companies")
    if isinstance(companies, list):
        doc["companies"] = [
            {"id": item.get("id", ""), "name": item.get("name", "")}
            for item in companies
            if isinstance(item, dict)
        ]
    return doc


def parse_json_object(path: Path, label: str, missing_code: int = 1):
    try:
        raw = path.read_bytes()
    except FileNotFoundError:
        raise CliError(missing_code, f"{label} not found: {path}")
    except OSError as error:
        raise CliError(2, f"cannot read {label} {path}: {error}")
    try:
        data = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as error:
        raise CliError(1, f"{label} is not valid JSON: {error}")
    if not isinstance(data, dict):
        raise CliError(1, f"{label} must be a JSON object")
    return data, raw


def ensure_home_outside_repo(codync_home: Path) -> None:
    if PACKAGE_ROOT is None:
        return
    home_real = Path(os.path.realpath(str(codync_home)))
    repo_real = Path(os.path.realpath(str(PACKAGE_ROOT)))
    try:
        home_real.relative_to(repo_real)
    except ValueError:
        return
    raise CliError(
        2,
        "codync home resolves inside the public repository; refusing to write projections",
    )


def command_sync(args) -> int:
    codync_home = resolve_codync_home(args.codync_home)
    ensure_home_outside_repo(codync_home)
    if getattr(args, "dry_run", False):
        return _command_sync_locked(args, codync_home)
    resolved_home = Path(os.path.realpath(str(codync_home)))
    lock_path = resolved_home / ".sync.lock"
    try:
        with file_lock(lock_path, timeout=SYNC_LOCK_TIMEOUT, name="codync sync"):
            return _command_sync_locked(args, codync_home)
    except StorageLockTimeout as error:
        raise CliError(
            2, redact(f"cannot acquire sync lock: {error}", codync_home)
        ) from error


def _command_sync_locked(args, codync_home: Path) -> int:
    profile_path = (
        Path(args.profile)
        if args.profile
        else codync_home / "diy" / "team_profile.json"
    )
    manifests_dir = (
        Path(args.manifests_dir)
        if args.manifests_dir
        else profile_path.parent / "manifests"
    )
    local_root = Path(args.local_root) if args.local_root else None
    builtin_root = Path(args.builtin_root) if args.builtin_root else None
    dry_run = bool(getattr(args, "dry_run", False))
    require_blackboard = bool(getattr(args, "require_blackboard", False))

    # 1. Profile validation through bpc.manage (same schema authority).
    code, out, err = run_bpc(
        ["validate-profile", "--profile", str(profile_path)], codync_home
    )
    if code != 0:
        detail = redact((err or out).strip(), codync_home)
        print(f"codync-diy sync: profile validation failed (exit {code})", file=sys.stderr)
        if detail:
            print(detail, file=sys.stderr)
        return code
    profile, profile_sha = load_profile(
        profile_path, require_blackboard=require_blackboard
    )
    blackboard_configured = "blackboard" in profile
    manifest_entries = load_manifests(manifests_dir)

    # 2. Drive bpc.manage compile / read-only on_demand install per manifest.
    manifest_state = {}
    for manifest_path, manifest, manifest_sha in manifest_entries:
        base = bpc_base_args(
            profile_path,
            manifest_path,
            manifest,
            codync_home,
            local_root,
            builtin_root,
        )
        install_args = ["install-on-demand"] + base
        if dry_run:
            install_args.append("--dry-run")
        code, out, err = run_bpc(install_args, codync_home)
        if code != 0:
            detail = redact((err or out).strip(), codync_home)
            print(
                f"codync-diy sync: install-on-demand failed for {manifest_path.name} "
                f"(exit {code})",
                file=sys.stderr,
            )
            if detail:
                print(detail, file=sys.stderr)
            return code
        installed = 0
        for line in out.splitlines():
            match = re.search(r"installed=(\d+)", line)
            if match and line.startswith("install-on-demand: ok"):
                installed = int(match.group(1))
        if dry_run:
            print(
                f"  [dry-run] bpc.manage: manifest={manifest_path.name} "
                f"would_install={installed}"
            )
            continue
        code, out, err = run_bpc(["validate"] + base, codync_home)
        if code != 0:
            detail = redact((err or out).strip(), codync_home)
            print(
                f"codync-diy sync: validate failed for {manifest_path.name} "
                f"(exit {code})",
                file=sys.stderr,
            )
            if detail:
                print(detail, file=sys.stderr)
            return code
        compiled_sha = parse_bundle_sha(out)
        if not compiled_sha:
            print(
                f"codync-diy sync: validate output missing bundle sha256 for "
                f"{manifest_path.name}",
                file=sys.stderr,
            )
            return 2
        if getattr(args, "apply", False):
            code, out, err = run_bpc(
                ["apply"] + base + ["--codync-home", str(codync_home)],
                codync_home,
            )
            if code != 0:
                detail = redact((err or out).strip(), codync_home)
                print(
                    f"codync-diy sync: apply failed for {manifest_path.name} "
                    f"(exit {code})",
                    file=sys.stderr,
                )
                if detail:
                    print(detail, file=sys.stderr)
                return code
        manifest_state[manifest_path.name] = {
            "manifest_sha256": manifest_sha,
            "compiled_sha256": compiled_sha,
        }
        print(
            f"  [ok] bpc.manage: manifest={manifest_path.name} "
            f"compiled_sha256={compiled_sha}"
            + (f" installed_on_demand={installed}" if installed else "")
        )

    # 3. Outreach projection is retired: never read, back up, or write
    # $CODYNC_HOME/outreach/group_policy.json; record retired state only.

    # 4. Pre-render blackboard team bindings bytes/hashes when configured.
    blackboard_path = codync_home / "blackboard" / "team_bindings.json"
    blackboard_bytes = None
    blackboard_sha = None
    bb_old_bytes = None
    bb_old_sha = None
    bb_changed = False
    if blackboard_configured:
        blackboard_doc = build_blackboard_doc(profile, profile_sha)
        blackboard_bytes = pretty_json_bytes(blackboard_doc)
        blackboard_sha = sha256_bytes(blackboard_bytes)
        if blackboard_path.exists():
            try:
                bb_old_bytes = blackboard_path.read_bytes()
            except OSError as error:
                raise CliError(2, f"cannot read existing blackboard bindings: {error}")
            bb_old_sha = sha256_bytes(bb_old_bytes)
        bb_changed = bb_old_bytes is None or bb_old_bytes != blackboard_bytes

    if dry_run:
        print("  [skipped] outreach (retired)")
        if blackboard_configured:
            print(
                f"  [dry-run] blackboard: path=blackboard/team_bindings.json "
                f"changed={'yes' if bb_changed else 'no'} file_sha256={blackboard_sha}"
            )
        else:
            print("  [skipped] blackboard (not configured)")
        print("codync-diy sync: dry-run (no files written)")
        return 0

    # 5. Create exclusive backups, pre-render state, then write outputs with
    # diy/projections.json last as the commit point.
    bb_backup = None
    if blackboard_configured and bb_changed and bb_old_bytes is not None:
        bb_backup = backup_existing(blackboard_path).name

    if blackboard_configured:
        blackboard_state = {
            "path": "blackboard/team_bindings.json",
            "file_sha256": blackboard_sha,
            "previous_file_sha256": bb_old_sha,
            "backup": bb_backup,
        }
    else:
        blackboard_state = {"skipped": True}
    state = {
        "schema": PROJECTIONS_SCHEMA,
        "profile_sha256": profile_sha,
        "outreach": {"retired": True},
        "blackboard": blackboard_state,
        "manifests": manifest_state,
    }
    state_path = codync_home / "diy" / "projections.json"
    state_bytes = pretty_json_bytes(state)

    print("  [skipped] outreach (retired)")
    if blackboard_configured:
        if bb_changed:
            atomic_write_bytes(blackboard_path, blackboard_bytes, 0o644)
        print(
            f"  [ok] blackboard: path=blackboard/team_bindings.json "
            f"changed={'yes' if bb_changed else 'no'} file_sha256={blackboard_sha}"
            + (f" backup={bb_backup}" if bb_backup else "")
        )
    else:
        print("  [skipped] blackboard (not configured)")
    atomic_write_bytes(state_path, state_bytes, 0o600)
    print(
        f"  [ok] state: path=diy/projections.json "
        f"profile_sha256={profile_sha}"
    )
    print("codync-diy sync: ok")
    return 0


def _step(lines: list[str], status: str, name: str, detail: str) -> None:
    lines.append(f"[{status}] {name}: {detail}")


def command_check(args) -> int:
    codync_home = resolve_codync_home(args.codync_home)
    profile_path = (
        Path(args.profile)
        if args.profile
        else codync_home / "diy" / "team_profile.json"
    )
    manifests_dir = (
        Path(args.manifests_dir)
        if args.manifests_dir
        else profile_path.parent / "manifests"
    )
    local_root = Path(args.local_root) if args.local_root else None
    builtin_root = Path(args.builtin_root) if args.builtin_root else None

    lines: list[str] = []
    failures: list[tuple[int, str]] = []

    def record(code: int, name: str, detail: str) -> None:
        if code == 0:
            _step(lines, "ok", name, detail)
        elif code == 2:
            _step(lines, "UNDECIDABLE", name, detail)
            failures.append((2, name))
        else:
            _step(lines, "FAIL", name, detail)
            failures.append((1, name))

    # 1. Profile validation + hash.
    profile = None
    profile_sha = None
    profile_code, profile_out, profile_err = run_bpc(
        ["validate-profile", "--profile", str(profile_path)], codync_home
    )
    if profile_code == 0:
        try:
            profile, profile_sha = load_profile(
                profile_path,
                require_blackboard=bool(getattr(args, "require_blackboard", False)),
            )
            record(0, "profile", f"valid sha256={profile_sha}")
        except CliError as error:
            record(error.code, "profile", redact(error.message, codync_home))
    else:
        detail = redact((profile_err or profile_out).strip().splitlines()[-1]
                        if (profile_err or profile_out).strip() else "validation failed",
                        codync_home)
        record(profile_code if profile_code in (1, 2) else 1, "profile", detail)

    # 2. Projection state.
    state_path = codync_home / "diy" / "projections.json"
    state = None
    try:
        state, _state_raw = parse_json_object(
            state_path, "projection state", missing_code=2
        )
        if state.get("schema") != PROJECTIONS_SCHEMA:
            raise CliError(2, "projection state has an unexpected schema")
        record(0, "state", "diy/projections.json readable")
    except CliError as error:
        record(error.code, "state", redact(error.message, codync_home))

    # 3. Profile hash consistency against state.
    if profile_sha is not None and state is not None:
        recorded = state.get("profile_sha256")
        if recorded == profile_sha:
            record(0, "profile-hash", f"matches state sha256={profile_sha}")
        else:
            record(
                1,
                "profile-hash",
                f"drift profile_sha256={profile_sha} state={recorded}",
            )

    # 4. Outreach projection is retired; report skipped only.
    lines.append("[skipped] outreach (retired)")

    # 5. Blackboard projection hash consistency (or explicit skip).
    if profile is not None:
        if "blackboard" not in profile:
            lines.append("[skipped] blackboard (not configured)")
        elif profile_sha is not None and state is not None:
            blackboard_state = state.get("blackboard")
            blackboard_path = codync_home / "blackboard" / "team_bindings.json"
            try:
                expected_doc = build_blackboard_doc(profile, profile_sha)
                expected_bytes = pretty_json_bytes(expected_doc)
                expected_sha = sha256_bytes(expected_bytes)
                try:
                    actual_raw = blackboard_path.read_bytes()
                except FileNotFoundError:
                    raise CliError(1, "blackboard team_bindings.json not found")
                except OSError as error:
                    raise CliError(2, f"cannot read blackboard bindings: {error}")
                actual_sha = sha256_bytes(actual_raw)
                recorded = (
                    blackboard_state.get("file_sha256")
                    if isinstance(blackboard_state, dict)
                    else None
                )
                if actual_sha == expected_sha == recorded:
                    record(
                        0,
                        "blackboard-hash",
                        f"team_bindings.json matches sha256={actual_sha}",
                    )
                else:
                    record(
                        1,
                        "blackboard-hash",
                        f"drift file_sha256={actual_sha} expected={expected_sha} "
                        f"state={recorded}",
                    )
            except CliError as error:
                record(error.code, "blackboard-hash", redact(error.message, codync_home))

    # 6. Per-manifest bpc.manage validate + check-live + recorded hashes.
    try:
        manifest_entries = load_manifests(manifests_dir)
    except CliError as error:
        record(error.code, "manifests", redact(error.message, codync_home))
        manifest_entries = []
    state_manifests = (
        state.get("manifests") if isinstance(state, dict) else None
    )
    if not isinstance(state_manifests, dict):
        state_manifests = {}
    for manifest_path, manifest, manifest_sha in manifest_entries:
        name = manifest_path.name
        base = bpc_base_args(
            profile_path,
            manifest_path,
            manifest,
            codync_home,
            local_root,
            builtin_root,
        )
        recorded = state_manifests.get(name)
        if not isinstance(recorded, dict):
            record(1, f"manifest-hash:{name}", "manifest not recorded in state")
        elif recorded.get("manifest_sha256") != manifest_sha:
            record(
                1,
                f"manifest-hash:{name}",
                f"drift manifest_sha256={manifest_sha} "
                f"state={recorded.get('manifest_sha256')}",
            )
        else:
            record(0, f"manifest-hash:{name}", f"sha256={manifest_sha}")
        val_code, val_out, val_err = run_bpc(["validate"] + base, codync_home)
        compiled_sha = parse_bundle_sha(val_out)
        if val_code == 0 and compiled_sha:
            if isinstance(recorded, dict) and recorded.get("compiled_sha256") == compiled_sha:
                record(
                    0,
                    f"bpc.manage:{name}",
                    f"validate ok compiled_sha256={compiled_sha}",
                )
            else:
                record(
                    1,
                    f"bpc.manage:{name}",
                    f"compiled_sha256 drift compiled={compiled_sha} "
                    f"state={recorded.get('compiled_sha256') if isinstance(recorded, dict) else None}",
                )
        else:
            detail = redact(
                (val_err or val_out).strip(), codync_home
            )
            detail = " | ".join(detail.splitlines()[-3:]) if detail else "validate failed"
            record(
                val_code if val_code in (1, 2) else 1,
                f"bpc.manage:{name}",
                detail,
            )
        live_code, live_out, live_err = run_bpc(
            ["check-live"] + base + ["--codync-home", str(codync_home)],
            codync_home,
        )
        live_text = (live_out or "").strip()
        if live_code == 0:
            record(
                0,
                f"check-live:{name}",
                redact(live_text.splitlines()[-1] if live_text else "match", codync_home),
            )
        else:
            detail = redact(
                (live_err or live_out).strip(), codync_home
            )
            detail = " | ".join(detail.splitlines()[-3:]) if detail else "check-live failed"
            record(
                live_code if live_code in (1, 2) else 1,
                f"check-live:{name}",
                detail,
            )

    print("codync-diy check:")
    for line in lines:
        print("  " + line)
    if failures:
        code = 2 if any(item[0] == 2 for item in failures) else 1
        label = "undecidable" if code == 2 else "failed"
        print(f"codync-diy check: {label} ({len(failures)} issue(s))")
        return code
    print("codync-diy check: ok")
    return 0




# --- doctor / lifecycle helpers ---------------------------------------------


REQUIRED_DB_COLUMNS = _host.REQUIRED_DB_COLUMNS


def _check_db_schema(db_path: Path) -> tuple[int, str]:
    return _host.check_db_schema(db_path, REQUIRED_DB_COLUMNS)


def _timer_check(unit: str = INTAKE_SYNC_TIMER_UNIT) -> tuple[int, str]:
    systemctl = shutil.which("systemctl")
    if systemctl is None:
        return 0, "skipped (systemctl unavailable on this host)"
    try:
        proc = subprocess.run(
            [systemctl, "--user", "is-active", unit],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=5,
        )
    except (OSError, subprocess.TimeoutExpired) as error:
        return 2, f"cannot query timer state: {error}"
    state = (proc.stdout or proc.stderr or "").strip()
    if proc.returncode == 0 and state == "active":
        return 0, f"{unit} is active"
    return 1, f"{unit} state={state or 'unknown'}"


def _retired_timer_check(unit: str = RETIRED_OUTREACH_TIMER_UNIT) -> tuple[int, str]:
    """Retired units must not be active; inactive/missing is retired/skipped."""
    systemctl = shutil.which("systemctl")
    if systemctl is None:
        return 0, f"{unit} retired (systemctl unavailable; skipped)"
    try:
        proc = subprocess.run(
            [systemctl, "--user", "is-active", unit],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=5,
        )
    except (OSError, subprocess.TimeoutExpired) as error:
        return 2, f"cannot query retired timer state: {error}"
    state = (proc.stdout or proc.stderr or "").strip()
    if state == "active":
        return 1, f"{unit} retired unit is unexpectedly active"
    return 0, f"{unit} retired (state={state or 'unknown'})"


def _host_connectivity_check(codync_home: Path) -> tuple[int, str]:
    """Read-only local connectivity check: token readable + loopback TCP port."""
    try:
        _host.load_token(codync_home)
    except _host.HostError as error:
        return 1, f"host token unreadable: {error}"
    try:
        port = _host.get_port()
    except _host.HostError as error:
        return 1, str(error)
    try:
        with socket.create_connection(
            ("127.0.0.1", port), timeout=HOST_CONNECTIVITY_TIMEOUT
        ):
            pass
    except OSError as error:
        return 1, f"host port 127.0.0.1:{port} unreachable: {error}"
    return 0, f"host token readable; port 127.0.0.1:{port} reachable"


# --- read-only group I/O audit (doctor --audit-io) ---------------------------


def _audit_seqs(seqs: list) -> str:
    shown = [str(seq) for seq in seqs[:AUDIT_SEQ_DISPLAY_LIMIT]]
    text = ",".join(shown) if shown else "none"
    if len(seqs) > AUDIT_SEQ_DISPLAY_LIMIT:
        text += f" +{len(seqs) - AUDIT_SEQ_DISPLAY_LIMIT} more"
    return text


def _audit_pct(count: int, total: int) -> str:
    if total <= 0:
        return "0.0%"
    return f"{(100.0 * count / total):.1f}%"


def _audit_tool_info(data: dict) -> tuple[str, str, dict, str]:
    raw_title = data.get("title")
    title = raw_title if isinstance(raw_title, str) else ""
    raw_tool = data.get("tool")
    tool = raw_tool if isinstance(raw_tool, dict) else {}
    raw_name = tool.get("name")
    tool_name = raw_name if isinstance(raw_name, str) else ""
    raw_input = data.get("input")
    if raw_input is None:
        raw_input = data.get("arguments")
    if isinstance(raw_input, dict):
        return title, tool_name, raw_input, ""
    if isinstance(raw_input, str):
        try:
            parsed = json.loads(raw_input)
        except (TypeError, ValueError):
            return title, tool_name, {}, raw_input
        if isinstance(parsed, dict):
            return title, tool_name, parsed, ""
        return title, tool_name, {}, raw_input
    return title, tool_name, {}, ""


def _audit_input_bot_id(inp: dict) -> str | None:
    for key in ("botId", "bot_id"):
        value = inp.get(key)
        if isinstance(value, str) and value:
            return value
    return None


def _audit_command(data: dict, inp: dict, raw_input: str) -> str:
    if raw_input.strip():
        return raw_input
    for key in ("command", "cmd"):
        value = inp.get(key)
        if isinstance(value, str) and value.strip():
            return value
    return ""


def _git_tag_command_mutates(segment: str) -> bool:
    tokens = segment.split()
    git_indexes = [
        index for index, token in enumerate(tokens) if token in ("git", "git.exe")
    ]
    if not git_indexes:
        return False
    git_index = git_indexes[0]
    tokens = tokens[git_index:]
    try:
        tag_index = tokens.index("tag", 1)
    except ValueError:
        return False
    args = tokens[tag_index + 1 :]
    if not args:
        return False
    readonly = False
    after_double_dash = False
    for arg in args:
        if after_double_dash:
            if not readonly:
                return True
            continue
        if arg == "--":
            after_double_dash = True
            continue
        if arg in AUDIT_GIT_TAG_MUTATION_FLAGS:
            return True
        if arg.startswith("--"):
            if arg.split("=", 1)[0] in AUDIT_GIT_TAG_READONLY_FLAGS:
                readonly = True
            continue
        if arg.startswith("-"):
            letters = arg[1:]
            if set(letters) & set("asufdmFe"):
                return True
            if letters and letters[0] == "n" and letters[1:].isdigit():
                readonly = True
                continue
            if letters and all(ch in "lvn" for ch in letters):
                readonly = True
                continue
            continue
        if not readonly:
            return True
    return not readonly


def _command_is_write_op(command: str) -> bool:
    if not isinstance(command, str) or not command.strip():
        return False
    cleaned = AUDIT_REDIRECT_EXCLUDE_RE.sub(" ", command)
    if AUDIT_REDIRECT_RE.search(cleaned):
        return True
    for pattern in (
        AUDIT_MUTATION_VERB_RE,
        AUDIT_SED_INPLACE_RE,
        AUDIT_PERL_INPLACE_RE,
        AUDIT_GIT_MUTATION_RE,
    ):
        if pattern.search(command):
            return True
    for match in AUDIT_GIT_TAG_RE.finditer(command):
        if _git_tag_command_mutates(match.group(0).strip()):
            return True
    return False


def _audit_profile_admin_names(profile: dict) -> list[str]:
    names: list[str] = []

    def add(value) -> None:
        if isinstance(value, str) and value.strip():
            names.append(value.strip())

    admin = profile.get("admin")
    if isinstance(admin, dict):
        add(admin.get("name"))
    members = profile.get("members")
    if isinstance(members, dict):
        for entry in members.values():
            if isinstance(entry, dict) and entry.get("governance_role") == "admin":
                add(entry.get("name"))
    return names


def _audit_admin_aliases(admin_row: dict | None, profile: dict) -> list[str]:
    raw_names: list[str] = []
    if isinstance(admin_row, dict):
        config = admin_row.get("config")
        if isinstance(config, dict):
            name = config.get("name")
            if isinstance(name, str) and name.strip():
                raw_names.append(name.strip())
    raw_names.extend(_audit_profile_admin_names(profile))
    aliases: list[str] = []
    seen: set[str] = set()
    for name in raw_names:
        candidates = [name]
        for sep in (" - ", " — ", " – "):
            if sep in name:
                prefix = name.split(sep, 1)[0].strip()
                if prefix:
                    candidates.append(prefix)
                break
        for candidate in candidates:
            key = candidate.casefold()
            if candidate and key not in seen:
                seen.add(key)
                aliases.append(candidate)
    return aliases


def _audit_mention_regex(aliases: list[str]):
    if not aliases:
        return None
    ordered = sorted(aliases, key=len, reverse=True)
    alternatives = "|".join(re.escape(alias) for alias in ordered)
    return re.compile(
        r"(?<![A-Za-z0-9])@(?:" + alternatives + r")(?![A-Za-z0-9])",
        re.IGNORECASE,
    )


def _audit_manifest_role(manifest: dict, profile: dict) -> str | None:
    role = manifest.get("role")
    if role in ("admin", "lead", "worker", "lens"):
        return role
    if role != "member":
        return None
    manifest_id = manifest.get("id")
    members = profile.get("members")
    if not isinstance(manifest_id, str) or not isinstance(members, dict):
        return None
    entry = members.get(manifest_id)
    if not isinstance(entry, dict):
        return None
    governance_role = entry.get("governance_role")
    if governance_role in ("admin", "lead"):
        return governance_role
    capabilities = entry.get("capabilities")
    if not isinstance(capabilities, list):
        capabilities = []
    has_worker = any(
        isinstance(cap, str) and cap.startswith("worker:") for cap in capabilities
    )
    has_lens = any(
        isinstance(cap, str) and cap.startswith("lens:") for cap in capabilities
    )
    if has_worker:
        return "worker"
    if has_lens:
        return "lens"
    return None


def _audit_bot_candidates(bot_rows: list[dict]) -> list[dict]:
    candidates: list[dict] = []
    for row in bot_rows:
        if row.get("deleted") or row.get("malformed"):
            continue
        row_id = row.get("id")
        if not isinstance(row_id, str) or row_id.startswith("thread-"):
            continue
        config = row.get("config")
        if not isinstance(config, dict):
            continue
        if config.get("kind") == "group" or config.get("hidden"):
            continue
        candidates.append(row)
    return candidates


def _audit_resolve_target(
    target: str, candidates: list[dict]
) -> tuple[dict | None, str | None]:
    wanted = target.strip().lower()
    if not wanted:
        return None, "empty"
    exact = [row for row in candidates if row["id"].lower() == wanted]
    if len(exact) > 1:
        return None, "ambiguous"
    if exact:
        return exact[0], None
    by_name = [
        row
        for row in candidates
        if isinstance(row["config"].get("name"), str)
        and row["config"]["name"].lower() == wanted
    ]
    if len(by_name) > 1:
        return None, "ambiguous"
    if by_name:
        return by_name[0], None
    token = [
        row
        for row in candidates
        if isinstance(row["config"].get("name"), str)
        and wanted in row["config"]["name"].lower().split()
    ]
    if len(token) > 1:
        return None, "ambiguous"
    if token:
        return token[0], None
    return None, None


def _audit_build_roles(
    profile: dict, manifest_entries: list, bot_rows: list[dict]
) -> tuple[dict | None, str | None]:
    try:
        mode = governance_mode(profile)
    except ProfileValidationError:
        return None, "governance mode undecidable"
    candidates = _audit_bot_candidates(bot_rows)
    target_role: dict[str, str] = {}
    canonical_role: dict[str, str] = {}
    role_map: dict[str, str] = {}
    by_role: dict[str, list[dict]] = {
        "admin": [],
        "lead": [],
        "worker": [],
        "lens": [],
    }
    seen_entries: set[tuple[str, str]] = set()
    for _path, manifest, _sha in manifest_entries:
        if not isinstance(manifest, dict):
            return None, "manifest is not an object"
        deploy = manifest.get("deploy")
        target = deploy.get("target") if isinstance(deploy, dict) else None
        if not isinstance(target, str) or not target.strip():
            return None, "manifest deploy target missing or invalid"
        target = target.strip()
        role = _audit_manifest_role(manifest, profile)
        if role is None:
            return None, "manifest role could not be resolved"
        previous = target_role.get(target)
        if previous is not None and previous != role:
            return None, "duplicate deploy target with conflicting roles"
        target_role[target] = role
        row, problem = _audit_resolve_target(target, candidates)
        if problem == "ambiguous":
            return None, "ambiguous deploy target resolution"
        canonical = row["id"] if row is not None else target
        previous_canonical = canonical_role.get(canonical)
        if previous_canonical is not None and previous_canonical != role:
            return None, "duplicate live target with conflicting roles"
        canonical_role[canonical] = role
        role_map[target] = role
        role_map[canonical] = role
        key = (canonical, role)
        if key not in seen_entries:
            seen_entries.add(key)
            by_role[role].append(
                {"target": target, "id": canonical, "row": row}
            )
    for role in ("admin", "lead"):
        distinct = {item["id"] for item in by_role[role]}
        if len(distinct) > 1:
            return None, f"multiple {role} targets"
    if mode not in ("mbe_with_lead", "single_admin"):
        return None, "unsupported governance mode"
    if mode == "mbe_with_lead":
        if not by_role["admin"] or not by_role["lead"]:
            return None, "mbe_with_lead requires admin and lead manifests"
    elif not by_role["admin"]:
        return None, "single_admin requires an admin manifest"
    admin = by_role["admin"][0]
    lead = by_role["lead"][0] if by_role["lead"] else None
    return {
        "mode": mode,
        "role_map": role_map,
        "admin_id": admin["id"],
        "admin_target": admin["target"],
        "admin_row": admin["row"],
        "lead_id": lead["id"] if lead is not None else None,
        "lead_target": lead["target"] if lead is not None else None,
    }, None


def _audit_active_groups(bot_rows: list[dict]) -> list[dict]:
    groups: list[dict] = []
    for row in bot_rows:
        if row.get("deleted") or row.get("malformed"):
            continue
        config = row.get("config")
        if not isinstance(config, dict) or config.get("kind") != "group":
            continue
        members = config.get("members")
        if not isinstance(members, list) or len(members) < 3:
            continue
        if not all(isinstance(member, str) and member for member in members):
            continue
        groups.append(row)
    return groups


def _resolve_active_group_ref(
    groups: list[dict], ref: str
) -> tuple[dict | None, str | None]:
    matches = [
        group
        for group in groups
        if group["id"] == ref
        or (
            isinstance(group["config"].get("name"), str)
            and group["config"]["name"] == ref
        )
    ]
    if len(matches) == 1:
        return matches[0], None
    if not matches:
        return None, "group not found"
    return None, "group reference not uniquely resolved"


def _audit_main_group(
    profile: dict, mode: str, groups: list[dict], lead_id: str | None
) -> tuple[dict | None, str | None]:
    blackboard = profile.get("blackboard")
    primary = None
    if isinstance(blackboard, dict):
        value = blackboard.get("primary_group")
        if isinstance(value, str) and value.strip():
            primary = value
    if primary is not None:
        group, error = _resolve_active_group_ref(groups, primary)
        if group is not None:
            return group, None
        return None, f"primary group {error}"
    if mode == "mbe_with_lead" and lead_id is not None:
        matches = [group for group in groups if lead_id in group["config"]["members"]]
        if len(matches) == 1:
            return matches[0], None
        if not matches:
            return None, "no lead-containing main group"
        return None, "multiple lead-containing main groups"
    return None, "main group not resolvable"


def _audit_metric_admin_hot_path(
    mode: str,
    groups: list[dict],
    entries: list[dict],
    admin_id: str,
    lead_id: str | None,
    mention_re,
) -> tuple[str, str, bool]:
    if mode == "single_admin":
        return "skipped", "governance.mode=single_admin", False
    target_groups = [
        group
        for group in groups
        if admin_id in group["config"]["members"]
        and lead_id in group["config"]["members"]
    ]
    if not target_groups:
        detail = (
            f"groups=0 admin_messages=0/0 ({_audit_pct(0, 0)}) lead_messages=0 "
            f"admin_mentions=0/0 ({_audit_pct(0, 0)})"
        )
        return "ok", detail, False
    group_members = {
        group["id"]: set(group["config"]["members"]) for group in target_groups
    }
    total = 0
    admin_messages = 0
    lead_messages = 0
    non_admin_messages = 0
    admin_mentions = 0
    for entry in entries:
        if entry.get("kind") != "agent":
            continue
        group_id = entry.get("bot_id")
        if group_id not in group_members:
            continue
        data = entry.get("data")
        if not isinstance(data, dict):
            continue
        author = data.get("author")
        if not isinstance(author, str) or author not in group_members[group_id]:
            continue
        text = data.get("text")
        if isinstance(text, str) and text.strip() == "(pass)":
            continue
        total += 1
        if author == admin_id:
            admin_messages += 1
            continue
        if author == lead_id:
            lead_messages += 1
        non_admin_messages += 1
        if (
            mention_re is not None
            and isinstance(text, str)
            and mention_re.search(text)
        ):
            admin_mentions += 1
    admin_share = admin_messages / total if total else 0.0
    mention_share = (
        admin_mentions / non_admin_messages if non_admin_messages else 0.0
    )
    warn = total > 0 and (
        admin_share > AUDIT_ADMIN_HOT_PATH_SHARE_THRESHOLD
        or mention_share > AUDIT_ADMIN_HOT_PATH_SHARE_THRESHOLD
        or admin_messages > lead_messages
    )
    detail = (
        f"groups={len(target_groups)} admin_messages={admin_messages}/{total} "
        f"({_audit_pct(admin_messages, total)}) lead_messages={lead_messages} "
        f"admin_mentions={admin_mentions}/{non_admin_messages} "
        f"({_audit_pct(admin_mentions, non_admin_messages)})"
    )
    return ("WARN" if warn else "ok"), detail, warn


def _audit_metric_private_receipts(
    entries: list[dict], admin_ids: set[str]
) -> tuple[str, str, bool]:
    seqs: list = []
    for entry in entries:
        if entry.get("kind") != "tool":
            continue
        lane = entry.get("bot_id")
        if not isinstance(lane, str) or not lane.startswith("thread-"):
            continue
        data = entry.get("data")
        if not isinstance(data, dict):
            continue
        title, tool_name, inp, _raw = _audit_tool_info(data)
        if not (
            title.lower().endswith("message_bot")
            or tool_name.lower() == "message_bot"
        ):
            continue
        target = _audit_input_bot_id(inp)
        if target is not None and target in admin_ids:
            seqs.append(entry.get("seq"))
    if seqs:
        return "WARN", f"count={len(seqs)} seqs={_audit_seqs(seqs)}", True
    return "ok", "count=0", False


def _audit_metric_main_chat(
    main_group: dict, entries: list[dict], role_map: dict[str, str]
) -> tuple[str, str, bool]:
    group_id = main_group["id"]
    exec_counts = {"admin": 0, "lead": 0, "lens": 0}
    write_counts = {"admin": 0, "lead": 0, "lens": 0}
    write_seqs: list = []
    for entry in entries:
        if entry.get("kind") != "tool" or entry.get("bot_id") != group_id:
            continue
        data = entry.get("data")
        if not isinstance(data, dict):
            continue
        author = data.get("author")
        if not isinstance(author, str):
            continue
        role = role_map.get(author)
        if role not in exec_counts:
            continue
        title, tool_name, inp, raw_input = _audit_tool_info(data)
        tool_kind = data.get("toolKind")
        if isinstance(tool_kind, str) and tool_kind:
            is_execute = tool_kind == "execute"
        else:
            is_execute = (
                title.strip().lower() == "bash"
                or tool_name.strip().lower() == "bash"
            )
        if not is_execute:
            continue
        exec_counts[role] += 1
        command = _audit_command(data, inp, raw_input)
        if _command_is_write_op(command):
            write_counts[role] += 1
            write_seqs.append(entry.get("seq"))
    total_writes = sum(write_counts.values())
    warn = total_writes > 0 or any(
        count > AUDIT_MAIN_CHAT_EXEC_WARN_THRESHOLD
        for count in exec_counts.values()
    )
    detail = (
        f"exec_admin={exec_counts['admin']} exec_lead={exec_counts['lead']} "
        f"exec_lens={exec_counts['lens']} write_ops={total_writes} "
        f"write_op_roles=admin:{write_counts['admin']},lead:{write_counts['lead']},"
        f"lens:{write_counts['lens']} write_op_seqs={_audit_seqs(write_seqs)}"
    )
    return ("WARN" if warn else "ok"), detail, warn


def _audit_metric_group_tasks(
    main_group: dict, entries: list[dict]
) -> tuple[str, str, bool]:
    group_id = main_group["id"]
    truncated = 0
    missing_artifact = 0
    seqs: list = []
    for entry in entries:
        if entry.get("kind") != "agent" or entry.get("bot_id") != group_id:
            continue
        data = entry.get("data")
        if not isinstance(data, dict):
            continue
        text = data.get("text")
        if not isinstance(text, str) or not text.startswith("Finished:"):
            continue
        group_task = data.get("groupTask")
        if not isinstance(group_task, dict):
            continue
        raw_summary = group_task.get("summary")
        summary = "" if raw_summary is None else str(raw_summary)
        stripped = summary.rstrip()
        is_truncated = (
            stripped.endswith("…")
            or stripped.endswith("...")
            or len(summary) >= AUDIT_TRUNCATED_SUMMARY_CHARS
        )
        if not is_truncated:
            continue
        truncated += 1
        haystack = summary + "\n" + text
        if not AUDIT_ARTIFACT_PATH_RE.search(haystack):
            missing_artifact += 1
            seqs.append(entry.get("seq"))
    warn = missing_artifact > 0
    detail = (
        f"truncated={truncated} "
        f"truncated_without_artifact={missing_artifact} seqs={_audit_seqs(seqs)}"
    )
    return ("WARN" if warn else "ok"), detail, warn


def _audit_is_thread_lane_group(group: dict) -> bool:
    group_id = group.get("id")
    if isinstance(group_id, str) and group_id.startswith(
        AUDIT_THREAD_GROUP_PREFIXES
    ):
        return True
    config = group.get("config")
    return isinstance(config, dict) and bool(config.get("threadOf"))


def _audit_metric_group_bot_bytes(
    groups: list[dict], entries: list[dict], role_map: dict[str, str]
) -> tuple[str, str, bool]:
    group_ids = {
        group["id"]
        for group in groups
        if not _audit_is_thread_lane_group(group)
    }
    count = 0
    role_counts: dict[str, int] = {}
    max_bytes = 0
    seqs: list = []
    for entry in entries:
        if entry.get("kind") != "agent":
            continue
        if entry.get("bot_id") not in group_ids:
            continue
        data = entry.get("data")
        if not isinstance(data, dict):
            continue
        text = data.get("text")
        if not isinstance(text, str):
            continue
        if text.strip() == "(pass)":
            continue
        try:
            size = len(text.encode("utf-8"))
        except UnicodeEncodeError:
            continue
        if size > max_bytes:
            max_bytes = size
        if size > AUDIT_GROUP_BOT_MSG_BYTES_THRESHOLD:
            count += 1
            author = data.get("author")
            role = role_map.get(author, "other") if isinstance(author, str) else "other"
            if not isinstance(role, str):
                role = "other"
            role_counts[role] = role_counts.get(role, 0) + 1
            seqs.append(entry.get("seq"))
    warn = count > 0
    roles_text = (
        ",".join(f"{role}:{role_counts[role]}" for role in sorted(role_counts))
        or "none"
    )
    detail = (
        f"count={count} roles={roles_text} max_bytes={max_bytes} "
        f"seqs={_audit_seqs(seqs)}"
    )
    return ("WARN" if warn else "ok"), detail, warn


def _audit_compile_group_mentions(
    bot_rows: list[dict], members: set[str]
) -> tuple[object | None, dict[str, str]]:
    rows: dict[str, dict] = {}
    for row in bot_rows:
        if row.get("deleted") or row.get("malformed"):
            continue
        row_id = row.get("id")
        if isinstance(row_id, str):
            rows[row_id] = row
    handle_ids: dict[str, set[str]] = {}
    for member_id in members:
        row = rows.get(member_id)
        if row is None:
            continue
        config = row.get("config")
        if not isinstance(config, dict) or config.get("kind") == "group":
            continue
        name = config.get("name")
        if not isinstance(name, str) or not name.strip():
            continue
        handles = {name.lower(), name.replace(" ", "").lower()}
        parts = name.split()
        if parts:
            handles.add(parts[0].lower())
        for handle in handles:
            if handle:
                handle_ids.setdefault(handle, set()).add(member_id)
    handle_map = {
        handle: next(iter(ids))
        for handle, ids in handle_ids.items()
        if len(ids) == 1
    }
    if not handle_map:
        return None, {}
    alternatives = "|".join(
        re.escape(handle) for handle in sorted(handle_map, key=len, reverse=True)
    )
    pattern = re.compile(
        r"(?<![A-Za-z0-9_])@(" + alternatives + r")(?![A-Za-z0-9_])",
        re.IGNORECASE,
    )
    return pattern, handle_map


def _audit_segment_mentions(
    segment: str, pattern, handle_map: dict[str, str]
) -> list[tuple[str, int, int]]:
    if pattern is None:
        return []
    found: list[tuple[str, int, int]] = []
    for match in pattern.finditer(segment):
        target = handle_map.get(match.group(1).lower())
        if target is not None:
            found.append((target, match.start(), match.end()))
    return found


def _audit_direct_request_to_mention(segment: str, start: int, end: int) -> bool:
    before = segment[:start]
    after = segment[end:]
    courtesy = r"(?!\s*(?:知悉|查收|参考|留意))"
    if re.search(
        r"(?:^|[\s:：])(?:请" + courtesy + r"|please\b|pls\b)\s*$",
        before,
        re.IGNORECASE,
    ):
        return True
    return bool(
        re.match(
            r"\s*(?:请" + courtesy + r"|please\b|pls\b)"
            r"\s*(?!@)[^\s@，,。！？!?；;]",
            after,
            re.IGNORECASE,
        )
    )


def _audit_text_mentions(
    text: str,
    pattern,
    handle_map: dict[str, str],
    *,
    apply_guard: bool,
) -> list[str]:
    if not isinstance(text, str) or pattern is None:
        return []
    targets: list[str] = []
    for segment in AUDIT_UNANSWERED_CLAUSE_SPLIT_RE.split(text):
        if not segment:
            continue
        mentions = _audit_segment_mentions(segment, pattern, handle_map)
        if not mentions:
            continue
        guarded = apply_guard and bool(
            AUDIT_UNANSWERED_THANKS_CC_RE.search(segment)
        )
        for target, start, end in mentions:
            if guarded and not _audit_direct_request_to_mention(
                segment, start, end
            ):
                continue
            targets.append(target)
    return targets


def _audit_thread_owner_map(bot_rows: list[dict]) -> dict[str, str]:
    owners: dict[str, str] = {}
    for row in bot_rows:
        if row.get("deleted") or row.get("malformed"):
            continue
        config = row.get("config")
        if not isinstance(config, dict):
            continue
        owner = config.get("threadOf")
        row_id = row.get("id")
        if isinstance(row_id, str) and isinstance(owner, str) and owner:
            owners[row_id] = owner
    return owners


def _audit_linked_report_seqs(
    groups: list[dict], entries: list[dict], bot_rows: list[dict]
) -> set:
    group_members = {
        group["id"]: set(group["config"]["members"])
        for group in groups
        if not _audit_is_thread_lane_group(group)
    }
    if not group_members:
        return set()
    ordered = sorted(
        entries,
        key=lambda entry: entry.get("seq")
        if isinstance(entry.get("seq"), int)
        else 0,
    )
    lane_entries: dict[str, list[dict]] = {}
    for entry in ordered:
        lane_entries.setdefault(entry.get("bot_id"), []).append(entry)
    starts: dict[tuple[str, str, str], list[dict]] = {}
    for group_id, members in group_members.items():
        for entry in lane_entries.get(group_id, []):
            if entry.get("kind") != "agent":
                continue
            data = entry.get("data")
            if not isinstance(data, dict):
                continue
            author = data.get("author")
            if not isinstance(author, str) or author not in members:
                continue
            group_task = data.get("groupTask")
            if not isinstance(group_task, dict):
                continue
            if group_task.get("status") != "started":
                continue
            title = group_task.get("title")
            if not isinstance(title, str) or not title.strip():
                continue
            starts.setdefault((group_id, author, title.strip()), []).append(entry)
    thread_owner = _audit_thread_owner_map(bot_rows)
    parsed_threads: list[dict] = []
    for thread_id, owner in thread_owner.items():
        lane = lane_entries.get(thread_id, [])
        if not lane:
            continue
        first_user = next(
            (entry for entry in lane if entry.get("kind") == "user"), None
        )
        if first_user is None:
            continue
        user_data = first_user.get("data")
        if not isinstance(user_data, dict):
            continue
        user_text = user_data.get("text")
        if not isinstance(user_text, str):
            continue
        title_match = AUDIT_UNANSWERED_TASK_TITLE_RE.search(user_text)
        if title_match is None:
            continue
        title = html.unescape(title_match.group(1)).strip()
        if not title:
            continue
        completions = []
        for entry in lane:
            if entry.get("kind") != "agent":
                continue
            data = entry.get("data")
            if not isinstance(data, dict) or data.get("final") is not True:
                continue
            text = data.get("text")
            if (
                not isinstance(text, str)
                or not text.strip()
                or text.strip() == "(pass)"
            ):
                continue
            completions.append(entry)
        if len(completions) != 1:
            continue
        parsed_threads.append(
            {
                "id": thread_id,
                "owner": owner,
                "title": title,
                "completion": completions[0],
            }
        )
    title_counts: dict[tuple[str, str], int] = {}
    for thread in parsed_threads:
        key = (thread["owner"], thread["title"])
        title_counts[key] = title_counts.get(key, 0) + 1
    matched: list = []
    for thread in parsed_threads:
        key = (thread["owner"], thread["title"])
        if title_counts.get(key) != 1:
            continue
        owner = thread["owner"]
        completion = thread["completion"]
        c_seq = completion.get("seq")
        c_ms = completion.get("created_at")
        if not isinstance(c_seq, int) or c_ms is None:
            continue
        for group_id, members in group_members.items():
            if owner not in members:
                continue
            start_entries = starts.get((group_id, owner, thread["title"]), [])
            if len(start_entries) != 1:
                continue
            start_seq = start_entries[0].get("seq")
            if not isinstance(start_seq, int) or start_seq >= c_seq:
                continue
            group_user_seqs = [
                item.get("seq")
                for item in lane_entries.get(group_id, [])
                if item.get("kind") == "user"
                and isinstance(item.get("seq"), int)
            ]
            reports = []
            for entry in lane_entries.get(group_id, []):
                if entry.get("kind") != "agent":
                    continue
                seq = entry.get("seq")
                if not isinstance(seq, int) or seq <= c_seq:
                    continue
                if any(c_seq < user_seq < seq for user_seq in group_user_seqs):
                    continue
                data = entry.get("data")
                if not isinstance(data, dict) or data.get("author") != owner:
                    continue
                text = data.get("text")
                if (
                    not isinstance(text, str)
                    or not text.strip()
                    or text.strip() == "(pass)"
                ):
                    continue
                group_task = data.get("groupTask")
                if (
                    isinstance(group_task, dict)
                    and group_task.get("status") == "started"
                ):
                    continue
                report_ms = entry.get("created_at")
                if (
                    report_ms is None
                    or report_ms < c_ms
                    or report_ms > c_ms + AUDIT_UNANSWERED_WAVE_WINDOW_MS
                ):
                    continue
                reports.append(entry)
            if not reports:
                continue
            reports.sort(key=lambda item: item.get("seq", 0))
            matched.append(reports[0].get("seq"))
    counts: dict = {}
    for seq in matched:
        counts[seq] = counts.get(seq, 0) + 1
    return {seq for seq, count in counts.items() if count == 1}


def _audit_target_active(
    target: str,
    group_id: str,
    mention_seq: int,
    mention_ms: float,
    end_ms: float,
    lane_entries: dict[str, list[dict]],
    thread_ids: tuple[str, ...],
) -> bool:
    for entry in lane_entries.get(group_id, []):
        seq = entry.get("seq")
        created = entry.get("created_at")
        if (
            not isinstance(seq, int)
            or seq <= mention_seq
            or created is None
            or created < mention_ms
            or created > end_ms
        ):
            continue
        data = entry.get("data")
        if isinstance(data, dict) and data.get("author") == target:
            return True
    for thread_id in thread_ids:
        for entry in lane_entries.get(thread_id, []):
            seq = entry.get("seq")
            created = entry.get("created_at")
            if (
                not isinstance(seq, int)
                or seq <= mention_seq
                or created is None
                or created < mention_ms
                or created > end_ms
            ):
                continue
            return True
    return False


def _audit_is_send_message_tool(title: str, tool_name: str) -> bool:
    if tool_name.strip() == "send_message":
        return True
    lowered = title.strip().lower()
    return (
        lowered == "send_message"
        or lowered.endswith("_send_message")
        or lowered.endswith("__send_message")
    )


def _audit_valid_request_envelope(data: dict) -> bool:
    request = data.get("request")
    if not isinstance(request, dict):
        return False
    request_id = request.get("id")
    request_from = request.get("from")
    if not isinstance(request_id, str) or not request_id.strip():
        return False
    if not isinstance(request_from, str) or not request_from.strip():
        return False
    to = request.get("to")
    state = request.get("state")
    return isinstance(to, list) or isinstance(state, str)


def _audit_metric_stray_bot_mentions(
    groups: list[dict],
    entries: list[dict],
    bot_rows: list[dict],
) -> tuple[str, str, bool]:
    group_members = {
        group["id"]: set(group["config"]["members"])
        for group in groups
        if not _audit_is_thread_lane_group(group)
    }
    if not group_members:
        return "ok", "count=0", False
    mention_maps = {
        group_id: _audit_compile_group_mentions(bot_rows, members)
        for group_id, members in group_members.items()
    }
    send_message_turns: set[tuple] = set()
    for entry in entries:
        group_id = entry.get("bot_id")
        if group_id not in group_members:
            continue
        if entry.get("kind") != "tool":
            continue
        data = entry.get("data")
        if not isinstance(data, dict):
            continue
        author = data.get("author")
        turn = entry.get("turn")
        if not isinstance(author, str) or not author or turn is None:
            continue
        title, tool_name, _inp, _raw = _audit_tool_info(data)
        if _audit_is_send_message_tool(title, tool_name):
            send_message_turns.add((group_id, author, turn))
    flagged: set = set()
    for entry in entries:
        group_id = entry.get("bot_id")
        if group_id not in group_members:
            continue
        if entry.get("kind") != "agent":
            continue
        data = entry.get("data")
        if not isinstance(data, dict):
            continue
        author = data.get("author")
        if not isinstance(author, str) or author not in group_members[group_id]:
            continue
        text = data.get("text")
        if not isinstance(text, str) or text.strip() in ("", "(pass)"):
            continue
        pattern, handle_map = mention_maps[group_id]
        if pattern is None:
            continue
        if not _audit_text_mentions(text, pattern, handle_map, apply_guard=False):
            continue
        if _audit_valid_request_envelope(data):
            continue
        turn = entry.get("turn")
        if turn is not None and (group_id, author, turn) in send_message_turns:
            continue
        seq = entry.get("seq")
        if isinstance(seq, int):
            flagged.add(seq)
    seqs = sorted(flagged)
    if seqs:
        detail = f"count={len(seqs)} seqs={_audit_seqs(seqs)}"
        return "WARN", detail, True
    return "ok", "count=0", False


def command_doctor_audit_io(
    args, codync_home: Path, profile_path: Path, manifests_dir: Path
) -> int:
    hours = getattr(args, "hours", 24)
    if (
        isinstance(hours, bool)
        or not isinstance(hours, int)
        or not (AUDIT_HOURS_MIN <= hours <= AUDIT_HOURS_MAX)
    ):
        raise CliError(
            2,
            f"invalid --hours: must be an integer between {AUDIT_HOURS_MIN} and {AUDIT_HOURS_MAX}",
        )
    lines: list[str] = []
    issues: list[int] = []

    def fail(code: int, name: str, detail: str) -> None:
        status = "UNDECIDABLE" if code == 2 else "FAIL"
        _step(lines, status, name, detail)
        issues.append(code)

    def finish(warnings: int = 0) -> int:
        print(f"codync-diy doctor --audit-io (window={hours}h):")
        for line in lines:
            print("  " + line)
        if issues:
            code = 2 if any(item == 2 for item in issues) else 1
            label = "undecidable" if code == 2 else "failed"
            print(
                f"codync-diy doctor --audit-io: {label} ({len(issues)} issue(s))"
            )
            return code
        print(f"codync-diy doctor --audit-io: ok (warnings={warnings})")
        return 0

    try:
        profile, _profile_sha = load_profile(profile_path)
    except CliError as error:
        if error.code == 2:
            fail(2, "profile", "team profile missing or unreadable")
        else:
            fail(1, "profile", "team profile invalid")
        return finish()
    try:
        manifest_entries = load_manifests(manifests_dir)
    except CliError as error:
        if error.code == 2:
            fail(2, "manifests", "manifests directory missing or unreadable")
        else:
            fail(1, "manifests", "manifest invalid")
        return finish()
    db_path = codync_home / "codync.db"
    schema_code, schema_detail = _check_db_schema(db_path)
    if schema_code == 2:
        fail(2, "db-schema", "host database missing or unreadable")
        return finish()
    if schema_code != 0:
        detail = redact(schema_detail, codync_home)
        if str(db_path) in detail or str(codync_home) in detail:
            detail = "host database schema invalid"
        fail(1, "db-schema", detail)
        return finish()
    try:
        bot_rows = _host.load_all_bot_rows(db_path)
    except _host.HostError:
        fail(2, "host-db", "cannot read bot rows")
        return finish()
    context, error = _audit_build_roles(profile, manifest_entries, bot_rows)
    if error is not None:
        fail(2, "role-map", error)
        return finish()
    groups = _audit_active_groups(bot_rows)
    main_group, group_error = _audit_main_group(
        profile, context["mode"], groups, context["lead_id"]
    )
    if group_error is not None:
        fail(2, "main-group", group_error)
        return finish()
    until_ms = int(time.time() * 1000)
    since_ms = until_ms - hours * 3600 * 1000
    try:
        entries = _host.load_window_entries(db_path, since_ms, until_ms)
    except _host.HostError:
        fail(2, "entries", "cannot read window entries")
        return finish()
    admin_ids = {context["admin_id"], context["admin_target"]}
    aliases = _audit_admin_aliases(context["admin_row"], profile)
    mention_re = _audit_mention_regex(aliases)
    warnings = 0

    def add_metric(name: str, result: tuple[str, str, bool]) -> None:
        nonlocal warnings
        status, detail, warn = result
        _step(lines, status, name, detail)
        if warn:
            warnings += 1

    add_metric(
        "admin_hot_path_ratio",
        _audit_metric_admin_hot_path(
            context["mode"],
            groups,
            entries,
            context["admin_id"],
            context["lead_id"],
            mention_re,
        ),
    )
    add_metric(
        "private_admin_receipts",
        _audit_metric_private_receipts(entries, admin_ids),
    )
    add_metric(
        "main_chat_heavy_exec",
        _audit_metric_main_chat(main_group, entries, context["role_map"]),
    )
    add_metric(
        "group_task_truncated_without_artifact",
        _audit_metric_group_tasks(main_group, entries),
    )
    add_metric(
        "group_bot_msg_over_byte_limit",
        _audit_metric_group_bot_bytes(
            groups, entries, context["role_map"]
        ),
    )
    add_metric(
        "stray_bot_mentions",
        _audit_metric_stray_bot_mentions(groups, entries, bot_rows),
    )
    return finish(warnings)


def command_doctor(args) -> int:
    """Diagnose host connectivity, DB schema, projection drift, docs, timer.

    New manifests not yet recorded in ``diy/projections.json`` are reported as
    ``[untracked]`` rather than real drift.  A manifest recorded in state whose
    hash differs remains ``[FAIL]`` drift.
    """
    codync_home = resolve_codync_home(args.codync_home)
    profile_path = (
        Path(args.profile)
        if args.profile
        else codync_home / "diy" / "team_profile.json"
    )
    manifests_dir = (
        Path(args.manifests_dir)
        if args.manifests_dir
        else profile_path.parent / "manifests"
    )
    if getattr(args, "audit_io", False):
        return command_doctor_audit_io(args, codync_home, profile_path, manifests_dir)
    local_root = Path(args.local_root) if args.local_root else None
    builtin_root = Path(args.builtin_root) if args.builtin_root else None

    lines: list[str] = []
    failures: list[tuple[int, str]] = []
    untracked: list[str] = []

    def record(code: int, name: str, detail: str) -> None:
        if code == 0:
            _step(lines, "ok", name, detail)
        elif code == 2:
            _step(lines, "UNDECIDABLE", name, detail)
            failures.append((2, name))
        else:
            _step(lines, "FAIL", name, detail)
            failures.append((1, name))

    # 1. Read-only local host connectivity (token + loopback TCP port).
    connectivity_code, connectivity_detail = _host_connectivity_check(codync_home)
    record(
        connectivity_code,
        "host-connectivity",
        redact(connectivity_detail, codync_home),
    )

    # 2. DB schema.
    schema_code, schema_detail = _check_db_schema(codync_home / "codync.db")
    record(schema_code, "db-schema", redact(schema_detail, codync_home))

    # 3. Profile + projection hashes.
    profile = None
    profile_sha = None
    try:
        profile, profile_sha = load_profile(profile_path)
        record(0, "profile", f"valid sha256={profile_sha}")
    except CliError as error:
        record(error.code, "profile", redact(error.message, codync_home))

    state_path = codync_home / "diy" / "projections.json"
    state = None
    try:
        state, _state_raw = parse_json_object(
            state_path, "projection state", missing_code=2
        )
        if state.get("schema") != PROJECTIONS_SCHEMA:
            raise CliError(2, "projection state has an unexpected schema")
        record(0, "state", "diy/projections.json readable")
    except CliError as error:
        record(error.code, "state", redact(error.message, codync_home))

    if profile_sha is not None and state is not None:
        recorded = state.get("profile_sha256")
        if recorded == profile_sha:
            record(0, "profile-hash", f"matches state sha256={profile_sha}")
        else:
            record(
                1,
                "profile-hash",
                f"drift profile_sha256={profile_sha} state={recorded}",
            )

    # Outreach projection is retired; no outreach-hash or group_policy read.
    lines.append("[skipped] outreach (retired)")

    if profile is not None:
        if "blackboard" not in profile:
            lines.append("[skipped] blackboard (not configured)")
        elif profile_sha is not None and state is not None:
            blackboard_state = state.get("blackboard")
            blackboard_path = codync_home / "blackboard" / "team_bindings.json"
            try:
                expected_bytes = pretty_json_bytes(
                    build_blackboard_doc(profile, profile_sha)
                )
                expected_sha = sha256_bytes(expected_bytes)
                try:
                    actual_raw = blackboard_path.read_bytes()
                except FileNotFoundError:
                    raise CliError(1, "blackboard team_bindings.json not found")
                except OSError as error:
                    raise CliError(2, f"cannot read blackboard bindings: {error}")
                actual_sha = sha256_bytes(actual_raw)
                recorded = (
                    blackboard_state.get("file_sha256")
                    if isinstance(blackboard_state, dict)
                    else None
                )
                if actual_sha == expected_sha == recorded:
                    record(
                        0,
                        "blackboard-hash",
                        f"team_bindings.json matches sha256={actual_sha}",
                    )
                else:
                    record(
                        1,
                        "blackboard-hash",
                        f"drift file_sha256={actual_sha} expected={expected_sha} state={recorded}",
                    )
            except CliError as error:
                record(error.code, "blackboard-hash", redact(error.message, codync_home))

    # 4. Manifests, on-demand docs, compiled drift, untracked vs drift.
    try:
        manifest_entries = load_manifests(manifests_dir)
    except CliError as error:
        record(error.code, "manifests", redact(error.message, codync_home))
        manifest_entries = []
    state_manifests = state.get("manifests") if isinstance(state, dict) else None
    if not isinstance(state_manifests, dict):
        state_manifests = {}
    for manifest_path, manifest, manifest_sha in manifest_entries:
        name = manifest_path.name
        base = bpc_base_args(
            profile_path,
            manifest_path,
            manifest,
            codync_home,
            local_root,
            builtin_root,
        )
        recorded = state_manifests.get(name)
        if not isinstance(recorded, dict):
            lines.append(
                f"[untracked] manifest-hash:{name}: not recorded in state "
                f"(run codync-diy sync)"
            )
            untracked.append(name)
        elif recorded.get("manifest_sha256") != manifest_sha:
            record(
                1,
                f"manifest-hash:{name}",
                f"drift manifest_sha256={manifest_sha} "
                f"state={recorded.get('manifest_sha256')}",
            )
        else:
            record(0, f"manifest-hash:{name}", f"sha256={manifest_sha}")

        val_code, val_out, val_err = run_bpc(["validate"] + base, codync_home)
        compiled_sha = parse_bundle_sha(val_out)
        on_demand_count = 0
        for line in val_out.splitlines():
            match = re.search(r"\bon_demand=(\d+)", line)
            if match and line.startswith("validate: ok"):
                on_demand_count = int(match.group(1))
        if val_code == 0 and compiled_sha:
            record(
                0,
                f"bpc.manage:{name}",
                f"validate ok compiled_sha256={compiled_sha}",
            )
            record(
                0,
                f"on_demand:{name}",
                f"{on_demand_count} readable/verified",
            )
        else:
            detail = redact((val_err or val_out).strip(), codync_home)
            detail = (
                " | ".join(detail.splitlines()[-3:])
                if detail
                else "validate failed"
            )
            record(
                val_code if val_code in (1, 2) else 1,
                f"bpc.manage:{name}",
                detail,
            )
            record(
                1,
                f"on_demand:{name}",
                "unreadable or unverified (validate failed)",
            )
        if isinstance(recorded, dict) and compiled_sha:
            if recorded.get("compiled_sha256") != compiled_sha:
                record(
                    1,
                    f"compiled-hash:{name}",
                    f"drift compiled={compiled_sha} "
                    f"state={recorded.get('compiled_sha256')}",
                )
            else:
                record(
                    0,
                    f"compiled-hash:{name}",
                    f"matches state sha256={compiled_sha}",
                )

    # 5. Retired delivery timer, intake timer, and intake readiness.
    retired_code, retired_detail = _retired_timer_check()
    if retired_code == 0:
        lines.append(f"[retired/skipped] timer: {retired_detail}")
    else:
        record(retired_code, "timer", redact(retired_detail, codync_home))
    intake_timer_code, intake_timer_detail = _timer_check(INTAKE_SYNC_TIMER_UNIT)
    record(intake_timer_code, "intake-timer", intake_timer_detail)
    intake_latest_code, intake_latest_detail = _intake_latest_check(codync_home)
    record(
        intake_latest_code,
        "intake-latest",
        redact(intake_latest_detail, codync_home),
    )

    # 6. wt.manage diagnostics (read-only) for profiles with configured projects.
    # External project findings (code 1) are advisory by default; --strict-wt
    # restores blocking behavior. Diagnostic/tool errors (code 2) always block.
    projects = profile.get("projects") if isinstance(profile, dict) else None
    strict_wt = bool(getattr(args, "strict_wt", False))
    if not isinstance(profile, dict):
        lines.append("[skipped] wt.manage (profile unavailable)")
    elif isinstance(projects, dict) and projects:
        try:
            wt_code, wt_detail = load_wt_manage().doctor_for_profile(
                profile_path, codync_home
            )
            detail = redact(wt_detail, codync_home)
            if wt_code == 1 and not strict_wt:
                lines.append(f"[WARN] wt.manage: {detail}")
            else:
                record(wt_code, "wt.manage", detail)
        except Exception as error:  # pragma: no cover - defensive integration guard
            record(2, "wt.manage", redact(f"wt.manage doctor failed: {error}", codync_home))
    else:
        lines.append("[skipped] wt.manage (no projects configured)")

    print("codync-diy doctor:")
    for line in lines:
        print("  " + line)
    if failures:
        code = 2 if any(item[0] == 2 for item in failures) else 1
        label = "undecidable" if code == 2 else "failed"
        print(f"codync-diy doctor: {label} ({len(failures)} issue(s))")
        if untracked:
            print(f"  untracked manifests (run sync): {', '.join(untracked)}")
        return code
    print("codync-diy doctor: ok")
    if untracked:
        print(f"  untracked manifests (run sync): {', '.join(untracked)}")
    return 0


# --- read-only group intake save ---------------------------------------------


def _intake_decode_data(raw) -> tuple[dict | None, bool]:
    if raw is None:
        return None, True
    if isinstance(raw, str):
        if raw == "":
            return None, True
        try:
            decoded = json.loads(raw)
        except (TypeError, ValueError):
            return None, True
    else:
        decoded = raw
    if not isinstance(decoded, dict):
        return None, True
    return decoded, False


def _intake_nonce_is_tool(nonce: str) -> bool:
    return any(nonce.startswith(prefix) for prefix in INTAKE_TOOL_NONCE_PREFIXES)


def _intake_parse_created_ms(value) -> float | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        parsed = float(value)
    elif isinstance(value, str):
        text = value.strip()
        if not text:
            return None
        try:
            parsed = float(text)
        except ValueError:
            return None
    else:
        return None
    if parsed != parsed or parsed in (float("inf"), float("-inf")):
        return None
    return parsed


def _intake_entry_from_data(seq, created_at, data: dict) -> dict:
    nonce = data.get("clientNonce")
    if nonce is not None and not isinstance(nonce, str):
        raise CliError(1, "intake: message clientNonce is not a string")
    if isinstance(nonce, str) and _intake_nonce_is_tool(nonce):
        raise CliError(2, "intake: message is a tool/non-human post")
    if data.get("from") == "host":
        raise CliError(2, "intake: message is from host (refused)")
    text = data.get("text")
    if not isinstance(text, str):
        raise CliError(1, "intake: message text is not a string")
    try:
        encoded = text.encode("utf-8")
    except UnicodeEncodeError as error:
        raise CliError(1, "intake: message text is not UTF-8 encodable") from error
    return {
        "seq": seq,
        "created_at": created_at,
        "text": text,
        "encoded": encoded,
    }


def _intake_select_entry(connection, group_id: str, seq: int) -> dict:
    try:
        row = connection.execute(
            "select seq, bot_id, kind, created_at, data from entries where seq = ?",
            (seq,),
        ).fetchone()
    except sqlite3.Error as error:
        raise CliError(
            2, f"intake: cannot read entries from host database: {error}"
        ) from error
    if row is None:
        raise CliError(2, "intake: message not found")
    row_seq, bot_id, kind, created_at, raw_data = row
    if bot_id != group_id:
        raise CliError(2, "intake: message is not in the resolved group")
    if kind != "user":
        raise CliError(2, "intake: message is not a user entry")
    data, malformed = _intake_decode_data(raw_data)
    if malformed or data is None:
        raise CliError(1, "intake: message data is malformed")
    return _intake_entry_from_data(row_seq, created_at, data)


def _intake_is_completed_agent(data: dict) -> bool:
    if data.get("final") is not True:
        return False
    text = data.get("text")
    if isinstance(text, str) and text.strip() == "(pass)":
        return False
    return True


def _intake_is_default_human(data: dict) -> bool:
    nonce = data.get("clientNonce")
    if nonce is not None:
        if not isinstance(nonce, str):
            return False
        if _intake_nonce_is_tool(nonce):
            return False
    if data.get("from") == "host":
        return False
    return True


def _intake_entry_datetime(entry: dict) -> datetime:
    created_ms = _intake_parse_created_ms(entry["created_at"])
    if created_ms is None:
        raise CliError(1, "intake: message created_at is invalid")
    try:
        return datetime.fromtimestamp(created_ms / 1000.0, tz=timezone.utc)
    except (OverflowError, OSError, ValueError) as error:
        raise CliError(1, "intake: message created_at is out of range") from error


def _intake_default_filename(entries: list[dict]) -> str:
    first = entries[0]
    utc_date = _intake_entry_datetime(first).strftime("%Y-%m-%d")
    if len(entries) == 1:
        return f"{utc_date}-{first['seq']}.md"
    return f"{utc_date}-{first['seq']}-{entries[-1]['seq']}.md"


def _intake_payload(entries: list[dict]) -> tuple[bytes, int]:
    if len(entries) == 1:
        return entries[0]["encoded"], len(entries[0]["text"])
    parts: list[bytes] = []
    for entry in entries:
        seq = entry["seq"]
        raw = entry["encoded"]
        parts.append(
            f"<!-- codync-diy intake seq={seq} bytes={len(raw)} -->\n".encode(
                "utf-8"
            )
        )
        parts.append(raw)
        parts.append(
            f"\n<!-- /codync-diy intake seq={seq} -->\n".encode("utf-8")
        )
    return b"".join(parts), sum(len(entry["text"]) for entry in entries)


def _intake_resolve_primary_group(
    codync_home: Path, profile_path: Path, bot_rows: list[dict], prefix: str = "intake"
) -> dict:
    try:
        profile, _profile_sha = load_profile(profile_path)
    except CliError as error:
        if (
            error.code == 1
            and "team_profile.blackboard" in error.message
            and "primary_group" in error.message
        ):
            raise CliError(2, f"{prefix}: {error.message}") from error
        raise
    blackboard = profile.get("blackboard")
    if not isinstance(blackboard, dict):
        raise CliError(2, f"{prefix}: team profile has no blackboard block")
    primary = blackboard.get("primary_group")
    if not isinstance(primary, str) or not primary.strip():
        raise CliError(2, f"{prefix}: team profile has no blackboard.primary_group")
    active_groups = _audit_active_groups(bot_rows)
    group, group_error = _resolve_active_group_ref(active_groups, primary)
    if group_error is not None:
        raise CliError(2, f"{prefix}: primary {group_error}")
    return group


def _intake_select_batch(connection, group_id: str) -> list[dict]:
    try:
        cursor = connection.execute(
            "select seq, kind, created_at, data from entries "
            "where bot_id = ? order by seq",
            (group_id,),
        )
    except sqlite3.Error as error:
        raise CliError(
            2, f"intake: cannot read entries from host database: {error}"
        ) from error
    candidates: list[tuple] = []
    try:
        for row_seq, kind, created_at, raw_data in cursor:
            if kind == "agent":
                data, malformed = _intake_decode_data(raw_data)
                if malformed or data is None:
                    continue
                if _intake_is_completed_agent(data):
                    candidates = []
                continue
            if kind != "user":
                continue
            data, malformed = _intake_decode_data(raw_data)
            if malformed or data is None:
                continue
            if not _intake_is_default_human(data):
                continue
            candidates.append((row_seq, created_at, data))
    except sqlite3.Error as error:
        raise CliError(
            2, f"intake: cannot read entries from host database: {error}"
        ) from error
    entries = []
    for row_seq, created_at, data in candidates:
        entries.append(_intake_entry_from_data(row_seq, created_at, data))
    if not entries:
        raise CliError(2, "intake: no human user message found in resolved group")
    return entries


def _intake_check_directory(path: Path, label: str) -> None:
    try:
        info = os.lstat(str(path))
    except FileNotFoundError:
        return
    except OSError as error:
        raise CliError(2, f"intake: cannot inspect {label}: {error}") from error
    if stat.S_ISLNK(info.st_mode):
        raise CliError(2, f"intake: {label} is a symlink (refused)")
    if not stat.S_ISDIR(info.st_mode):
        raise CliError(2, f"intake: {label} is not a directory (refused)")


def _intake_prepare_default_inbox(home_real: Path) -> Path:
    shared = home_real / "shared"
    inbox = shared / "inbox"
    _intake_check_directory(shared, "shared directory")
    _intake_check_directory(inbox, "inbox directory")
    try:
        inbox.mkdir(mode=0o700, parents=True, exist_ok=True)
    except OSError as error:
        raise CliError(
            2, f"intake: cannot create target directory: {error}"
        ) from error
    _intake_check_directory(shared, "shared directory")
    _intake_check_directory(inbox, "inbox directory")
    if os.name == "posix":
        try:
            os.chmod(str(inbox), 0o700)
        except OSError as error:
            raise CliError(
                2, f"intake: cannot secure inbox directory: {error}"
            ) from error
    return inbox


def _intake_check_target(target: Path) -> None:
    try:
        info = os.lstat(str(target))
    except FileNotFoundError:
        return
    except OSError as error:
        raise CliError(2, f"intake: cannot inspect target: {error}") from error
    if stat.S_ISLNK(info.st_mode):
        raise CliError(2, "intake: target is a symlink (refused)")
    if not stat.S_ISREG(info.st_mode):
        raise CliError(2, "intake: target is not a regular file (refused)")


def _intake_compare_existing(target: Path, data: bytes) -> str:
    try:
        info = os.lstat(str(target))
    except OSError as error:
        raise CliError(
            2, f"intake: cannot inspect existing target: {error}"
        ) from error
    if stat.S_ISLNK(info.st_mode):
        raise CliError(2, "intake: target is a symlink (refused)")
    if not stat.S_ISREG(info.st_mode):
        raise CliError(2, "intake: target is not a regular file (refused)")
    try:
        existing = target.read_bytes()
    except OSError as error:
        raise CliError(2, f"intake: cannot read existing target: {error}") from error
    if existing != data:
        raise CliError(2, "intake: target already exists with different content")
    if os.name == "posix":
        mode = stat.S_IMODE(info.st_mode)
        if mode & (stat.S_IWUSR | stat.S_IWGRP | stat.S_IWOTH):
            try:
                os.chmod(str(target), 0o444)
            except OSError as error:
                raise CliError(
                    2, f"intake: cannot make target read-only: {error}"
                ) from error
    return "unchanged"


def _intake_remove_temp(tmp_name: str) -> None:
    try:
        os.unlink(tmp_name)
        return
    except FileNotFoundError:
        return
    except OSError:
        pass
    try:
        os.chmod(tmp_name, 0o600)
    except OSError:
        pass
    try:
        os.unlink(tmp_name)
    except OSError:
        pass


def _intake_publish_exclusive(target: Path, data: bytes) -> str:
    try:
        fd = os.open(str(target), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o444)
    except OSError as error:
        if error.errno == errno.EEXIST:
            return _intake_compare_existing(target, data)
        raise CliError(2, f"intake: cannot create target file: {error}") from error
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(str(target), 0o444)
    except BaseException as error:
        try:
            os.chmod(str(target), 0o600)
        except OSError:
            pass
        try:
            os.unlink(str(target))
        except OSError:
            pass
        if isinstance(error, CliError):
            raise
        if isinstance(error, OSError):
            raise CliError(
                2, f"intake: cannot write target file: {error}"
            ) from error
        raise
    return "saved"


def _intake_publish(target: Path, data: bytes) -> str:
    parent = target.parent
    try:
        parent.mkdir(parents=True, exist_ok=True)
    except OSError as error:
        raise CliError(
            2, f"intake: cannot create target directory: {error}"
        ) from error
    try:
        fd, tmp_name = tempfile.mkstemp(
            prefix=f".{target.name}.", suffix=".tmp", dir=str(parent)
        )
    except OSError as error:
        raise CliError(2, f"intake: cannot create temporary file: {error}") from error
    published = False
    status = "saved"
    try:
        try:
            with os.fdopen(fd, "wb") as handle:
                handle.write(data)
                handle.flush()
                os.fsync(handle.fileno())
            os.chmod(tmp_name, 0o444)
        except OSError as error:
            raise CliError(
                2, f"intake: cannot write temporary file: {error}"
            ) from error
        try:
            os.link(tmp_name, str(target))
            published = True
        except OSError as error:
            if error.errno == errno.EEXIST:
                status = _intake_compare_existing(target, data)
            elif error.errno in (
                errno.EPERM,
                errno.EOPNOTSUPP,
                errno.ENOSYS,
                errno.EXDEV,
            ):
                status = _intake_publish_exclusive(target, data)
                published = status == "saved"
            else:
                raise CliError(2, f"intake: cannot publish file: {error}") from error
    finally:
        _intake_remove_temp(tmp_name)
    if published and os.name != "posix":
        try:
            os.chmod(str(target), 0o444)
        except OSError as error:
            raise CliError(2, f"intake: cannot set target mode: {error}") from error
    return status


def command_intake_save(args) -> int:
    codync_home = resolve_codync_home(getattr(args, "codync_home", None))
    ensure_home_outside_repo(codync_home)
    db_path = codync_home / "codync.db"
    try:
        bot_rows = _host.load_all_bot_rows(db_path)
    except _host.HostError as error:
        raise CliError(2, f"intake: {error}") from error
    groups_all: list[dict] = []
    for row in bot_rows:
        if row.get("deleted") or row.get("malformed"):
            continue
        if not isinstance(row.get("id"), str):
            continue
        config = row.get("config")
        if not isinstance(config, dict) or config.get("kind") != "group":
            continue
        groups_all.append(row)
    group_arg = getattr(args, "group", None)
    if group_arg is not None:
        if not isinstance(group_arg, str) or not group_arg:
            raise CliError(2, "intake: --group must not be empty")
        group, group_error = _resolve_active_group_ref(groups_all, group_arg)
        if group_error is not None:
            raise CliError(2, f"intake: {group_error}")
    else:
        profile_path = (
            Path(args.profile)
            if getattr(args, "profile", None)
            else codync_home / "diy" / "team_profile.json"
        )
        group = _intake_resolve_primary_group(
            codync_home, profile_path, bot_rows
        )
    try:
        connection = _host.connect_ro(db_path)
    except _host.HostError as error:
        raise CliError(2, f"intake: {error}") from error
    entries: list[dict] = []
    try:
        seq_arg = getattr(args, "seq", None)
        if seq_arg is not None:
            entries = [_intake_select_entry(connection, group["id"], seq_arg)]
        else:
            entries = _intake_select_batch(connection, group["id"])
    finally:
        connection.close()
    out_arg = getattr(args, "out", None)
    if out_arg is not None:
        candidate = Path(os.path.expanduser(str(out_arg)))
        if not candidate.is_absolute():
            candidate = Path.cwd() / candidate
        if candidate.name in ("", ".", ".."):
            raise CliError(2, "intake: invalid --out path")
        try:
            parent = resolve_path_checked(candidate.parent, "output directory")
        except StoragePathError as error:
            raise CliError(2, f"intake: {error}") from error
        target = parent / candidate.name
    else:
        filename = _intake_default_filename(entries)
        home_real = Path(os.path.realpath(str(codync_home)))
        inbox = _intake_prepare_default_inbox(home_real)
        target = inbox / filename
    if not target.is_absolute():
        target = Path.cwd() / target
    if PACKAGE_ROOT is not None and path_is_within(target, PACKAGE_ROOT):
        raise CliError(2, "intake: refusing to write inside the public repository")
    data, chars = _intake_payload(entries)
    _intake_check_target(target)
    status = _intake_publish(target, data)
    seq_values = [entry["seq"] for entry in entries]
    if len(entries) == 1:
        line = (
            f"codync-diy intake save: status={status} "
            f"path={json.dumps(str(target), ensure_ascii=False)} "
            f"sha256={sha256_bytes(data)} seq={seq_values[0]} "
            f"chars={chars} bytes={len(data)}"
        )
    else:
        line = (
            f"codync-diy intake save: status={status} "
            f"path={json.dumps(str(target), ensure_ascii=False)} "
            f"sha256={sha256_bytes(data)} "
            f"seq={seq_values[0]}-{seq_values[-1]} "
            f"seqs={','.join(str(seq) for seq in seq_values)} "
            f"entries={len(entries)} chars={chars} bytes={len(data)}"
        )
    print(line)
    return 0


# --- incremental read-only group intake sync --------------------------------


def _intake_sync_should_archive(raw_bytes: int) -> bool:
    return raw_bytes > INTAKE_SYNC_ARCHIVE_THRESHOLD


def _intake_sync_preview(entry: dict) -> str:
    lines = entry["text"].splitlines()
    first_line = lines[0] if lines else ""
    return first_line.strip()[:INTAKE_SYNC_PREVIEW_MAX_CHARS]


def _intake_sync_utc_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _intake_sync_lstat(path: Path, label: str):
    try:
        info = os.lstat(str(path))
    except FileNotFoundError:
        return None
    except OSError as error:
        raise CliError(2, f"intake sync: cannot inspect {label}: {error}") from error
    if stat.S_ISLNK(info.st_mode):
        raise CliError(2, f"intake sync: {label} is a symlink (refused)")
    if not stat.S_ISREG(info.st_mode):
        raise CliError(2, f"intake sync: {label} is not a regular file (refused)")
    return info


def _intake_sync_check_directory(path: Path, label: str) -> None:
    try:
        info = os.lstat(str(path))
    except FileNotFoundError:
        return
    except OSError as error:
        raise CliError(2, f"intake sync: cannot inspect {label}: {error}") from error
    if stat.S_ISLNK(info.st_mode):
        raise CliError(2, f"intake sync: {label} is a symlink (refused)")
    if not stat.S_ISDIR(info.st_mode):
        raise CliError(2, f"intake sync: {label} is not a directory (refused)")


def _intake_prepare_diy_dir(home_real: Path) -> Path:
    diy = home_real / "diy"
    _intake_sync_check_directory(diy, "diy directory")
    try:
        diy.mkdir(mode=0o700, parents=True, exist_ok=True)
    except OSError as error:
        raise CliError(
            2, f"intake sync: cannot create diy directory: {error}"
        ) from error
    _intake_sync_check_directory(diy, "diy directory")
    if os.name == "posix":
        try:
            os.chmod(str(diy), 0o700)
        except OSError as error:
            raise CliError(
                2, f"intake sync: cannot secure diy directory: {error}"
            ) from error
    return diy


def _intake_sync_load_json(path: Path, label: str) -> dict | None:
    info = _intake_sync_lstat(path, label)
    if info is None:
        return None
    try:
        raw = path.read_bytes()
    except FileNotFoundError:
        return None
    except OSError as error:
        raise CliError(2, f"intake sync: cannot read {label}: {error}") from error
    try:
        data = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as error:
        raise CliError(1, f"intake sync: {label} is not valid JSON: {error}") from error
    if not isinstance(data, dict):
        raise CliError(1, f"intake sync: {label} must be a JSON object")
    return data


def _intake_sync_validate_state(data: dict, group_id: str) -> dict:
    version = data.get("version")
    if isinstance(version, bool) or version != INTAKE_SYNC_STATE_VERSION:
        raise CliError(1, "intake sync: unsupported intake state version")
    state_group = data.get("group_id")
    if not isinstance(state_group, str) or not state_group:
        raise CliError(1, "intake sync: intake state group_id is invalid")
    last_seq = data.get("last_seq")
    if isinstance(last_seq, bool) or not isinstance(last_seq, int) or last_seq < 0:
        raise CliError(1, "intake sync: intake state last_seq is invalid")
    updated_at = data.get("updated_at")
    if not isinstance(updated_at, str) or not updated_at:
        raise CliError(1, "intake sync: intake state updated_at is invalid")
    if state_group != group_id:
        raise CliError(
            2, "intake sync: intake state group_id does not match resolved group"
        )
    return data


def _intake_sync_load_state(path: Path, group_id: str) -> dict | None:
    data = _intake_sync_load_json(path, "intake state")
    if data is None:
        return None
    return _intake_sync_validate_state(data, group_id)


def _intake_sync_validate_latest(data: dict) -> dict:
    version = data.get("version")
    if isinstance(version, bool) or version != INTAKE_SYNC_LATEST_VERSION:
        raise CliError(1, "intake sync: unsupported LATEST.json version")
    updated_at = data.get("updated_at")
    if not isinstance(updated_at, str):
        raise CliError(1, "intake sync: LATEST.json updated_at is invalid")
    archives = data.get("archives")
    if not isinstance(archives, list):
        raise CliError(1, "intake sync: LATEST.json archives is invalid")
    for index, item in enumerate(archives):
        if not isinstance(item, dict):
            raise CliError(1, f"intake sync: LATEST.json archives[{index}] is invalid")
        for key in ("seq", "first_seq", "last_seq", "bytes"):
            value = item.get(key)
            if isinstance(value, bool) or not isinstance(value, int) or value < 0:
                raise CliError(
                    1, f"intake sync: LATEST.json archives[{index}].{key} is invalid"
                )
        for key in ("created_at", "sha256", "path", "preview"):
            if not isinstance(item.get(key), str):
                raise CliError(
                    1, f"intake sync: LATEST.json archives[{index}].{key} is invalid"
                )
    return data


def _intake_sync_load_latest(path: Path) -> dict | None:
    data = _intake_sync_load_json(path, "LATEST.json")
    if data is None:
        return None
    return _intake_sync_validate_latest(data)


def _intake_latest_check(codync_home: Path) -> tuple[int, str]:
    """Read-only doctor check for shared/inbox/LATEST.json."""
    latest_path = codync_home / "shared" / "inbox" / "LATEST.json"
    try:
        data = _intake_sync_load_latest(latest_path)
    except CliError as error:
        return error.code, redact(error.message, codync_home)
    if data is None:
        return 1, "shared/inbox/LATEST.json not found"
    return 0, f"shared/inbox/LATEST.json readable archives={len(data['archives'])}"


def _intake_sync_merge_archives(
    existing: list[dict], new_items: list[dict]
) -> list[dict]:
    by_path: dict[str, dict] = {}
    for item in list(existing) + list(new_items):
        by_path[item["path"]] = item
    ordered = sorted(
        by_path.values(),
        key=lambda item: (item["last_seq"], item["first_seq"], item["path"]),
    )
    if len(ordered) > INTAKE_SYNC_LATEST_LIMIT:
        ordered = ordered[-INTAKE_SYNC_LATEST_LIMIT:]
    return ordered


def _intake_sync_publish_batch(
    entries: list[dict], home_real: Path
) -> tuple[dict, str]:
    data, _chars = _intake_payload(entries)
    filename = _intake_default_filename(entries)
    inbox = _intake_prepare_default_inbox(home_real)
    target = inbox / filename
    if PACKAGE_ROOT is not None and path_is_within(target, PACKAGE_ROOT):
        raise CliError(2, "intake sync: refusing to write inside the public repository")
    _intake_check_target(target)
    status = _intake_publish(target, data)
    first = entries[0]
    created_at = _intake_entry_datetime(first).strftime("%Y-%m-%dT%H:%M:%SZ")
    digest = sha256_bytes(data)
    item = {
        "seq": first["seq"],
        "first_seq": first["seq"],
        "last_seq": entries[-1]["seq"],
        "created_at": created_at,
        "bytes": len(data),
        "sha256": digest,
        "path": str(target),
        "preview": _intake_sync_preview(first),
    }
    seq_text = (
        str(first["seq"])
        if len(entries) == 1
        else f"{first['seq']}-{entries[-1]['seq']}"
    )
    line = (
        f"codync-diy intake sync: archive status={status} "
        f"path={json.dumps(str(target), ensure_ascii=False)} "
        f"sha256={digest} seq={seq_text} bytes={len(data)}"
    )
    return item, line


def _intake_sync_seq_text(entries: list[dict]) -> str:
    first = entries[0]["seq"]
    last = entries[-1]["seq"]
    return str(first) if len(entries) == 1 else f"{first}-{last}"


def _intake_sync_dry_run_batch(entries: list[dict], home_real: Path) -> str:
    """Compute a would-be archive line without creating or modifying anything."""
    data, _chars = _intake_payload(entries)
    filename = _intake_default_filename(entries)
    target = home_real / "shared" / "inbox" / filename
    if PACKAGE_ROOT is not None and path_is_within(target, PACKAGE_ROOT):
        raise CliError(
            2, "intake sync: refusing to write inside the public repository"
        )
    info = _intake_sync_lstat(target, "archive target")
    status = "saved"
    if info is not None:
        try:
            existing = target.read_bytes()
        except OSError as error:
            raise CliError(
                2, f"intake sync: cannot read existing target: {error}"
            ) from error
        if existing != data:
            raise CliError(
                2, "intake: target already exists with different content"
            )
        status = "unchanged"
    return (
        f"codync-diy intake sync: dry-run would_archive status={status} "
        f"path={json.dumps(str(target), ensure_ascii=False)} "
        f"sha256={sha256_bytes(data)} seq={_intake_sync_seq_text(entries)} "
        f"bytes={len(data)}"
    )


def _intake_sync_dry_run_skip(entries: list[dict], batch_bytes: int) -> str:
    return (
        f"codync-diy intake sync: dry-run would_skip "
        f"seq={_intake_sync_seq_text(entries)} bytes={batch_bytes}"
    )


def command_intake_sync(args) -> int:
    codync_home = resolve_codync_home(getattr(args, "codync_home", None))
    ensure_home_outside_repo(codync_home)
    dry_run = bool(getattr(args, "dry_run", False))
    bootstrap = getattr(args, "bootstrap_last_seq", None)
    if bootstrap is not None and (
        isinstance(bootstrap, bool)
        or not isinstance(bootstrap, int)
        or bootstrap < 0
    ):
        raise CliError(
            2, "intake sync: --bootstrap-last-seq must be a non-negative integer"
        )
    home_real = Path(os.path.realpath(str(codync_home)))
    db_path = codync_home / "codync.db"
    try:
        bot_rows = _host.load_all_bot_rows(db_path)
    except _host.HostError as error:
        raise CliError(2, f"intake sync: {error}") from error
    profile_path = (
        Path(args.profile)
        if getattr(args, "profile", None)
        else codync_home / "diy" / "team_profile.json"
    )
    group = _intake_resolve_primary_group(
        codync_home, profile_path, bot_rows, prefix="intake sync"
    )
    _intake_sync_check_directory(home_real / "diy", "diy directory")
    _intake_sync_check_directory(home_real / "shared", "shared directory")
    _intake_sync_check_directory(
        home_real / "shared" / "inbox", "inbox directory"
    )
    state_path = home_real / "diy" / "intake-state.json"
    latest_path = home_real / "shared" / "inbox" / "LATEST.json"
    state_info = _intake_sync_lstat(state_path, "intake state")
    if bootstrap is not None and state_info is not None:
        raise CliError(
            2, "intake sync: --bootstrap-last-seq requires a missing state file"
        )
    if state_info is None and bootstrap is None:
        raise CliError(
            2,
            "intake sync: intake state not found; initialize with --bootstrap-last-seq N",
        )
    if state_info is not None:
        _intake_sync_load_state(state_path, group["id"])
    _intake_sync_load_latest(latest_path)
    if dry_run:
        return _intake_sync_run_locked(
            codync_home=codync_home,
            home_real=home_real,
            db_path=db_path,
            group=group,
            state_path=state_path,
            latest_path=latest_path,
            bootstrap=bootstrap,
            dry_run=True,
        )
    _intake_prepare_diy_dir(home_real)
    lock_path = home_real / "diy" / "intake-sync.lock"
    try:
        with file_lock(
            lock_path,
            timeout=INTAKE_SYNC_LOCK_TIMEOUT,
            name="intake sync",
            mode=0o600,
        ):
            return _intake_sync_run_locked(
                codync_home=codync_home,
                home_real=home_real,
                db_path=db_path,
                group=group,
                state_path=state_path,
                latest_path=latest_path,
                bootstrap=bootstrap,
            )
    except StorageLockTimeout as error:
        raise CliError(
            2, redact(f"intake sync: cannot acquire lock: {error}", codync_home)
        ) from error


def _intake_sync_run_locked(
    *,
    codync_home: Path,
    home_real: Path,
    db_path: Path,
    group: dict,
    state_path: Path,
    latest_path: Path,
    bootstrap: int | None,
    dry_run: bool = False,
) -> int:
    state = _intake_sync_load_state(state_path, group["id"])
    if bootstrap is not None and state is not None:
        raise CliError(
            2, "intake sync: --bootstrap-last-seq requires a missing state file"
        )
    if state is None and bootstrap is None:
        raise CliError(
            2,
            "intake sync: intake state not found; initialize with --bootstrap-last-seq N",
        )
    latest = _intake_sync_load_latest(latest_path)
    previous_last_seq = state["last_seq"] if state is not None else None
    start_seq = previous_last_seq if previous_last_seq is not None else bootstrap
    scanned = 0
    archived = 0
    skipped = 0
    watermark = start_seq
    last_scanned_seq = start_seq
    batch: list[dict] = []
    batch_bytes = 0
    new_items: list[dict] = []
    try:
        connection = _host.connect_ro(db_path)
    except _host.HostError as error:
        raise CliError(2, f"intake sync: {error}") from error
    try:
        try:
            cursor = connection.execute(
                "SELECT seq, kind, created_at, data FROM entries "
                "WHERE bot_id=? AND seq>? AND kind IN ('user','agent') "
                "ORDER BY seq",
                (group["id"], start_seq),
            )
            for row_seq, kind, created_at, raw_data in cursor:
                scanned += 1
                last_scanned_seq = row_seq
                if kind == "agent":
                    data, malformed = _intake_decode_data(raw_data)
                    if malformed or data is None:
                        continue
                    if _intake_is_completed_agent(data):
                        if batch:
                            if _intake_sync_should_archive(batch_bytes):
                                if dry_run:
                                    print(
                                        _intake_sync_dry_run_batch(
                                            batch, home_real
                                        )
                                    )
                                else:
                                    item, line = _intake_sync_publish_batch(
                                        batch, home_real
                                    )
                                    print(line)
                                    new_items.append(item)
                                archived += 1
                            else:
                                if dry_run:
                                    print(
                                        _intake_sync_dry_run_skip(
                                            batch, batch_bytes
                                        )
                                    )
                                skipped += 1
                            batch = []
                            batch_bytes = 0
                        watermark = row_seq
                    continue
                if kind != "user":
                    continue
                data, malformed = _intake_decode_data(raw_data)
                if malformed or data is None:
                    continue
                if not _intake_is_default_human(data):
                    continue
                entry = _intake_entry_from_data(row_seq, created_at, data)
                batch.append(entry)
                batch_bytes += len(entry["encoded"])
        except sqlite3.Error as error:
            raise CliError(
                2, f"intake sync: cannot read entries from host database: {error}"
            ) from error
    finally:
        connection.close()
    if batch:
        if _intake_sync_should_archive(batch_bytes):
            if dry_run:
                print(_intake_sync_dry_run_batch(batch, home_real))
            else:
                item, line = _intake_sync_publish_batch(batch, home_real)
                print(line)
                new_items.append(item)
            archived += 1
            watermark = last_scanned_seq
        else:
            if dry_run:
                print(_intake_sync_dry_run_skip(batch, batch_bytes))
            skipped += 1
    else:
        watermark = last_scanned_seq
    if dry_run:
        print(
            f"codync-diy intake sync: status=dry-run scanned={scanned} "
            f"would_archive={archived} skipped={skipped} last_seq={watermark}"
        )
        return 0
    if new_items:
        existing_archives = latest["archives"] if latest is not None else []
        updated_archives = _intake_sync_merge_archives(
            existing_archives, new_items
        )
        if updated_archives != existing_archives:
            latest_doc = {
                "version": INTAKE_SYNC_LATEST_VERSION,
                "updated_at": _intake_sync_utc_now(),
                "archives": updated_archives,
            }
            atomic_write_bytes(latest_path, pretty_json_bytes(latest_doc), 0o600)
    if previous_last_seq is None or watermark != previous_last_seq:
        state_doc = {
            "version": INTAKE_SYNC_STATE_VERSION,
            "group_id": group["id"],
            "last_seq": watermark,
            "updated_at": _intake_sync_utc_now(),
        }
        atomic_write_bytes(state_path, pretty_json_bytes(state_doc), 0o600)
    print(
        f"codync-diy intake sync: status=ok scanned={scanned} "
        f"archived={archived} skipped={skipped} last_seq={watermark}"
    )
    return 0


def command_init(args) -> int:
    codync_home = resolve_codync_home(args.codync_home)
    ensure_home_outside_repo(codync_home)
    profile_path = (
        Path(args.profile)
        if args.profile
        else codync_home / "diy" / "team_profile.json"
    )
    manifests_dir = (
        Path(args.manifests_dir)
        if args.manifests_dir
        else profile_path.parent / "manifests"
    )
    for directory in (
        profile_path.parent,
        manifests_dir,
        codync_home / "blackboard",
        codync_home / "bpc.manage" / "state",
    ):
        directory.mkdir(parents=True, exist_ok=True)
    created_profile = False
    if not profile_path.exists():
        with package_root_path() as root:
            example = (
                root / "schemas" / "examples" / "team_profile.example.json"
            )
            data = example.read_bytes()
        atomic_write_bytes(profile_path, data, 0o600)
        created_profile = True
    print(
        f"codync-diy init: home={codync_home} profile={profile_path} "
        f"manifests={manifests_dir} created_profile={'yes' if created_profile else 'no'}"
    )
    return 0


def command_status(args) -> int:
    codync_home = resolve_codync_home(args.codync_home)
    state_path = codync_home / "diy" / "projections.json"
    try:
        state, _raw = parse_json_object(
            state_path, "projection state", missing_code=2
        )
    except CliError as error:
        print(
            f"codync-diy status: {redact(error.message, codync_home)}",
            file=sys.stderr,
        )
        return error.code
    manifests = state.get("manifests")
    count = len(manifests) if isinstance(manifests, dict) else 0
    print("codync-diy status:")
    print(f"  profile_sha256={state.get('profile_sha256')}")
    print("  outreach=retired")
    blackboard_state = state.get("blackboard")
    if isinstance(blackboard_state, dict) and blackboard_state.get("skipped"):
        print("  blackboard=skipped")
    else:
        print(
            f"  blackboard={blackboard_state.get('file_sha256') if isinstance(blackboard_state, dict) else None}"
        )
    print(f"  manifests={count}")
    return 0


def command_rollback(args) -> int:
    codync_home = resolve_codync_home(args.codync_home)
    bpc_args = [
        "rollback",
        "--snapshot",
        str(args.snapshot),
        "--codync-home",
        str(codync_home),
    ]
    if args.state_dir:
        bpc_args += ["--state-dir", str(args.state_dir)]
    if args.dry_run:
        bpc_args.append("--dry-run")
    code, out, err = run_bpc(bpc_args, codync_home)
    if out:
        sys.stdout.write(out if out.endswith("\n") else out + "\n")
    if err:
        sys.stderr.write(redact(err, codync_home))
        if not err.endswith("\n"):
            sys.stderr.write("\n")
    return code


def command_run(args) -> int:
    codync_home = resolve_codync_home(args.codync_home)
    env = dict(os.environ)
    env["CODYNC_HOME"] = str(codync_home)
    bpc_args = list(args.bpc_args or [])
    if bpc_args and bpc_args[0] == "--":
        bpc_args = bpc_args[1:]
    if not bpc_args:
        print("codync-diy run: error: missing bpc.manage arguments", file=sys.stderr)
        return 2
    with package_root_path() as root:
        script = root / "extensions" / "bpc.manage" / "scripts" / "bpc_manage.py"
        proc = subprocess.run(
            [sys.executable, str(script)] + bpc_args,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            env=env,
        )
    if proc.stdout:
        sys.stdout.write(redact(proc.stdout, codync_home))
    if proc.stderr:
        sys.stderr.write(redact(proc.stderr, codync_home))
    return proc.returncode


def command_collab(args) -> int:
    codync_home = resolve_codync_home(args.codync_home)
    subcommand = getattr(args, "collab_command", None)
    if subcommand != "run":
        print("codync-diy collab: error: expected subcommand 'run'", file=sys.stderr)
        return 2
    repo = getattr(args, "repo", None)
    spec = getattr(args, "spec", None)
    if not repo or not spec:
        print("codync-diy collab: error: --repo and --spec are required", file=sys.stderr)
        return 2
    worker_args = [
        "run",
        "--repo",
        str(repo),
        "--spec",
        str(spec),
        "--codync-home",
        str(codync_home),
    ]
    if getattr(args, "board_root", None):
        worker_args += ["--board-root", str(args.board_root)]
    if getattr(args, "profile", None):
        worker_args += ["--profile", str(args.profile)]
    if getattr(args, "timeout", None) is not None:
        worker_args += ["--timeout", str(args.timeout)]
    env = dict(os.environ)
    env["CODYNC_HOME"] = str(codync_home)
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    with package_root_path() as root:
        script = root / "extensions" / "blackboard" / "collab_runner.py"
        if not script.is_file():
            print(
                "codync-diy collab: error: collab_runner.py is missing from the package",
                file=sys.stderr,
            )
            return 2
        try:
            proc = subprocess.run(
                [sys.executable, "-B", str(script), *worker_args],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                env=env,
            )
        except OSError as error:
            print(
                redact(
                    f"codync-diy collab: error: failed to launch runner: {error}",
                    codync_home,
                ),
                file=sys.stderr,
            )
            return 2
    if proc.stdout:
        sys.stdout.write(redact(proc.stdout, codync_home))
    if proc.stderr:
        sys.stderr.write(redact(proc.stderr, codync_home))
    return proc.returncode


def command_gc(args) -> int:
    codync_home = resolve_codync_home(args.codync_home)
    state_dir = (
        Path(args.state_dir)
        if args.state_dir
        else codync_home / "bpc.manage" / "state"
    )
    repo_real = (
        Path(os.path.realpath(str(PACKAGE_ROOT)))
        if PACKAGE_ROOT is not None
        else None
    )
    try:
        state_real = Path(os.path.realpath(str(state_dir), strict=True))
    except (RuntimeError, OSError) as error:
        print(f"codync-diy gc: error: cannot resolve state dir: {error}", file=sys.stderr)
        return 2
    if repo_real is not None:
        try:
            state_real.relative_to(repo_real)
        except ValueError:
            pass
        else:
            print(
                "codync-diy gc: error: refusing to gc inside the public repository",
                file=sys.stderr,
            )
            return 2
    keep = max(0, int(args.keep))
    snapshots = sorted(
        state_real.glob("snapshot-*.json"), key=lambda path: path.name
    )
    remove = snapshots[:-keep] if keep else snapshots
    for path in remove:
        if args.dry_run:
            print(f"[dry-run] gc remove {path.name}")
        else:
            try:
                path.unlink()
            except OSError as error:
                print(f"codync-diy gc: error: cannot remove {path}: {error}", file=sys.stderr)
                return 2
            print(f"gc remove {path.name}")
    print(
        f"codync-diy gc: {'would remove' if args.dry_run else 'removed'} "
        f"{len(remove)} snapshot(s), kept {len(snapshots) - len(remove)}"
    )
    return 0
