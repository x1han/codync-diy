#!/usr/bin/env python3
"""codync-diy: thin root integration for the codync-diy monorepo.

Two subcommands consume the same ``team_profile.json`` and project it to the
three runtime surfaces without importing any extension module:

  sync   validate the team profile, drive bpc.manage compile plus read-only
         on_demand installation, project ``$CODYNC_HOME/outreach/group_policy.json``
         (managed fields only, preserving everything else, with a backup of the
         old file) and ``$CODYNC_HOME/blackboard/team_bindings.json``, then record
         projection hashes in ``$CODYNC_HOME/diy/projections.json``.
  check  chain outreach ``--preflight``, bpc.manage ``check-live`` and verify the
         profile plus three projections against the recorded hashes.

Exit codes: 0 ok, 1 drift or validation failure, 2 undecidable or usage/config
error.  Standard library only; extension scripts run as subprocesses.
"""

from __future__ import annotations

import argparse
import errno
import json
import os
import re
import shutil
import sqlite3
import stat
import subprocess
import sys
import tempfile
import time
from pathlib import Path

VERSION = "0.3.0"
REPO_ROOT = Path(__file__).resolve().parents[1]
BPC_SCRIPT = REPO_ROOT / "extensions" / "bpc.manage" / "scripts" / "bpc_manage.py"
OUTREACH_SCRIPT = REPO_ROOT / "extensions" / "outreach" / "codync-outreach-mcp.py"

OUTREACH_DEFAULTS = {
    "briefing_mode": "dri",
    "allow_cross_group_reach": False,
    "brief_quota_without_boss": 3,
    "strict_workorder": False,
}
BLACKBOARD_BINDINGS_SCHEMA = "codync-diy/blackboard-bindings/v1"
PROJECTIONS_SCHEMA = "codync-diy/projections/v1"
SAFE_COMPONENT_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
BUNDLE_SHA_RE = re.compile(r"bundle_sha256=([0-9a-f]{64})")
IDENTITY_RE = re.compile(r"^(?:admin|lead)$")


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
    repo_text = str(REPO_ROOT)
    if repo_text and repo_text != "/":
        result = result.replace(repo_text, "$REPO")
    return result


def atomic_write_bytes(path: Path, data: bytes, mode: int) -> None:
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
    except OSError as error:
        raise CliError(2, f"cannot create output directory {path.parent}: {error}")
    try:
        fd, tmp_name = tempfile.mkstemp(
            prefix="." + path.name + ".", suffix=".tmp", dir=str(path.parent)
        )
    except OSError as error:
        raise CliError(2, f"cannot create temporary file in {path.parent}: {error}")
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(tmp_name, mode)
        os.replace(tmp_name, path)
    except BaseException as error:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        if isinstance(error, OSError):
            raise CliError(2, f"cannot write {path}: {error}")
        raise


def next_backup_path(path: Path, stamp: str | None = None) -> Path:
    stamp = stamp or time.strftime("%Y%m%dT%H%M%SZ", time.gmtime())
    candidate = path.with_name(f"{path.name}.bak.{stamp}")
    counter = 1
    while True:
        if candidate.is_symlink():
            raise CliError(
                2,
                f"cannot back up {path}: backup target must not be a symlink: {candidate}",
            )
        if not candidate.exists():
            return candidate
        candidate = path.with_name(f"{path.name}.bak.{stamp}-{counter}")
        counter += 1


def preflight_backup_target(path: Path, label: str) -> None:
    """Validate a backup target before any side-effecting sync step runs."""
    if path.is_symlink():
        raise CliError(2, f"{label} backup target must not be a symlink: {path}")
    if path.exists() and not path.is_file():
        raise CliError(2, f"{label} backup target is not a regular file: {path}")
    ancestor = _nearest_existing_path(path.parent)
    if ancestor is None:
        raise CliError(2, f"{label} backup has no accessible parent directory: {path.parent}")
    if ancestor.is_symlink() and not ancestor.exists():
        raise CliError(2, f"{label} backup parent path is a broken symlink: {ancestor}")
    if not ancestor.is_dir():
        raise CliError(2, f"{label} backup parent path is not a directory: {ancestor}")


