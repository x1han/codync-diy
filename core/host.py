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
REQUIRED_DB_COLUMNS = {
    "bots": ("id", "deleted", "config"),
    "entries": ("seq", "bot_id", "kind", "turn", "created_at", "data"),
    "kv": ("k", "v"),
}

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
        # Codync 2.66.1: dormant group mirror rows only refresh on the next
        # group turn (upstream follow only syncs running rows), so these
        # newer main-bot fields can legitimately lag in dormant mirrors.
        "agentMessaging",
        "cacheWarming",
        "idleCompaction",
        "limits",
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
        connection = sqlite3.connect(f"file:{quoted}?mode=ro", uri=True)
    except sqlite3.Error as error:
        raise HostError(f"cannot open host database read-only: {error}") from error
    try:
        connection.execute("PRAGMA query_only=ON")
    except sqlite3.Error as error:
        connection.close()
        raise HostError(f"cannot enable read-only query mode: {error}") from error
    return connection


def load_bot_rows(
    db_path: Path, include_threads: bool = False
) -> list[dict]:
    connection = connect_ro(db_path)
    try:
        rows = connection.execute("select id, deleted, config from bots").fetchall()
    except sqlite3.Error as error:
        raise HostError(f"cannot read bots table from host database: {error}") from error
    finally:
        connection.close()
    parsed = []
    for bot_id, deleted, config in rows:
        if not isinstance(bot_id, str):
            continue
        if not include_threads and bot_id.startswith("thread-"):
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


def load_all_bot_rows(db_path: Path) -> list[dict]:
    """Return every bot row, including thread-* lanes and group rows."""
    return load_bot_rows(db_path, include_threads=True)


def _parse_created_ms(value: Any) -> float | None:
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


def load_window_entries(
    db_path: Path, since_ms: float, until_ms: float
) -> list[dict]:
    """Load entries within [since_ms, until_ms] read-only.

    ``created_at`` is epoch milliseconds in the host schema (INTEGER); the
    range is prefilted in SQL and validated again in Python.  Numeric strings
    and floats are tolerated on read.  Malformed JSON ``data`` rows are kept
    with ``data=None`` and ``malformed=True``.  This is one table scan, not an
    indexed lookup unless the host schema adds an index on ``created_at``.
    """
    connection = connect_ro(db_path)
    try:
        rows = connection.execute(
            "select seq, bot_id, kind, turn, created_at, data "
            "from entries where created_at >= ? and created_at <= ? "
            "order by seq",
            (since_ms, until_ms),
        ).fetchall()
    except sqlite3.Error as error:
        raise HostError(
            f"cannot read entries table from host database: {error}"
        ) from error
    finally:
        connection.close()
    parsed: list[dict] = []
    for seq, bot_id, kind, turn, created_at, raw_data in rows:
        created_ms = _parse_created_ms(created_at)
        if created_ms is None or created_ms < since_ms or created_ms > until_ms:
            continue
        malformed = False
        data: dict | None
        if raw_data is None or raw_data == "":
            data = {}
        else:
            try:
                decoded = json.loads(raw_data) if isinstance(raw_data, str) else raw_data
            except (TypeError, ValueError):
                decoded = None
                malformed = True
            if isinstance(decoded, dict):
                data = decoded
            else:
                data = None
                malformed = True
        parsed.append(
            {
                "seq": seq,
                "bot_id": bot_id,
                "kind": kind,
                "turn": turn,
                "created_at": created_ms,
                "data": data,
                "malformed": malformed,
            }
        )
    return parsed


def lookup_bot_cwd(codync_home: Path, target: str) -> tuple[str | None, Path | None]:
    """Best-effort read-only lookup of a live bot's config.cwd from the host DB."""
    db_path = Path(codync_home) / "codync.db"
    if not db_path.is_file() or not target:
        return None, None
    try:
        rows = load_bot_rows(db_path)
    except (HostError, OSError, sqlite3.Error):
        return None, None

    def usable(row: dict) -> bool:
        config = row["config"]
        return not (
            row["deleted"]
            or row["malformed"]
            or config.get("kind") == "group"
            or config.get("hidden")
        )

    wanted = target.strip().lower()
    usable_rows = [row for row in rows if usable(row)]
    matches = [row for row in usable_rows if row["id"].lower() == wanted]
    if not matches:
        matches = [
            row
            for row in usable_rows
            if isinstance(row["config"].get("name"), str)
            and row["config"]["name"].lower() == wanted
        ]
    if not matches:
        for row in usable_rows:
            name = row["config"].get("name")
            if isinstance(name, str) and wanted in name.lower().split():
                matches.append(row)
    if len(matches) != 1:
        return None, None
    row = matches[0]
    cwd = row["config"].get("cwd")
    if isinstance(cwd, str) and cwd.strip():
        return row["id"], Path(cwd)
    return row["id"], None


