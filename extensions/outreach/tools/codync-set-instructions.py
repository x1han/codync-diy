#!/usr/bin/env python3
"""codync-set-instructions: put one section into a bot's standing instructions.

A bot's standing instructions are its `description` field in the host's
database - the text the host hands to the agent as its system prompt.  This
script rewrites ONE section of it, so a rule can be added, changed or dropped
without touching the rest of the text (which is a hand-written document that
other rules depend on).

It goes through the host's own `updateBot` API, so the host rewrites the bot
and tells the clients; the database is only read, never written.

  usage: codync-set-instructions.py --bot "Alice" \
            --section "outreach transport" --file rules.md [--dry-run]

The section heading is "## <section>".  If the description already has that
section, it is replaced; otherwise the section is appended at the end.

UTF-8, no BOM, LF.
"""
import argparse
import json
import os
import sqlite3
import sys
import time
import urllib.error
import urllib.request

def env_port():
    """The host's local API port: CODYNC_PORT, or 19222.

    Validated the same way as the server: a bad value is a clear SystemExit,
    never a traceback.
    """
    raw = os.environ.get("CODYNC_PORT")
    if raw is None or raw == "":
        return 19222
    try:
        port = int(raw)
    except ValueError:
        raise SystemExit("CODYNC_PORT must be an integer between 1 and 65535, got %r" % raw)
    if not 1 <= port <= 65535:
        raise SystemExit("CODYNC_PORT must be an integer between 1 and 65535, got %r" % raw)
    return port


PORT = env_port()
HOME = os.environ.get("CODYNC_HOME") or os.path.join(os.path.expanduser("~"), ".codync")
DB_PATH = os.path.join(HOME, "codync.db")
TOKEN_PATH = os.path.join(HOME, "token")
BACKUP_DIR = os.path.join(HOME, "instruction-backups")


def api(method, body, timeout=30):
    """One call to the host's local API."""
    try:
        token = open(TOKEN_PATH, encoding="utf-8").read().strip()
    except OSError as error:
        raise SystemExit("the host token is unreadable: %s" % error)
    request = urllib.request.Request(
        "http://127.0.0.1:%d/api/%s" % (PORT, method),
        data=json.dumps(body).encode("utf-8"),
        headers={"Authorization": "Bearer " + token, "Content-Type": "application/json"},
    )
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            return json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as error:
        detail = error.read().decode("utf-8", "replace")[:400]
        raise SystemExit("the host refused %s: %s" % (method, detail))
    except (urllib.error.URLError, OSError, ValueError) as error:
        raise SystemExit("the host is unreachable: %s" % error)


def bots():
    """Every bot on this computer: id -> (name, description, deleted).

    A thread is a bot row too (its config is a copy of the bot's), so the
    `thread-` rows are left out: they are work, not an addressable bot.
    """
    rows = {}
    db = sqlite3.connect("file:%s?mode=ro" % DB_PATH, uri=True)
    try:
        for bot_id, deleted, config in db.execute("select id, deleted, config from bots"):
            if bot_id.startswith("thread-"):
                continue
            try:
                config = json.loads(config)
            except (TypeError, ValueError):
                config = {}
            rows[bot_id] = (config.get("name") or bot_id,
                            config.get("description") or "",
                            bool(deleted))
    finally:
        db.close()
    return rows


def resolve(name, rows):
    """The bot a name means."""
    wanted = (name or "").strip().lower()
    if wanted in rows:
        return wanted, rows[wanted]
    matches = [bot_id for bot_id, (bot_name, _, deleted) in rows.items()
               if not deleted and bot_name.lower() == wanted]
    if not matches:
        matches = [bot_id for bot_id, (bot_name, _, deleted) in rows.items()
                   if not deleted and wanted and wanted in bot_name.lower().split()]
    if not matches:
        raise SystemExit("no bot is called %r. The bots here: %s"
                         % (name, ", ".join(sorted(n for n, _, d in rows.values() if not d))))
    if len(matches) > 1:
        raise SystemExit("%r is ambiguous: %s" % (name, ", ".join(matches)))
    return matches[0], rows[matches[0]]


def strip_section(description, section):
    """The description without the section named `section`."""
    heading = "## %s" % section
    lines = description.split("\n")
    out = []
    inside = False
    for line in lines:
        if inside:
            if line.startswith("#"):
                inside = False
            else:
                continue
        if line.strip() == heading:
            inside = True
            continue
        out.append(line)
    text = "\n".join(out).rstrip()
    return text


def build(description, section, block):
    """The description with the section in it."""
    body = block.strip()
    text = strip_section(description, section)
    if not body:
        return text
    return (text + "\n\n## %s\n\n%s\n" % (section, body)).rstrip() + "\n"


def backup(bot_id, text):
    """A copy of the instructions before they change."""
    os.makedirs(BACKUP_DIR, mode=0o750, exist_ok=True)
    stamp = time.strftime("%Y%m%d-%H%M%S", time.localtime())
    path = os.path.join(BACKUP_DIR, "%s-%s.md" % (bot_id[:8], stamp))
    with open(path, "w", encoding="utf-8", newline="\n") as handle:
        handle.write(text)
    return path


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--bot", required=True, help="the bot's name")
    parser.add_argument("--section", required=True, help="the section heading, without the '## '")
    parser.add_argument("--file", required=True, help="a file holding the section's text")
    parser.add_argument("--dry-run", action="store_true",
                        help="print what would change and stop")
    args = parser.parse_args()

    rows = bots()
    bot_id, (name, description, deleted) = resolve(args.bot, rows)
    if deleted:
        raise SystemExit("%s is deleted" % name)
    with open(args.file, encoding="utf-8") as handle:
        block = handle.read()

    updated = build(description, args.section, block)
    if updated == description:
        print("%s: already says this - nothing to change" % name)
        return 0

    if args.dry_run:
        print("--- %s (%s): would go from %d to %d characters" % (
            name, bot_id, len(description), len(updated)))
        print("--- the section it would carry ---")
        print("## %s\n\n%s" % (args.section, block.strip()))
        return 0

    path = backup(bot_id, description)
    answer = api("updateBot", {"id": bot_id, "description": updated})
    saved = ((answer.get("bot") or {}).get("description") or "")
    if saved and saved != updated:
        print("!! the host stored something else - read it back before trusting it")
    print("%s (%s): the section is in (%d -> %d characters)" % (
        name, bot_id, len(description), len(updated)))
    print("backup: %s" % path)
    print("note: the bot keeps its old instructions until it gets a new session")
    return 0


if __name__ == "__main__":
    sys.exit(main())