def backup_existing(path: Path, stamp: str | None = None) -> Path:
    candidate = next_backup_path(path, stamp)
    try:
        shutil.copy2(path, candidate)
    except OSError as error:
        try:
            os.unlink(candidate)
        except OSError:
            pass
        raise CliError(2, f"cannot back up {path}: {error}")
    return candidate


def _nearest_existing_path(path: Path) -> Path | None:
    current = path
    while True:
        if current.exists() or current.is_symlink():
            return current
        if current.parent == current:
            return None
        current = current.parent


def preflight_projection_target(path: Path, label: str, require_writable: bool) -> None:
    """Validate a projection target path type and permissions before any write."""
    if path.is_symlink():
        raise CliError(2, f"{label} target must not be a symlink: {path}")
    if path.exists() and not path.is_file():
        raise CliError(2, f"{label} target is not a regular file: {path}")
    if path.exists():
        try:
            with path.open("rb") as handle:
                handle.read(1)
        except OSError as error:
            raise CliError(2, f"{label} target is not readable: {path}: {error}")
    ancestor = _nearest_existing_path(path.parent)
    if ancestor is None:
        raise CliError(2, f"{label} has no accessible parent directory: {path.parent}")
    if ancestor.is_symlink() and not ancestor.exists():
        raise CliError(2, f"{label} parent path is a broken symlink: {ancestor}")
    if not ancestor.is_dir():
        raise CliError(2, f"{label} parent path is not a directory: {ancestor}")
    if require_writable and not os.access(ancestor, os.W_OK | os.X_OK):
        raise CliError(2, f"{label} parent directory is not writable: {ancestor}")


def copy_backup_no_follow(source: Path, backup: Path) -> None:
    """Create a backup copy without following or overwriting symlinks."""
    if backup.is_symlink():
        raise CliError(
            2,
            f"cannot back up {source}: backup target must not be a symlink: {backup}",
        )
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
    if hasattr(os, "O_NOFOLLOW"):
        flags |= os.O_NOFOLLOW
    created = False
    try:
        with open(source, "rb") as src_handle:
            dst_fd = os.open(str(backup), flags, 0o600)
            created = True
            try:
                with os.fdopen(dst_fd, "wb") as dst_handle:
                    shutil.copyfileobj(src_handle, dst_handle)
                    dst_handle.flush()
                    os.fsync(dst_handle.fileno())
            except BaseException:
                try:
                    os.close(dst_fd)
                except OSError:
                    pass
                raise
        shutil.copystat(source, backup)
    except OSError as error:
        if created:
            try:
                os.unlink(backup)
            except OSError:
                pass
        raise CliError(2, f"cannot back up {source}: {error}")


def apply_projection_transaction(
    backups: list[tuple[Path, Path]],
    writes: list[tuple[Path, bytes, int]],
) -> None:
    """Create backups and write all projection files, rolling back on failure."""
    undo: list[tuple] = []
    try:
        for source, backup in backups:
            copy_backup_no_follow(source, backup)
            undo.append(("unlink", backup))
        for path, data, mode in writes:
            existed = path.exists()
            old = path.read_bytes() if existed else None
            old_mode = stat.S_IMODE(path.stat().st_mode) if existed else None
            atomic_write_bytes(path, data, mode)
            undo.append(("restore", path, old, old_mode))
    except BaseException as error:
        for item in reversed(undo):
            try:
                if item[0] == "unlink":
                    os.unlink(item[1])
                else:
                    _, path, old, old_mode = item
                    if old is None:
                        try:
                            path.unlink()
                        except OSError:
                            pass
                    else:
                        atomic_write_bytes(
                            path, old, old_mode if old_mode is not None else 0o644
                        )
            except Exception:
                pass
        if isinstance(error, CliError):
            raise
        if isinstance(error, OSError):
            raise CliError(2, f"cannot write projections: {error}")
        raise


