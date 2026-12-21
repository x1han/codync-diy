"""Shared profile -> locked, crash-recoverable projection, check, doctor, maintenance.

Consumers: the root ``codync-diy`` CLI (``tools/cli.py``) and the legacy
``ops/codync-diy.py`` wrapper.  All projection writes go through the shared
storage primitives; validation goes through ``core.profile``.

Non-dry-run ``sync`` holds a per-``CODYNC_HOME`` exclusive file lock, renders
the outreach, blackboard, and state bytes before touching any target, creates
exclusive backups, atomically writes each projection output, and writes
``diy/projections.json`` last as the commit point.  A crash before that commit
may leave already-written outputs and/or best-effort backups on disk; rerunning
``sync`` converges deterministically (already-new outputs report ``changed=no``)
and records only backups created by the successful run in ``projections.json``.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
from contextlib import contextmanager
from importlib import resources
from pathlib import Path

from . import host as _host
from .profile import ProfileValidationError, validate_team_profile
from .storage import (
    StorageLockTimeout,
    atomic_exclusive_backup,
    atomic_write_bytes as _shared_atomic_write_bytes,
    file_lock,
)

VERSION = "0.5.3"
SYNC_LOCK_TIMEOUT = 30.0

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


def run_outreach_preflight(codync_home: Path) -> tuple[int, str, str]:
    env = dict(os.environ)
    env["CODYNC_HOME"] = str(codync_home)
    with package_root_path() as root:
        script = root / "extensions" / "outreach" / "codync-outreach-mcp.py"
        proc = subprocess.run(
            [sys.executable, str(script), "--preflight"],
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

    # 3. Pre-render outreach group_policy.json bytes/hashes.
    managed = expected_outreach_managed(profile)
    outreach_path = codync_home / "outreach" / "group_policy.json"
    existing_doc = None
    old_bytes = None
    if outreach_path.exists():
        existing_doc, old_bytes = parse_json_object(
            outreach_path, "existing group_policy.json", missing_code=1
        )
    else:
        old_bytes = None
    new_doc, effective = project_outreach_bytes(existing_doc, managed)
    new_bytes = pretty_json_bytes(new_doc)
    managed_sha = sha256_bytes(canonical_json(effective))
    outreach_file_sha = sha256_bytes(new_bytes)
    outreach_changed = old_bytes is None or old_bytes != new_bytes
    old_file_sha = sha256_bytes(old_bytes) if old_bytes is not None else None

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
        print(
            f"  [dry-run] outreach: path=outreach/group_policy.json "
            f"changed={'yes' if outreach_changed else 'no'} "
            f"file_sha256={outreach_file_sha} managed_sha256={managed_sha}"
        )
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
    backup_name = None
    if outreach_changed and old_bytes is not None:
        backup_name = backup_existing(outreach_path).name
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
        "outreach": {
            "path": "outreach/group_policy.json",
            "managed_fields": sorted(managed),
            "managed_sha256": managed_sha,
            "file_sha256": outreach_file_sha,
            "previous_file_sha256": old_file_sha,
            "backup": backup_name,
        },
        "blackboard": blackboard_state,
        "manifests": manifest_state,
    }
    state_path = codync_home / "diy" / "projections.json"
    state_bytes = pretty_json_bytes(state)

    if outreach_changed:
        atomic_write_bytes(outreach_path, new_bytes, 0o644)
    print(
        f"  [ok] outreach: path=outreach/group_policy.json "
        f"changed={'yes' if outreach_changed else 'no'} "
        f"file_sha256={outreach_file_sha} managed_sha256={managed_sha}"
        + (f" backup={backup_name}" if backup_name else "")
    )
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




# --- doctor / lifecycle helpers ---------------------------------------------


REQUIRED_DB_COLUMNS = _host.REQUIRED_DB_COLUMNS


def _check_db_schema(db_path: Path) -> tuple[int, str]:
    return _host.check_db_schema(db_path, REQUIRED_DB_COLUMNS)


def _timer_check() -> tuple[int, str]:
    systemctl = shutil.which("systemctl")
    if systemctl is None:
        return 0, "skipped (systemctl unavailable on this host)"
    try:
        proc = subprocess.run(
            [systemctl, "--user", "is-active", "codync-outreach-deliver.timer"],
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
        return 0, "codync-outreach-deliver.timer is active"
    return 1, f"codync-outreach-deliver.timer state={state or 'unknown'}"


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

    # 1. Host connectivity via the outreach preflight (token/db/bots/api).
    preflight_code, preflight_out, preflight_err = run_outreach_preflight(codync_home)
    if preflight_code == 0:
        ok_lines = [
            line for line in preflight_out.splitlines() if line.startswith("[ok]")
        ]
        record(
            0,
            "host-connectivity",
            f"preflight ok ({len(ok_lines)} checks passed)",
        )
    else:
        detail = redact(
            (preflight_out or preflight_err).strip(), codync_home
        )
        detail = " | ".join(detail.splitlines()[-4:]) if detail else "preflight failed"
        record(1, "host-connectivity", detail)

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
            ):
                record(
                    0,
                    "outreach-hash",
                    f"group_policy.json matches managed_sha256={managed_sha}",
                )
            else:
                record(
                    1,
                    "outreach-hash",
                    f"drift file_sha256={actual_file_sha} recorded={recorded_file}",
                )
        except CliError as error:
            record(error.code, "outreach-hash", redact(error.message, codync_home))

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

    # 5. Delivery timer state.
    timer_code, timer_detail = _timer_check()
    record(timer_code, "timer", timer_detail)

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
        codync_home / "outreach",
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
    outreach_state = state.get("outreach")
    print(
        f"  outreach={outreach_state.get('file_sha256') if isinstance(outreach_state, dict) else None}"
    )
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
