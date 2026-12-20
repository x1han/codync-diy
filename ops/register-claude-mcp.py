#!/usr/bin/env python3
"""Register the codync_outreach stdio MCP server in Claude Code's config.

Claude Code stores per-project MCP registrations in ``~/.claude.json`` under
``projects[<canonical project path>].mcpServers``.  This helper updates only
the ``codync_outreach`` entry for the requested project directories, preserves
all unrelated configuration, backs up an existing config before changing it,
and writes atomically.

Standard library only.
"""

import argparse
import json
import os
import stat
import sys
import tempfile
from datetime import datetime, timezone

DEFAULT_CODYNC_PORT = "19222"
MCP_SERVER_NAME = "codync_outreach"


def eprint(message):
    print(message, file=sys.stderr)


def canonical_project_key(path):
    """Return the canonical directory key matching Claude Code's stored form."""
    expanded = os.path.realpath(os.path.expanduser(path))
    if len(expanded) > 1:
        if os.name == "nt":
            trimmed = expanded.rstrip("\\/")
            # Keep a drive root such as C:\ intact.
            if len(trimmed) == 2 and trimmed.endswith(":"):
                trimmed += "\\"
        else:
            trimmed = expanded.rstrip("/")
            if not trimmed:
                trimmed = "/"
        expanded = trimmed
    return expanded


def build_parser():
    parser = argparse.ArgumentParser(
        description="Register codync_outreach in Claude Code project configs "
        "(~/.claude.json)."
    )
    parser.add_argument(
        "--server",
        required=True,
        help="Absolute path to the codync-outreach-mcp.py server.",
    )
    parser.add_argument(
        "--python",
        dest="python_bin",
        default=sys.executable,
        help="Python interpreter used to launch the stdio MCP server.",
    )
    parser.add_argument(
        "--codync-home",
        default=None,
        help="Codync host home. CODYNC_HOME is written to env only when it "
        "differs from the default ~/.codync.",
    )
    parser.add_argument(
        "--port",
        default=DEFAULT_CODYNC_PORT,
        help="Codync host API port. CODYNC_PORT is written to env only when "
        "it differs from the default 19222.",
    )
    parser.add_argument(
        "--project",
        action="append",
        default=[],
        dest="projects",
        help="Claude Code project directory (repeatable). Trailing slashes "
        "are canonicalized.",
    )
    parser.add_argument(
        "--claude-json",
        default="~/.claude.json",
        help="Path to Claude Code's config file (default: ~/.claude.json).",
    )
    return parser


def fail(message):
    eprint("error: %s" % message)
    return 1


def _create_backup(config_path, data, mode):
    """Atomically create a unique timestamped backup without overwriting one."""
    parent = os.path.dirname(config_path) or "."
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    base = "%s.bak.%s" % (config_path, stamp)
    fd, tmp_path = tempfile.mkstemp(
        prefix=".%s.bak." % os.path.basename(config_path),
        suffix=".tmp",
        dir=parent,
    )
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(tmp_path, mode)
        counter = 0
        while True:
            candidate = base if counter == 0 else "%s-%d" % (base, counter)
            try:
                os.link(tmp_path, candidate)
                return candidate
            except FileExistsError:
                counter += 1
                continue
            except OSError:
                # File systems without hard links: exclusive create fallback.
                try:
                    out_fd = os.open(
                        candidate, os.O_WRONLY | os.O_CREAT | os.O_EXCL, mode
                    )
                except FileExistsError:
                    counter += 1
                    continue
                try:
                    with os.fdopen(out_fd, "wb") as handle:
                        handle.write(data)
                        handle.flush()
                        os.fsync(handle.fileno())
                    os.chmod(candidate, mode)
                except BaseException:
                    try:
                        os.unlink(candidate)
                    except OSError:
                        pass
                    raise
                return candidate
    finally:
        try:
            os.unlink(tmp_path)
        except OSError:
            pass