def run_bpc(args: list[str], codync_home: Path) -> tuple[int, str, str]:
    env = dict(os.environ)
    env["CODYNC_HOME"] = str(codync_home)
    proc = subprocess.run(
        [sys.executable, str(BPC_SCRIPT)] + args,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        env=env,
    )
    return proc.returncode, proc.stdout, proc.stderr


def run_outreach_preflight(codync_home: Path) -> tuple[int, str, str]:
    env = dict(os.environ)
    env["CODYNC_HOME"] = str(codync_home)
    proc = subprocess.run(
        [sys.executable, str(OUTREACH_SCRIPT), "--preflight"],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        env=env,
    )
    return proc.returncode, proc.stdout, proc.stderr


def load_profile(path: Path) -> tuple[dict, str]:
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


def lookup_bot_cwd(
    codync_home: Path, target: str
) -> tuple[str, str | None, Path | None, str | None]:
    """Read-only lookup of a live bot's config.cwd from the host database.

    Returns ``(status, bot_id, cwd, detail)`` where status is ``ok``,
    ``missing_db``, or ``unreadable_db``.  A missing or unreadable host
    database is distinguishable from a readable database whose target does
    not resolve, so on_demand manifests can fail undecidable (exit 2).
    """
    db_path = codync_home / "codync.db"
    if not db_path.exists():
        return "missing_db", None, None, f"host database not found: {db_path}"
    if not db_path.is_file():
        return (
            "unreadable_db",
            None,
            None,
            f"host database is not a regular file: {db_path}",
        )
    try:
        connection = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    except sqlite3.Error as error:
        return (
            "unreadable_db",
            None,
            None,
            f"cannot open host database read-only: {error}",
        )
    try:
        try:
            rows = connection.execute(
                "select id, deleted, config from bots"
            ).fetchall()
        except sqlite3.Error as error:
            return (
                "unreadable_db",
                None,
                None,
                f"cannot read bots table from host database: {error}",
            )
    finally:
        connection.close()
    if not target:
        return "ok", None, None, None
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

    def usable(row):
        config = row["config"]
        return not (
            row["deleted"]
            or row["malformed"]
            or config.get("kind") == "group"
            or config.get("hidden")
        )

    wanted = target.strip().lower()
    rows = [row for row in parsed if usable(row)]
    matches = [row for row in rows if row["id"].lower() == wanted]
    if not matches:
        by_name = []
        for row in rows:
            name = row["config"].get("name")
            if isinstance(name, str) and name.lower() == wanted:
                by_name.append(row)
        matches = by_name
    if not matches:
        for row in rows:
            name = row["config"].get("name")
            if isinstance(name, str) and wanted in name.lower().split():
                matches.append(row)
    if len(matches) != 1:
        return "ok", None, None, None
    row = matches[0]
    cwd = row["config"].get("cwd")
    if isinstance(cwd, str) and cwd.strip():
        return "ok", row["id"], Path(cwd), None
    return "ok", row["id"], None, None


def resolve_install_root(
    manifest_path: Path, manifest: dict, codync_home: Path, local_root: Path | None
) -> Path | None:
    """Compute the on-demand install root the same way for sync and check.

    Returns None when the manifest itself pins ``on_demand_install_root`` so
    bpc.manage resolves it relative to its own local root.
    """
    if manifest.get("on_demand_install_root"):
        return None
    has_on_demand = bool(manifest.get("on_demand"))
    target = manifest.get("deploy", {}).get("target", "")
    if not isinstance(target, str):
        target = ""
    status, bot_id, cwd, detail = lookup_bot_cwd(codync_home, target)
    if cwd is not None:
        return cwd
    if has_on_demand and status != "ok":
        raise CliError(
            2,
            f"cannot determine on_demand install root: {detail}",
        )
    if has_on_demand and bot_id is None:
        raise CliError(
            2,
            f"cannot determine on_demand install root: deploy.target '{target}' "
            "does not resolve to a single live bot in the host database",
        )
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