def _thread_ref_candidates(thread_ref: str) -> list[str]:
    raw = thread_ref.strip()
    if not raw:
        return []
    candidates = [raw]
    if raw.startswith("thread-"):
        bare = raw[len("thread-"):].strip()
        if bare and bare not in candidates:
            candidates.append(bare)
    else:
        prefixed = "thread-" + raw
        if prefixed not in candidates:
            candidates.append(prefixed)
    return candidates


def _table_columns(connection: sqlite3.Connection, table: str) -> set[str]:
    try:
        rows = connection.execute(f"pragma table_info({table})").fetchall()
    except sqlite3.Error:
        return set()
    return {
        row[1]
        for row in rows
        if len(row) > 1 and isinstance(row[1], str)
    }


def _parse_thread_json(raw: Any) -> tuple[bool, dict | None]:
    """Return (ok, object). Empty/NULL is ok-with-no-data; malformed is not ok."""
    if raw is None:
        return True, None
    if isinstance(raw, bytes):
        try:
            raw = raw.decode("utf-8")
        except UnicodeDecodeError:
            return False, None
    if not isinstance(raw, str):
        return False, None
    if not raw.strip():
        return True, None
    try:
        decoded = json.loads(raw)
    except (TypeError, ValueError):
        return False, None
    if not isinstance(decoded, dict):
        return False, None
    return True, decoded


def _json_group_id(value: dict | None) -> str | None:
    if not isinstance(value, dict):
        return None
    for container in (value.get("chat"), value):
        if not isinstance(container, dict):
            continue
        group = container.get("group")
        if isinstance(group, dict):
            group_id = group.get("id")
            if isinstance(group_id, str) and group_id.strip():
                return group_id.strip()
    return None


