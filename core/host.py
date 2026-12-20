"""Shared read-only Codync host access and active group mirror checks."""

from __future__ import annotations

import http.client
import json
import os
import sqlite3
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any, Mapping

from .storage import StoragePathError, resolve_path_checked

DEFAULT_PORT = 19222
UPDATE_METHOD = "updateBot"
UPDATE_TIMEOUT = 30

# Config fields a group chat mirror row intentionally overrides relative to the
# main bot record (dispatch/as_side semantics plus host-managed placement).
# Every other config field, especially description/backend/model/fallbacks,
# must stay consistent with the main bot row.
MIRROR_IGNORED_FIELDS = frozenset(
    {
        "id",
        "threadOf",
        "createdAt",
        "createdBy",
        "notify",
        "lead",
        "pinned",
        "position",
        "section",
        "autoName",
        "offeredToNetwork",
        "reachableByAssistants",
        "computer",
        "manageTeam",
        "sharedMemory",
        "threadAgent",
        "threadFallbacks",
        "threadMode",
        "threadFastMode",
        "threadCompaction",
        "projects",
    }
)


class HostError(Exception):
    """A controlled host-state or host-API error."""


class HostMirrorDrift(HostError):
    """One or more active group mirror rows disagree with the main bot row."""

    def __init__(self, message: str, issues: list[dict] | None = None):
        super().__init__(message)
        self.issues = issues or []


def resolve_codync_home(
    explicit: str | None = None, *, env: Mapping[str, str] | None = None
) -> Path:
    if explicit:
        return Path(explicit)
    source = os.environ if env is None else env
    value = source.get("CODYNC_HOME")
    if value:
        return Path(value)
    return Path(os.path.expanduser("~")) / ".codync"


def get_port(env: Mapping[str, str] | None = None) -> int:
    source = os.environ if env is None else env
    raw = source.get("CODYNC_PORT")
    if raw is None or raw == "":
        return DEFAULT_PORT
    try:
        port = int(raw)
    except ValueError as exc:
        raise HostError("CODYNC_PORT must be an integer between 1 and 65535") from exc
    if not 1 <= port <= 65535:
        raise HostError("CODYNC_PORT must be an integer between 1 and 65535")
    return port


def load_token(codync_home: Path) -> str:
    token_path = Path(codync_home) / "token"
    try:
        token = token_path.read_text(encoding="utf-8").strip()
    except (OSError, UnicodeDecodeError) as error:
        raise HostError(f"host token is unreadable ({token_path}): {error}") from error
    if not token:
        raise HostError(f"host token is empty ({token_path})")
    return token


def connect_ro(db_path: Path) -> sqlite3.Connection:
    path = Path(db_path)
    if not path.is_file():
        raise HostError(f"host database not found: {db_path}")
    try:
        resolved = resolve_path_checked(path, "host database")
    except StoragePathError as error:
        raise HostError(str(error)) from error
    quoted = urllib.parse.quote(str(resolved), safe="/")
    try:
        return sqlite3.connect(f"file:{quoted}?mode=ro", uri=True)
    except sqlite3.Error as error:
        raise HostError(f"cannot open host database read-only: {error}") from error


def load_bot_rows(db_path: Path) -> list[dict]:
    connection = connect_ro(db_path)
    try:
        rows = connection.execute("select id, deleted, config from bots").fetchall()
    except sqlite3.Error as error:
        raise HostError(f"cannot read bots table from host database: {error}") from error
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


def fetch_bot_config(config_db: Path, bot_id: str) -> dict | None:
    connection = connect_ro(config_db)
    try:
        row = connection.execute(
            "select config from bots where id = ?", (bot_id,)
        ).fetchone()
    except sqlite3.Error as error:
        raise HostError(f"cannot read bot {bot_id} from host database: {error}") from error
    finally:
        connection.close()
    if row is None:
        return None
    raw = row[0]
    try:
        parsed = json.loads(raw) if raw else {}
    except (TypeError, ValueError) as error:
        raise HostError(f"host database has malformed config for bot {bot_id}") from error
    if not isinstance(parsed, dict):
        raise HostError(f"host database has malformed config for bot {bot_id}")
    return parsed