def expected_outreach_managed(profile: dict) -> dict:
    managed = dict(OUTREACH_DEFAULTS)
    block = profile.get("outreach")
    if isinstance(block, dict):
        for key, value in block.items():
            managed[key] = value
    return managed


def project_outreach_bytes(
    existing: dict | None, managed: dict
) -> tuple[dict, dict]:
    """Return (new_document, effective_managed_values)."""
    doc = dict(existing) if existing is not None else {"version": 1, "groups": {}}
    defaults = doc.get("defaults")
    if defaults is None:
        defaults = {}
    if not isinstance(defaults, dict):
        raise CliError(1, "existing group_policy.json defaults must be an object")
    defaults = dict(defaults)
    for key, value in managed.items():
        defaults[key] = value
        if key in doc:
            doc[key] = value
    doc["defaults"] = defaults
    effective = {key: defaults.get(key) for key in managed}
    return doc, effective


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
    home_real = Path(os.path.realpath(str(codync_home)))
    repo_real = Path(os.path.realpath(str(REPO_ROOT)))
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
    profile, profile_sha = load_profile(profile_path)
    manifest_entries = load_manifests(manifests_dir)

    # Preflight every projection target and compute the full projection
    # content before writing anything, so a bad path/type/permission or a
    # malformed existing projection fails controlled with no partial writes.
    managed = expected_outreach_managed(profile)
    outreach_path = codync_home / "outreach" / "group_policy.json"
    blackboard_path = codync_home / "blackboard" / "team_bindings.json"
    state_path = codync_home / "diy" / "projections.json"
    require_writable = not args.dry_run
    preflight_projection_target(
        outreach_path, "outreach group_policy.json", require_writable
    )
    preflight_projection_target(
        blackboard_path, "blackboard team_bindings.json", require_writable
    )
    preflight_projection_target(state_path, "projection state", require_writable)
    existing_doc = None
    old_bytes = None
    if outreach_path.exists():
        existing_doc, old_bytes = parse_json_object(
            outreach_path, "existing group_policy.json", missing_code=1
        )
    new_doc, effective = project_outreach_bytes(existing_doc, managed)
    new_bytes = pretty_json_bytes(new_doc)
    managed_sha = sha256_bytes(canonical_json(effective))
    outreach_file_sha = sha256_bytes(new_bytes)
    outreach_changed = old_bytes is None or old_bytes != new_bytes
    old_file_sha = sha256_bytes(old_bytes) if old_bytes is not None else None
    blackboard_doc = build_blackboard_doc(profile, profile_sha)
    blackboard_bytes = pretty_json_bytes(blackboard_doc)
    blackboard_sha = sha256_bytes(blackboard_bytes)
    bb_old_bytes = None
    if blackboard_path.exists():
        try:
            bb_old_bytes = blackboard_path.read_bytes()
        except OSError as error:
            raise CliError(2, f"cannot read existing blackboard bindings: {error}")
    bb_changed = bb_old_bytes is None or bb_old_bytes != blackboard_bytes
    backup_name = None
    bb_backup = None
    outreach_backup_path = None
    blackboard_backup_path = None
    if outreach_changed and old_bytes is not None:
        outreach_backup_path = next_backup_path(outreach_path)
        preflight_backup_target(outreach_backup_path, "outreach group_policy.json")
        backup_name = outreach_backup_path.name
    if bb_changed and bb_old_bytes is not None:
        blackboard_backup_path = next_backup_path(blackboard_path)
        preflight_backup_target(
            blackboard_backup_path, "blackboard team_bindings.json"
        )
        bb_backup = blackboard_backup_path.name

    # 2. Drive bpc.manage compile / read-only on_demand install per manifest.
    manifest_state = {}
    pending_success_lines: list[str] = []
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
        if args.dry_run:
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
            if not line.startswith("install-on-demand:"):
                continue
            match = re.search(r"(?:would_install|installed)=(\d+)", line)
            if match:
                installed = int(match.group(1))
        if args.dry_run:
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
        if args.apply:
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
        pending_success_lines.append(
            f"  [ok] bpc.manage: manifest={manifest_path.name} "
            f"compiled_sha256={compiled_sha}"
            + (f" installed_on_demand={installed}" if installed else "")
        )

    if args.dry_run:
        print(
            f"  [dry-run] outreach: path=outreach/group_policy.json "
            f"changed={'yes' if outreach_changed else 'no'} "
            f"file_sha256={outreach_file_sha} managed_sha256={managed_sha}"
        )
        print(
            f"  [dry-run] blackboard: path=blackboard/team_bindings.json "
            f"changed={'yes' if bb_changed else 'no'} file_sha256={blackboard_sha}"
        )
        print("codync-diy sync: dry-run (no files written)")
        return 0

    # 3. Project outreach group_policy.json, blackboard team_bindings.json,
    #    and record the state file as one transaction.
    backups: list[tuple[Path, Path]] = []
    writes: list[tuple[Path, bytes, int]] = []
    if outreach_backup_path is not None:
        backups.append((outreach_path, outreach_backup_path))
    if blackboard_backup_path is not None:
        backups.append((blackboard_path, blackboard_backup_path))
    if outreach_changed:
        writes.append((outreach_path, new_bytes, 0o644))
    if bb_changed:
        writes.append((blackboard_path, blackboard_bytes, 0o644))
    state = {
        "schema": PROJECTIONS_SCHEMA,
        "profile_sha256": profile_sha,
        "outreach": {
            "path": "outreach/group_policy.json",
            "managed_fields": sorted(managed),
            "managed_sha256": managed_sha,
            "file_sha256": outreach_file_sha,
            "previous_file_sha256": old_file_sha,
            "backup": backup_name,
        },
        "blackboard": {
            "path": "blackboard/team_bindings.json",
            "file_sha256": blackboard_sha,
            "previous_file_sha256": (
                sha256_bytes(bb_old_bytes) if bb_old_bytes is not None else None
            ),
            "backup": bb_backup,
        },
        "manifests": manifest_state,
    }
    writes.append((state_path, pretty_json_bytes(state), 0o600))
    apply_projection_transaction(backups, writes)
    for line in pending_success_lines:
        print(line)
    print(
        f"  [ok] outreach: path=outreach/group_policy.json "
        f"changed={'yes' if outreach_changed else 'no'} "
        f"file_sha256={outreach_file_sha} managed_sha256={managed_sha}"
        + (f" backup={backup_name}" if backup_name else "")
    )
    print(
        f"  [ok] blackboard: path=blackboard/team_bindings.json "
        f"changed={'yes' if bb_changed else 'no'} file_sha256={blackboard_sha}"
        + (f" backup={bb_backup}" if bb_backup else "")
    )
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
            profile, profile_sha = load_profile(profile_path)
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

    # 4. Outreach projection hash + managed-field consistency.
    if profile is not None and state is not None:
        outreach_state = state.get("outreach")
        outreach_path = codync_home / "outreach" / "group_policy.json"
        try:
            doc, raw = parse_json_object(
                outreach_path, "outreach group_policy.json", missing_code=1
            )
            actual_file_sha = sha256_bytes(raw)
            recorded_file = (
                outreach_state.get("file_sha256")
                if isinstance(outreach_state, dict)
                else None
            )
            managed = expected_outreach_managed(profile)
            defaults = doc.get("defaults")
            if not isinstance(defaults, dict):
                defaults = {}
            effective = {key: defaults.get(key) for key in managed}
            top_ok = all(
                (key not in doc) or doc.get(key) == value
                for key, value in managed.items()
            )
            managed_sha = sha256_bytes(canonical_json(effective))
            recorded_managed = (
                outreach_state.get("managed_sha256")
                if isinstance(outreach_state, dict)
                else None
            )
            if (
                actual_file_sha == recorded_file
                and managed_sha == recorded_managed
                and effective == managed
                and top_ok
            ):
                record(
                    0,
                    "outreach-hash",
                    f"group_policy.json matches managed_sha256={managed_sha}",
                )
            else:
                reasons = []
                if actual_file_sha != recorded_file:
                    reasons.append("file_sha256 drift")
                if managed_sha != recorded_managed or effective != managed:
                    reasons.append("managed fields drift")
                if not top_ok:
                    reasons.append("top-level managed field drift")
                record(1, "outreach-hash", "; ".join(reasons))
        except CliError as error:
            record(error.code, "outreach-hash", redact(error.message, codync_home))

    # 5. Blackboard projection hash consistency.
    if profile is not None and profile_sha is not None and state is not None:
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
        try:
            base = bpc_base_args(
                profile_path,
                manifest_path,
                manifest,
                codync_home,
                local_root,
                builtin_root,
            )
        except CliError as error:
            detail = redact(error.message, codync_home)
            record(2, f"bpc.manage:{name}", detail)
            record(2, f"check-live:{name}", detail)
            continue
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

    # 7. Outreach preflight.
    preflight_code, preflight_out, preflight_err = run_outreach_preflight(codync_home)
    if preflight_code == 0:
        ok_lines = [line for line in preflight_out.splitlines() if line.startswith("[ok]")]
        record(
            0,
            "outreach-preflight",
            f"{len(ok_lines)} checks passed",
        )
    else:
        detail = redact(
            (preflight_out or preflight_err).strip(), codync_home
        )
        detail = " | ".join(detail.splitlines()[-4:]) if detail else "preflight failed"
        record(1, "outreach-preflight", detail)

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