def resolve_thread_owner(db_path: Path, thread_ref: str) -> dict | None:
    """Resolve thread ownership from the host DB read-only.

    Returns ``{"kind": "group"|"bot", "id": ...}`` or ``None`` when ownership
    is absent, ambiguous, malformed, or the database/tables are unavailable.
    Group evidence (``data.chat.group.id`` / group ``threadOf``) is
    authoritative over bot/threadOf evidence.
    """
    if not isinstance(thread_ref, str):
        return None
    candidates = _thread_ref_candidates(thread_ref)
    if not candidates:
        return None
    path = Path(db_path)
    if not path.is_file():
        return None
    try:
        connection = connect_ro(path)
    except (HostError, OSError, sqlite3.Error):
        return None
    try:
        group_ids: set[str] = set()
        bot_ids: set[str] = set()
        placeholders = ",".join("?" for _ in candidates)
        bot_cols = _table_columns(connection, "bots")

        archive_cols = _table_columns(connection, "thread_archive")
        if archive_cols:
            match_cols = [column for column in ("task", "thread") if column in archive_cols]
            if match_cols:
                select_cols = [
                    column
                    for column in ("task", "thread", "bot", "data")
                    if column in archive_cols
                ]
                where = " or ".join(
                    f"{column} in ({placeholders})" for column in match_cols
                )
                params = tuple(candidates) * len(match_cols)
                try:
                    rows = connection.execute(
                        f"select {', '.join(select_cols)} from thread_archive where {where}",
                        params,
                    ).fetchall()
                except sqlite3.Error:
                    return None
                for row in rows:
                    record = dict(zip(select_cols, row))
                    if "data" in record:
                        ok, data = _parse_thread_json(record["data"])
                        if not ok:
                            return None
                        group_id = _json_group_id(data)
                        if group_id:
                            group_ids.add(group_id)
                    bot = record.get("bot")
                    if isinstance(bot, str) and bot.strip():
                        bot_ids.add(bot.strip())

        parked_cols = _table_columns(connection, "parked_threads")
        if parked_cols and "id" in parked_cols:
            select_cols = [
                column for column in ("id", "bot", "config") if column in parked_cols
            ]
            try:
                rows = connection.execute(
                    f"select {', '.join(select_cols)} from parked_threads "
                    f"where id in ({placeholders})",
                    tuple(candidates),
                ).fetchall()
            except sqlite3.Error:
                return None
            for row in rows:
                record = dict(zip(select_cols, row))
                owner: str | None = None
                if "config" in record:
                    ok, config = _parse_thread_json(record["config"])
                    if not ok:
                        return None
                    if config is not None:
                        group_id = _json_group_id(config)
                        if group_id:
                            group_ids.add(group_id)
                        thread_of = config.get("threadOf")
                        if isinstance(thread_of, str) and thread_of.strip():
                            owner = thread_of.strip()
                if owner is None:
                    bot = record.get("bot")
                    if isinstance(bot, str) and bot.strip():
                        owner = bot.strip()
                if owner:
                    bot_ids.add(owner)

        if bot_cols and "id" in bot_cols:
            select_cols = [
                column for column in ("id", "config") if column in bot_cols
            ]
            try:
                rows = connection.execute(
                    f"select {', '.join(select_cols)} from bots "
                    f"where id in ({placeholders})",
                    tuple(candidates),
                ).fetchall()
            except sqlite3.Error:
                return None
            for row in rows:
                record = dict(zip(select_cols, row))
                if "config" not in record:
                    continue
                ok, config = _parse_thread_json(record["config"])
                if not ok:
                    return None
                config = config or {}
                group_id = _json_group_id(config)
                if group_id:
                    group_ids.add(group_id)
                    continue
                if config.get("kind") == "group":
                    row_id = record.get("id")
                    if isinstance(row_id, str) and row_id.strip():
                        group_ids.add(row_id.strip())
                    continue
                thread_of = config.get("threadOf")
                if isinstance(thread_of, str) and thread_of.strip():
                    target_id = thread_of.strip()
                    target_is_group = False
                    try:
                        target_row = connection.execute(
                            f"select {', '.join(select_cols)} from bots where id = ?",
                            (target_id,),
                        ).fetchone()
                    except sqlite3.Error:
                        target_row = None
                    if target_row is not None:
                        target_record = dict(zip(select_cols, target_row))
                        if "config" in target_record:
                            ok, target_config = _parse_thread_json(
                                target_record["config"]
                            )
                            if not ok:
                                return None
                            if (
                                target_config is not None
                                and target_config.get("kind") == "group"
                            ):
                                target_is_group = True
                    if target_is_group:
                        group_ids.add(target_id)
                    else:
                        bot_ids.add(target_id)

        if bot_ids and bot_cols and "config" in bot_cols:
            for owner_id in list(bot_ids):
                try:
                    owner_row = connection.execute(
                        "select config from bots where id = ?", (owner_id,)
                    ).fetchone()
                except sqlite3.Error:
                    return None
                if owner_row is None:
                    continue
                ok, owner_config = _parse_thread_json(owner_row[0])
                if not ok:
                    return None
                if isinstance(owner_config, dict) and owner_config.get("kind") == "group":
                    group_ids.add(owner_id)
                    bot_ids.discard(owner_id)

        if group_ids:
            if len(group_ids) == 1:
                return {"kind": "group", "id": next(iter(group_ids))}
            return None
        if len(bot_ids) == 1:
            return {"kind": "bot", "id": next(iter(bot_ids))}
        return None
    except (sqlite3.Error, OSError, ValueError, TypeError):
        return None
    finally:
        try:
            connection.close()
        except Exception:
            pass


def check_db_schema(
    db_path: Path,
    required_columns: Mapping[str, tuple[str, ...]] | None = None,
) -> tuple[int, str]:
    """Validate host DB tables/columns read-only.

    Missing database or open failure is undecidable (exit 2); a missing table
    or required column is a deterministic failure (exit 1).
    """
    required = required_columns or REQUIRED_DB_COLUMNS
    try:
        connection = connect_ro(db_path)
    except HostError as error:
        return 2, str(error)
    try:
        for table, columns in required.items():
            try:
                names = [
                    row[1]
                    for row in connection.execute(f"pragma table_info({table})")
                ]
            except sqlite3.Error as error:
                return 1, f"cannot inspect table {table}: {error}"
            if not names:
                return 1, f"table {table} is missing"
            missing = [column for column in columns if column not in names]
            if missing:
                return 1, f"table {table} is missing columns: {', '.join(missing)}"
        return 0, "required tables and columns present"
    finally:
        connection.close()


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
    "REQUIRED_DB_COLUMNS",
    "MIRROR_IGNORED_FIELDS",
    "HostError",
    "HostMirrorDrift",
    "resolve_codync_home",
    "get_port",
    "load_token",
    "connect_ro",
    "load_bot_rows",
    "load_all_bot_rows",
    "load_window_entries",
    "lookup_bot_cwd",
    "resolve_thread_owner",
    "check_db_schema",
    "fetch_bot_config",
    "readback_description",
    "host_api",
    "active_group_mirrors",
    "mirror_config_differences",
    "check_active_group_mirrors",
]