def readback_description(db_path: Path, bot_id: str, label: str = "apply") -> str:
    config = fetch_bot_config(db_path, bot_id)
    if config is None:
        raise HostError(
            f"{label}: cannot read back instructions for bot {bot_id} from host database"
        )
    description = config.get("description", "")
    if description is None:
        return ""
    if not isinstance(description, str):
        raise HostError(
            f"{label}: readback description for bot {bot_id} is not a string"
        )
    return description


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def host_api(
    port: int,
    token: str,
    method: str,
    body: dict,
    timeout: int = UPDATE_TIMEOUT,
) -> dict:
    """Call only the public local updateBot endpoint (no proxy, no redirects)."""
    if method != UPDATE_METHOD:
        raise HostError(
            f"refusing host API method {method!r}: only '{UPDATE_METHOD}' is allowed"
        )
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
        raise HostError(
            f"host refused {method}: HTTP {error.code} {redact(detail)}".strip()
        ) from error
    except (
        urllib.error.URLError,
        http.client.HTTPException,
        OSError,
        ValueError,
    ) as error:
        raise HostError(f"host {method} failed: {redact(str(error))}") from error
    if not 200 <= status < 300:
        raise HostError(f"host refused {method}: HTTP {status}")
    try:
        parsed = json.loads(raw) if raw.strip() else {}
    except ValueError as error:
        raise HostError(f"host {method} returned invalid JSON: {error}") from error
    if not isinstance(parsed, dict):
        raise HostError(f"host {method} returned non-object JSON")
    return parsed


def _is_group_mirror_row(row: dict, bot_id: str) -> bool:
    row_id = row.get("id")
    if not isinstance(row_id, str) or row_id == bot_id:
        return False
    if row_id.startswith("groupchat-") and row_id.endswith("." + bot_id):
        return True
    config = row.get("config")
    return isinstance(config, dict) and config.get("threadOf") == bot_id


def active_group_mirrors(db_path: Path, bot_id: str) -> list[dict]:
    """Return all deleted=0 active group mirror rows for ``bot_id``."""
    rows = load_bot_rows(db_path)
    mirrors = [
        row
        for row in rows
        if not row["deleted"] and _is_group_mirror_row(row, bot_id)
    ]
    mirrors.sort(key=lambda row: row["id"])
    return mirrors


def mirror_config_differences(main_config: dict, mirror_config: dict) -> list[str]:
    """Return config fields that must match between main and mirror rows."""
    keys = set(main_config) | set(mirror_config)
    return sorted(
        key
        for key in keys
        if key not in MIRROR_IGNORED_FIELDS
        and main_config.get(key) != mirror_config.get(key)
    )


def check_active_group_mirrors(
    db_path: Path,
    bot_id: str,
    main_config: dict,
    *,
    expected_description: str | None = None,
    label: str = "mirror",
) -> list[dict]:
    """Validate every deleted=0 group mirror against the main bot record.

    Raises HostMirrorDrift when any active mirror has a malformed config, a
    description that does not match ``expected_description``, or any
    non-side config field that differs from ``main_config``.  Returns the
    inspected mirror rows on success.
    """
    mirrors = active_group_mirrors(db_path, bot_id)
    issues: list[dict] = []
    for mirror in mirrors:
        mirror_id = mirror["id"]
        if mirror["malformed"]:
            raise HostError(
                f"{label}: active group mirror config is malformed: {mirror_id}"
            )
        config = mirror["config"]
        fields = mirror_config_differences(main_config, config)
        if expected_description is not None:
            actual = config.get("description", "")
            if actual is None:
                actual = ""
            if actual != expected_description and "description" not in fields:
                fields.append("description")
                fields.sort()
        if fields:
            issues.append({"id": mirror_id, "fields": fields})
    if issues:
        detail = "; ".join(
            f"{issue['id']} fields={','.join(issue['fields'])}" for issue in issues
        )
        raise HostMirrorDrift(
            f"{label}: active group mirror drift: {detail}", issues
        )
    return mirrors


__all__ = [
    "DEFAULT_PORT",
    "UPDATE_METHOD",
    "UPDATE_TIMEOUT",
    "MIRROR_IGNORED_FIELDS",
    "HostError",
    "HostMirrorDrift",
    "resolve_codync_home",
    "get_port",
    "load_token",
    "connect_ro",
    "load_bot_rows",
    "fetch_bot_config",
    "readback_description",
    "host_api",
    "active_group_mirrors",
    "mirror_config_differences",
    "check_active_group_mirrors",
]