def main(argv=None):
    args = build_parser().parse_args(argv)
    config_path = os.path.abspath(os.path.expanduser(args.claude_json))

    existed = os.path.exists(config_path)
    if existed and not os.path.isfile(config_path):
        return fail("%s exists but is not a regular file" % config_path)

    existing_bytes = None
    if existed:
        try:
            with open(config_path, "rb") as handle:
                existing_bytes = handle.read()
        except OSError as exc:
            return fail("cannot read %s: %s" % (config_path, exc))
        try:
            data = json.loads(existing_bytes.decode("utf-8"))
        except UnicodeDecodeError as exc:
            return fail("%s is not valid UTF-8 JSON: %s" % (config_path, exc))
        except ValueError as exc:
            return fail("%s contains invalid JSON: %s" % (config_path, exc))
        if not isinstance(data, dict):
            return fail("%s must contain a JSON object at the top level" % config_path)
    else:
        data = {"projects": {}}

    # Canonicalize and dedupe project keys in the order given.
    keys = []
    seen = set()
    for raw_project in args.projects:
        if not raw_project:
            continue
        key = canonical_project_key(raw_project)
        if key not in seen:
            seen.add(key)
            keys.append(key)

    if not keys:
        print("no project directories given; nothing to register")
        return 0

    projects = data.get("projects")
    if projects is None:
        projects = {}
        data["projects"] = projects
    if not isinstance(projects, dict):
        return fail("%s: 'projects' must be a JSON object" % config_path)

    default_home = os.path.join(os.path.expanduser("~"), ".codync")
    entry_env = {}
    if args.codync_home is not None:
        home_value = os.path.expanduser(args.codync_home)
        if canonical_project_key(home_value) != canonical_project_key(default_home):
            entry_env["CODYNC_HOME"] = home_value
    port_value = str(args.port)
    if port_value != DEFAULT_CODYNC_PORT:
        entry_env["CODYNC_PORT"] = port_value

    entry = {
        "type": "stdio",
        "command": args.python_bin,
        "args": [args.server],
        "env": entry_env,
    }

    for key in keys:
        project = projects.get(key)
        if project is None:
            project = {}
            projects[key] = project
        elif not isinstance(project, dict):
            return fail(
                "%s: projects[%r] must be a JSON object" % (config_path, key)
            )
        servers = project.get("mcpServers")
        if servers is None:
            servers = {}
            project["mcpServers"] = servers
        elif not isinstance(servers, dict):
            return fail(
                "%s: projects[%r].mcpServers must be a JSON object"
                % (config_path, key)
            )
        servers[MCP_SERVER_NAME] = {
            "type": entry["type"],
            "command": entry["command"],
            "args": list(entry["args"]),
            "env": dict(entry["env"]),
        }

    new_text = json.dumps(data, ensure_ascii=False, indent=2) + "\n"
    new_bytes = new_text.encode("utf-8")

    if existed and existing_bytes == new_bytes:
        print("unchanged: %s" % config_path)
        return 0

    if existed:
        mode = stat.S_IMODE(os.stat(config_path).st_mode)
    else:
        mode = 0o600

    backup_path = None
    if existed:
        try:
            backup_path = _create_backup(config_path, existing_bytes, mode)
        except OSError as exc:
            return fail("cannot create backup for %s: %s" % (config_path, exc))
        if not os.path.isfile(backup_path):
            return fail("backup %s was not created" % backup_path)

    parent = os.path.dirname(config_path) or "."
    tmp_path = None
    try:
        os.makedirs(parent, exist_ok=True)
        fd, tmp_path = tempfile.mkstemp(
            prefix=".claude.json.", suffix=".tmp", dir=parent
        )
        try:
            with os.fdopen(fd, "wb") as handle:
                handle.write(new_bytes)
                handle.flush()
                os.fsync(handle.fileno())
            os.chmod(tmp_path, mode)
            os.replace(tmp_path, config_path)
            tmp_path = None
        finally:
            if tmp_path is not None:
                try:
                    os.unlink(tmp_path)
                except OSError:
                    pass
    except OSError as exc:
        return fail("cannot write %s: %s" % (config_path, exc))

    for key in keys:
        print("registered %s for %s" % (MCP_SERVER_NAME, key))
    if backup_path is not None:
        print("backup: %s" % backup_path)
    print("updated: %s" % config_path)
    return 0


if __name__ == "__main__":
    sys.exit(main())