def add_common_options(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--profile",
        help="team_profile.json path (default: $CODYNC_HOME/diy/team_profile.json)",
    )
    parser.add_argument(
        "--manifests-dir",
        help="directory of bpc.manage manifest JSON files (default: <profile dir>/manifests)",
    )
    parser.add_argument("--local-root", help="override bpc.manage --local-root")
    parser.add_argument("--builtin-root", help="override bpc.manage --builtin-root")
    parser.add_argument(
        "--codync-home",
        help="Codync home directory (default: $CODYNC_HOME or ~/.codync)",
    )


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="codync-diy",
        description="Thin root integration: sync and check the codync-diy team profile projections.",
    )
    parser.add_argument("--version", action="store_true", help="print version and exit")
    sub = parser.add_subparsers(dest="command", metavar="{sync,check}")
    sync_parser = sub.add_parser(
        "sync", help="validate team_profile and project instructions, outreach policy, and blackboard bindings"
    )
    add_common_options(sync_parser)
    sync_parser.add_argument(
        "--dry-run", action="store_true", help="print planned changes without writing"
    )
    sync_parser.add_argument(
        "--apply",
        action="store_true",
        help="also apply compiled instructions to live bots via host API",
    )
    check_parser = sub.add_parser(
        "check", help="chain preflight, check-live, and projection hash consistency"
    )
    add_common_options(check_parser)
    return parser


def main(argv=None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.version:
        print(f"codync-diy {VERSION}")
        return 0
    if not args.command:
        parser.print_help(sys.stderr)
        return 2
    try:
        if args.command == "sync":
            return command_sync(args)
        if args.command == "check":
            return command_check(args)
    except CliError as error:
        codync_home = resolve_codync_home(getattr(args, "codync_home", None))
        print(
            f"codync-diy: error: {redact(error.message, codync_home)}",
            file=sys.stderr,
        )
        return error.code
    except OSError as error:
        codync_home = resolve_codync_home(getattr(args, "codync_home", None))
        print(
            f"codync-diy: error: {redact(str(error), codync_home)}",
            file=sys.stderr,
        )
        return 2
    except KeyboardInterrupt:
        return 2
    return 2


if __name__ == "__main__":
    sys.exit(main())
