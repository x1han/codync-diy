#!/usr/bin/env python3
"""codync-outreach: let a Codync bot reach the places it cannot write to.

What this is
------------
A *bridge that lives outside the host*, in four parts:

  1. this server - a stdio MCP server, registered with the Antigravity CLI
     as `codync_outreach`.  It is the tool surface: what a bot may call.
  2. the shared skill (`codync-outreach-skill.md`) - the policy surface: when
     a bot is expected to call which tool, and how it is expected to write.
  3. the state directory (`~/.codync/outreach/`) - one file per dispatched
     job, so the work survives the agent process that started it.
  4. the delivery timer (`codync-outreach-deliver.py`, a systemd --user
     timer) - the return leg: it brings a finished job's result back to the
     caller and wakes it.

It is NOT a Codync plugin: a Codync plugin (an agent, a connector, a skill in
the marketplace) is installed into the host and runs inside it.  This runs
outside, and only uses the host's own local API and a read-only look at its
database.  The host binary is never patched.

The rules themselves live in three files next to this one - the work
order's rules, the state between turns and the room's budget - and this
file is the glue: the host, the tools and the JSON-RPC wire.  The three
modules are loaded by path, they know nothing about this file, and every
path and every host call they need is given to them by the caller, at the
time of the call.

Why it exists
-------------
The host lets a bot write only into its own chat.  A group room turn cannot
`add_task` (`own_chat` in `host/src/chat/work/tools.rs`) and cannot
`message_bot` (`host/src/chat/team.rs:545` - the reply would come back to the
sender's own chat, away from the room that asked), and no API writes a message
*as* a bot - so a bot cannot speak into a room it is not already answering in,
and cannot hand work to another bot from the room.

Two lanes, one mechanism
------------------------
  lane A - reach a bot:  `reach` posts a work order into that bot's OWN chat,
                         where its own turn may start its own background thread
                         (its Claude Code thread in advisor mode).  The result
                         comes back to the CALLER on its own: the delivery
                         timer watches the target and posts the report into the
                         caller's own chat, which wakes the caller.  Nobody
                         has to poll.
  lane B - reach a room: `speak_in_group` puts a trigger line into a group and
                         wakes a member; the member answers in the room in its
                         own voice.

`list_reach_targets` is the roster for both lanes: the bots that can be handed
work, and the groups that can be spoken into.

Tools
-----
reach(to, title, goal, context, acceptance, from?, note?)
                                      lane A: post the work order into a bot's own chat
reach_status(to, since?, waitSeconds?, from?) lane A: the target's newest reply, its task list, and the delivery state
speak_in_group(message, to, ...)      lane B: post into the group and wake a member
list_reach_targets()                   both lanes: the bots and the groups

Three guards
------------
The dispatch chain and the room are both loops waiting to happen, so both are
watched:

  * the chain: a bot may not dispatch to a bot that is already upstream of it
    (A -> B -> C -> A is refused).
  * the room: a bot may not close a loop the room's bots are passing between
    themselves (the last three speakers plus this one), may not flood the room
    (ten posts a minute), and may not keep talking where nobody answers.  A
    room that closed a loop is shut to that room for three minutes.
  * the target: one live job per target.  Two jobs for the same bot at the
    same time cannot be told apart afterwards - the target runs them as
    background threads and they finish in any order - so the second one is
    refused (2026-11-26).

A third rule is the boss's, not a loop: the room may not be addressed all at
once.  Naming nobody wakes every member, and so do @all / @everyone, so
`speak_in_group` requires a named member and refuses those words.

And the server refuses to act at all when it cannot tell which bot it runs
inside: a job without a caller has no address to come back to, and the loop
guards above are about that caller's chain (2026-11-26).

Why lane B is a trigger line and not a message: a bot that sits in its own
private chat cannot post into a group, and the only way a bot's own words
reach a group is a room turn in which that bot answers - so the tool posts the
line that starts such a turn.  The posted line is a *user* message (the boss's
voice, marked `pasted` and tagged [outreach · <name>]); the host queues a member that is
busy elsewhere and says so in the room.

And a job that was dispatched IN a group gets one short line back into that
group when it is done: the line names the task and asks the target to say
the conclusion in its own words.  A job dispatched only in a private chat
stays private - no line, ever.  Which lane a dispatch came from is read out
of the host's own transcript (see `origin_group`), and anything that cannot
be told apart is private: a private job must never inherit a group's
origin.

The host API it speaks to is POST http://127.0.0.1:19222/api/<method> with the
bearer token in ~/.codync/token.  The roster comes from ~/.codync/codync.db,
read only.

The MCP wire format is newline-delimited JSON, or `Content-Length`
framing when the client sends it - the two shapes MCP clients use.
"""
import contextlib
import hashlib
import importlib.util
import json
import os
import re
import sqlite3
import sys
import time
import urllib.error
import urllib.request

class ToolError(Exception):
    """A refusal the agent should read and act on."""


# --- the server's own modules -------------------------------------------------
#
# The rules are in three files next to this one: the work order's rules,
# the state between turns, and the room's budget.  They are loaded by path
# (the file names carry hyphens, so they cannot be imported by name) and
# they know nothing about this file: the paths and the host are given to
# them by the caller, every time, so the same rules work against a live
# home directory and against a temporary one in a test.
#
# The server is installed to ~/.local/bin/codync-outreach-mcp.py, and the
# three modules go with it, into the same directory.
HERE = os.path.dirname(os.path.realpath(os.path.abspath(__file__)))


def load_sibling(name, filename):
    """One of this server's own modules, loaded by path."""
    path = os.path.join(HERE, filename)
    if not os.path.isfile(path):
        raise SystemExit(
            "the outreach server needs %s next to it: %s" % (filename, path))
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


workorder = load_sibling("codync_outreach_workorder", "codync-outreach-workorder.py")
state = load_sibling("codync_outreach_state", "codync-outreach-state.py")
room = load_sibling("codync_outreach_room", "codync-outreach-room.py")

# One exception class for the whole server: the modules raise it, and the
# server catches it.
for _module in (workorder, state, room):
    _module.ToolError = ToolError
del _module


PROTOCOL_VERSIONS = ("2025-11-25", "2025-06-18", "2025-03-26", "2024-11-05")
DEFAULT_PROTOCOL_VERSION = "2025-03-26"
SERVER_NAME = "codync_outreach"
SERVER_VERSION = "1.0.0"

def env_port():
    """The host's local API port: CODYNC_PORT, or 19222."""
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
MAX_MESSAGE = 4000
MAX_REPLY = 4000
MAX_TASK = 2500
MAX_WAIT = 300
TERMINAL = ("done", "failed", "stopped")

# --- the three parts of a work order -----------------------------------------
#
# The rules of a work order - the three parts, their minimum lengths, the
# placeholder words and the cut - live in `codync-outreach-workorder.py`.
# The numbers are read from that module (see `_MOVED_CONSTANTS` at the end
# of this file), so there is exactly one place that owns them.

# How long a reply without a background thread may sit before the wait gives
# up: the target answered, and it started no thread, so that answer is it.
REPLY_GRACE = 30

# --- the state the tool keeps between turns -----------------------------------
#
# One file per dispatched job, so two writers (the agent's MCP server and the
# delivery timer) never lose each other's work, and so a job survives the
# agent process that started it.  The paths are set once the host's home
# directory is known, below.
STATE_DIR = None
PENDING_DIR = None
BUDGET_PATH = None
# A job is chased for this long after it was dispatched.  It is a day ON
# PURPOSE: the completion marker is the only thing that closes a job, so a
# marked report that arrives hours late is still the result (measured live:
# an 86-minute job's real report landed 55 minutes after the wrong delivery
# and the old 30-minute windows dropped it).  A job past this TTL is pruned.
ORDER_TTL = 24 * 60 * 60
# A job that has waited this long no longer holds the one-job-per-target
# lock, and no longer holds the self-dispatch guards: a target that never
# answers must not hold its dispatcher hostage for a day.  This is the LOCK
# release only - it does NOT close the job, and it does NOT deliver
# anything.  (It used to be 30 minutes, and closing was rolled into it -
# which is how a 25-character acknowledgement became the "result" of an
# 86-minute job.)
JOB_STALE_SECONDS = 4 * 60 * 60
# The stale patrol: a job that has waited this long without its marker gets
# ONE heartbeat (threads still running) or ONE stuck alert (nothing
# running, the target silent) in the dispatcher's own chat.  The job stays
# open either way - only the marker closes it.
STALE_NOTIFY_SECONDS = 30 * 60
# How long the target may have said nothing before "no threads and no
# marker" counts as stuck rather than merely quiet.
STUCK_SILENCE_SECONDS = 600
# The report-writing grace before a stuck alert: a thread that JUST ended
# usually means the model is writing its final report right now (measured
# live 2026-11-29: the false alert fired 31 s after the thread ended, and
# the real report landed 24 s later).  While the target's newest thread
# activity is younger than this, the patrol says nothing - it can always
# alert on a later pass, and the marker can always land first.
STUCK_GRACE_SECONDS = 180
# The awaiting-close patrol for DELEGATED jobs: after the result came back,
# the dispatcher has this long to let the group hear the conclusion before
# it is reminded in its own chat ...
AWAITING_CLOSE_REMIND_SECONDS = 15 * 60
# ... and this long before the group itself is told, once, that the loop is
# still open.
AWAITING_CLOSE_ESCALATE_SECONDS = 30 * 60

# --- the room post budget ----------------------------------------------------
#
# The rules a room needs so its bots cannot flood it, repeat themselves, or
# pass a loop around each other live in `codync-outreach-room.py`, with
# their numbers.  They are read from that module (see `_MOVED_CONSTANTS`).

# A reply this short is an acknowledgement ("收到"), not the result.
ACK_MAX_CHARS = 80
# The completion marker.  The work order tells the target to end its result
# with [OUTREACH_DONE:<job id>]; the reply that carries exactly that marker
# is the result of THAT job.  It is what makes a reply answerable: without
# it, two jobs for the same bot are told apart by nothing but the order in
# which they were filed, and the slower one gets the faster one's report.
MARKER_PREFIX = workorder.MARKER_PREFIX
# The marker at the END of a line: the marker and nothing after it.
MARKER_TAIL_RE = re.compile(re.escape(MARKER_PREFIX) + r"([0-9a-f]+)\]\s*$")
# A line that only opens or closes a code fence: it says nothing, so the
# line before it is the last line that counts.
FENCE_RE = re.compile(r"^[`~]{3,}\s*\w*\s*$")
# The decoration a reply puts around its last line: markdown emphasis and
# quoting.
DECORATION = "`*_~>"
# The punctuation a Chinese or an English sentence ends with.  The marker's
# own "]" is NOT in here: it is part of the marker.
TRAILING_PUNCTUATION = "。．.，,、；;：:！!？?…—～~）)】」』〉》"
# How long a bot has to wait before it may dispatch itself again.  Two
# self-dispatches in a row is a loop with extra steps.
SELF_COOLDOWN_SECONDS = 60
# The marker a relayed post carries ([outreach · <who>]; old transcript
# rows still carry 【<who> 转达】) and the rule that the
# room must not be addressed all at once live in `codync-outreach-room.py`.

# --- where the host lives ----------------------------------------------------


def codync_home():
    """The Codync directory: CODYNC_HOME, or ~/.codync."""
    return os.environ.get("CODYNC_HOME") or os.path.join(os.path.expanduser("~"), ".codync")


HOME = codync_home()
DB_PATH = os.path.join(HOME, "codync.db")
TOKEN_PATH = os.path.join(HOME, "token")
STATE_DIR = os.path.join(HOME, "outreach")
PENDING_DIR = os.path.join(STATE_DIR, "pending")
BUDGET_PATH = os.path.join(STATE_DIR, "budget.json")


def api(method, body, timeout=30):
    """One call to the host's local API.  Raises ToolError on a refusal."""
    try:
        token = open(TOKEN_PATH, encoding="utf-8").read().strip()
    except OSError as error:
        raise ToolError("the host token is unreadable: %s" % error)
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
        raise ToolError("the host refused %s: %s" % (method, detail))
    except (urllib.error.URLError, OSError, ValueError) as error:
        raise ToolError("the host is unreachable: %s" % error)


# --- preflight ---------------------------------------------------------------


def mirror_lane(bot_id, config):
    """Whether a bots row is a per-group mirror lane, not a reachable bot.

    The host keeps a ``groupchat-<group>.<bot>`` row for each group member
    and links it to the canonical bot with ``threadOf``.  Mirrors share the
    canonical display name and working directory, so treating them as peers
    makes every display name ambiguous.  They are addressing lanes only.
    """
    if isinstance(bot_id, str) and bot_id.startswith("groupchat-"):
        return True
    return isinstance(config, dict) and bool(config.get("threadOf"))


REQUIRED_COLUMNS = {
    "bots": ("id", "deleted", "config"),
    "entries": ("seq", "bot_id", "kind", "turn", "created_at", "data"),
    "kv": ("k", "v"),
}


def preflight(db_path=None, token_path=None, api_func=None):
    """Check the token, database, bot row and host API, read-only.

    Returns (ok, lines).  The token's contents are never printed, and every
    check catches its own errors so one failure does not hide the others.
    """
    db_path = db_path if db_path is not None else DB_PATH
    token_path = token_path if token_path is not None else TOKEN_PATH
    if api_func is None:
        api_func = api
    lines = []
    ok = [True]

    def say(passed, name, detail):
        if not passed:
            ok[0] = False
        lines.append("[%s] %s: %s" % ("ok" if passed else "FAIL", name, detail))

    token = None
    try:
        with open(token_path, encoding="utf-8") as handle:
            token = handle.read().strip()
    except Exception as error:
        say(False, "token", "%s is unreadable: %s" % (token_path, error))
    else:
        if token:
            say(True, "token", "readable and non-empty")
        else:
            say(False, "token", "%s is empty" % token_path)

    bot_id = None
    try:
        db = sqlite3.connect("file:%s?mode=ro" % db_path, uri=True)
        try:
            for table, columns in REQUIRED_COLUMNS.items():
                names = [row[1] for row in db.execute("pragma table_info(%s)" % table)]
                if not names:
                    raise ValueError("table %s is missing" % table)
                missing = [column for column in columns if column not in names]
                if missing:
                    raise ValueError("table %s is missing columns: %s"
                                     % (table, ", ".join(missing)))
            say(True, "db", "%s has the required tables and columns" % db_path)
            usable = 0
            for row_id, deleted, config in db.execute(
                    "select id, deleted, config from bots"):
                if not row_id or str(row_id).startswith("thread-"):
                    continue
                if deleted:
                    continue
                try:
                    parsed = json.loads(config) if config else {}
                except (TypeError, ValueError):
                    parsed = {}
                if not isinstance(parsed, dict):
                    parsed = {}
                if mirror_lane(row_id, parsed):
                    continue
                if parsed.get("kind") == "group" or parsed.get("hidden"):
                    continue
                usable += 1
                if bot_id is None:
                    bot_id = row_id
            if bot_id is not None:
                say(True, "bot", "%s (first usable bot of %d)" % (bot_id, usable))
            else:
                say(False, "bot", "no usable bot in %s" % db_path)
        finally:
            db.close()
    except Exception as error:
        say(False, "db", "%s: %s" % (db_path, error))

    if token and bot_id:
        try:
            api_func("history", {"botId": bot_id, "limit": 1})
            say(True, "api", "history answered for %s" % bot_id)
        except Exception as error:
            say(False, "api", "history failed for %s: %s" % (bot_id, error))
        try:
            answer = api_func("chatCall", {"botId": bot_id, "name": "work_status"})
            if not isinstance(answer, dict):
                raise ValueError("response is not an object")
            tasks = answer.get("tasks")
            if tasks is not None and not isinstance(tasks, list):
                raise ValueError("tasks is not a list")
            say(True, "work_status", "chatCall work_status answered for %s" % bot_id)
        except Exception as error:
            say(False, "work_status", "chatCall work_status failed for %s: %s"
                % (bot_id, error))
    else:
        lines.append("[FAIL] api/work_status: not checked (needs a readable token and a usable bot)")
        ok[0] = False

    return ok[0], lines


# --- the state the tool keeps between turns -----------------------------------


def state_dir():
    """The state directory, made if it is not there yet."""
    return state.state_dir(STATE_DIR, PENDING_DIR)


def write_json(path, payload):
    """Write JSON atomically: a reader never sees half a file."""
    return state.write_json(path, payload, STATE_DIR, PENDING_DIR)


def read_json(path, fallback):
    """Read JSON, or the fallback when it is missing or broken."""
    return state.read_json(path, fallback)


def order_path(order_id):
    """Where one dispatched job is filed."""
    return state.order_path(order_id, PENDING_DIR)


def merge_orders(current, incoming):
    """Two views of one job file: the further along one wins."""
    return state.merge_orders(current, incoming)


def write_order(order):
    """File a dispatched job, without losing another writer's update."""
    return state.write_order(order, PENDING_DIR, STATE_DIR, file_lock)


def file_order_after_send(order):
    """File a job whose work order has ALREADY gone out."""
    return state.file_order_after_send(order, PENDING_DIR, STATE_DIR, file_lock)


def read_orders():
    """Every filed job, newest first."""
    return state.read_orders(PENDING_DIR, STATE_DIR)


def prune_orders(orders, now):
    """Drop the jobs nobody will chase any more; return the ones that stay."""
    return state.prune_orders(orders, now, PENDING_DIR, STATE_DIR, ORDER_TTL)


def prune_target_locks(orders):
    """Remove the per-target locks of targets that have no live job left."""
    return state.prune_target_locks(orders, PENDING_DIR)


def remove_lock_if_free(path):
    """Unlink a lock file, but only while it is provably free."""
    return state.remove_lock_if_free(path)


def lock_is_free(path):
    """Whether the lock file at `path` is free to be removed."""
    return state.lock_is_free(path)


def pid_alive(pid):
    """Whether a process is running - without disturbing it."""
    return state.pid_alive(pid)


def when_text(moment):
    """A moment in ms, as a short local time string."""
    return state.when_text(moment)


def blocking_job(target_id, orders, now):
    """The live job that keeps a second job for the same target from going out."""
    return state.blocking_job(target_id, orders, now, JOB_STALE_SECONDS)


def dispatch_chain(caller_id, orders, depth=8):
    """Every bot upstream of the caller: its ancestors, nearest first."""
    return state.dispatch_chain(caller_id, orders, depth)


# --- the roster --------------------------------------------------------------


def roster():
    """Every bot on this computer: id -> its facts.

    `deleted` is a COLUMN on the bots table, not a key in the config JSON
    (`bots(id, rev, deleted, config, session_id, read_rev)`); `hidden` really
    is in the config.
    """
    rows = {}
    try:
        db = sqlite3.connect("file:%s?mode=ro" % DB_PATH, uri=True)
    except sqlite3.Error as error:
        raise ToolError("the bot roster is unreadable: %s" % error)
    try:
        try:
            bots = list(db.execute("select id, deleted, config from bots"))
        except sqlite3.Error as error:
            raise ToolError("the bot roster is unreadable: %s" % error)
        for bot_id, deleted, config in bots:
            if bot_id.startswith("thread-"):
                continue  # a background thread, not a bot to hand work to
            try:
                config = json.loads(config)
            except (TypeError, ValueError):
                config = {}
            if mirror_lane(bot_id, config):
                continue  # a per-group mirror lane, not a canonical bot
            rows[bot_id] = {
                "id": bot_id,
                "name": config.get("name") or bot_id,
                "kind": config.get("kind") or "agent",
                "backend": config.get("backend") or "",
                "cwd": config.get("cwd") or "",
                "hidden": bool(config.get("hidden")),
                "deleted": bool(deleted),
                "groups": [],
            }
        for bot_id, deleted, config in bots:
            if bot_id.startswith("thread-") or deleted:
                continue
            try:
                config = json.loads(config)
            except (TypeError, ValueError):
                continue
            if (config.get("kind") or "agent") != "group":
                continue
            for member in config.get("members") or []:
                if member in rows:
                    rows[member]["groups"].append(config.get("name") or bot_id)
    finally:
        db.close()
    return rows


def handles(name):
    """The names a bot answers to: its name, its name without spaces, its first word.

    The same rule the group chat uses for an @-mention - and it is the
    ROOM's rule, so it is the room's code: two copies of a mention rule
    drift apart, and a drifted mention rule wakes the wrong bot.
    """
    return room.handles(name)


def caller_bot(rows):
    """The bot this server runs inside.

    The agent runs in its bot's own working directory and this server is the
    agent's child, so the working directory names the bot - the host gives an
    agent no other way to say who it is.

    There is no second way in.  `from` used to be a fallback for when the
    working directory did not match, and that was an open door: the agent
    writes `from` itself, so any agent could claim to be any bot, sign that
    bot's work orders, and take that bot's results back to itself - which
    also breaks the anti-loop chain, because the chain was walked with the
    claimed name.  So `from` is now display-only, and a bot that cannot be
    named by its working directory gets nothing done.

    Hidden bots are skipped here too: a hidden bot is one the others are not
    meant to see, so it does not get to dispatch work that others will see
    come back from it.
    """
    try:
        cwd = os.path.realpath(os.getcwd())
    except OSError:
        cwd = ""
    if not cwd:
        return None
    for info in rows.values():
        if info["kind"] == "group" or info["deleted"] or info["hidden"]:
            continue
        bot_cwd = (info.get("cwd") or "").strip()
        if bot_cwd and os.path.realpath(bot_cwd) == cwd:
            return info
    return None


# --- the groups --------------------------------------------------------------


def visible_groups():
    """The groups on this computer: id -> {name, members}."""
    groups = {}
    try:
        db = sqlite3.connect("file:%s?mode=ro" % DB_PATH, uri=True)
    except sqlite3.Error as error:
        raise ToolError("the group list is unreadable: %s" % error)
    try:
        for bot_id, deleted, config in db.execute("select id, deleted, config from bots"):
            try:
                config = json.loads(config)
            except (TypeError, ValueError):
                continue
            if (config.get("kind") or "") != "group" or deleted:
                continue
            groups[bot_id] = {
                "id": bot_id,
                "name": config.get("name") or bot_id,
                "members": [m for m in (config.get("members") or []) if m],
            }
    except sqlite3.Error as error:
        raise ToolError("the group list is unreadable: %s" % error)
    finally:
        db.close()
    return groups


def resolve_group(name):
    """The group a caller means: by id or by name; the only one if there is one."""
    groups = visible_groups()
    if not groups:
        raise ToolError("there is no group on this computer")
    wanted = (name or "").strip().lower()
    if wanted:
        for group in groups.values():
            if wanted in (group["id"].lower(), group["name"].strip().lower()):
                return group
        raise ToolError(
            "no group called %r. The groups here: %s"
            % (name, "、".join(g["name"] for g in groups.values())))
    if len(groups) == 1:
        return list(groups.values())[0]
    raise ToolError(
        "there is more than one group here (%s); say which one"
        % "、".join(g["name"] for g in groups.values()))


def resolve_member(group, name, rows):
    """The member of `group` a caller means by name."""
    wanted = (name or "").strip().lower()
    matches = []
    for member_id in group["members"]:
        info = rows.get(member_id)
        if not info:
            continue
        if info.get("deleted") or info.get("hidden"):
            continue  # archived or deleted: the host would not answer it either
        if wanted == member_id.lower() or wanted in handles(info["name"]):
            matches.append(info)
    if not matches:
        raise ToolError(
            "%r is not a member of %s. Its members: %s"
            % (name, group["name"],
               "、".join(rows[m]["name"] for m in group["members"] if m in rows)))
    if len(matches) > 1:
        raise ToolError(
            "%r is ambiguous in %s: %s. Use the full name."
            % (name, group["name"], "、".join(m["name"] for m in matches)))
    return matches[0]


def mention_handle(info, group, rows):
    """The handle to use for `info`, and who else that handle may wake.

    The host counts `@handle` as a mention when the handle is not followed by
    an ASCII letter, digit or `_` - so a display name whose first word is
    another member's handle wakes both.  The tool says so instead of quietly
    waking the wrong bot.
    """
    others = [rows[m]["name"] for m in group["members"]
              if m in rows and m != info["id"]
              and not rows[m].get("deleted") and not rows[m].get("hidden")]
    first = (info["name"].split() or [info["name"]])[0]
    collides = [name for name in others if first.lower() in handles(name)]
    if not collides:
        return first, []
    return info["name"], collides


def brief_handles(target, group, rows):
    """The names the target can be named by, in the order they are tried.

    The host reads a mention as the whole name, the name without spaces and
    the first word - so those are the handles.  The first word comes
    first: it is the one the boss writes, and the one the live brief has
    used since 2026-11-27.

    The list is not a promise that the first one works: a name whose first
    word is another member's handle wakes both, so the caller tries them
    one by one and keeps the one that wakes the target alone.
    """
    name = target.get("name") or ""
    first = name.split()
    ordered = []
    for handle in ([first[0]] if first else []) + handles(name):
        if handle and handle not in ordered:
            ordered.append(handle)
    return ordered


def recent_posts(group_id):
    """The group's recent user entries: (created_at, clientNonce, text).

    The marker filter is the caller's job - this is the raw newest-40 list.
    """
    posts = []
    try:
        db = sqlite3.connect("file:%s?mode=ro" % DB_PATH, uri=True)
    except sqlite3.Error as error:
        raise ToolError("the group transcript is unreadable: %s" % error)
    try:
        rows = list(db.execute(
            "select created_at, data from entries where bot_id=? and kind='user' order by seq desc limit 40",
            (group_id,)))
    except sqlite3.Error as error:
        raise ToolError("the group transcript is unreadable: %s" % error)
    finally:
        db.close()
    for created_at, data in rows:
        try:
            entry = json.loads(data) or {}
            if not isinstance(entry, dict):
                continue
            posts.append((int(created_at or 0), entry.get("clientNonce") or "",
                          (entry.get("text") or "").strip()))
        except (TypeError, ValueError):
            continue
    return posts


# --- the room post budget ----------------------------------------------------


def now_ms():
    """The clock the budget counts in."""
    return room.now_ms()


def relay_sender(text):
    """The bot a relayed post came from: [outreach · <who>] (or the legacy
    【<who> 转达】, which old transcript rows still carry), or None."""
    return room.relay_sender(text)


def room_posts(group_id, rows, limit=200):
    """The room's recent posts, oldest first."""
    return room.room_posts(group_id, rows, limit, DB_PATH, handles)


def same_sender(one, other):
    """Whether two posts are from the same bot: the id first, the name second."""
    return room.same_sender(one, other)


def decide_room_post(room_state, attempt):
    """Whether a bot may post into a room, and why not."""
    return room.decide_room_post(room_state, attempt)


def room_breaker(group_id):
    """When this room's breaker was tripped, if it was."""
    return room.room_breaker(group_id, BUDGET_PATH, read_json)


def trip_breaker(group_id, now):
    """Close this room's door for a while."""
    return room.trip_breaker(group_id, now, BUDGET_PATH, budget_lock,
                             read_json, write_json)


def read_rooms():
    """The room budgets, as they are on disk."""
    return room.read_rooms(BUDGET_PATH, read_json)


def write_rooms(rooms):
    """Write the room budgets back."""
    return room.write_rooms(rooms, BUDGET_PATH, write_json)


# The lock that keeps one target from taking two jobs at once is held
# across the whole dispatch: the check for a live job, the send to the
# host, and the filing of the job.  So it has to outlast the send, and
# the send has to be shorter than the lock - otherwise the lock would time
# out while the send is still running.  The worst case is the send
# (SEND_TIMEOUT) plus the job file's own lock (30 s), and that is still
# inside TARGET_LOCK_TIMEOUT.
TARGET_LOCK_TIMEOUT = 60.0
SEND_TIMEOUT = 20


def file_lock(path, timeout=30.0):
    """Hold a state file while it is read and written."""
    return state.file_lock(path, timeout, STATE_DIR, PENDING_DIR)


def lock_path_is_current(handle, lock_path):
    """Whether the file at `lock_path` is the very inode `handle` holds."""
    return state.lock_path_is_current(handle, lock_path)


def budget_lock():
    """Hold the budget file while it is read and written."""
    return state.budget_lock(BUDGET_PATH, file_lock)


def target_lock(target_id):
    """The lock that keeps one target from taking two jobs at once."""
    return state.target_lock(target_id, PENDING_DIR, file_lock,
                             TARGET_LOCK_TIMEOUT)


# The two lock handles live in the state module; they are re-exported here
# because they are part of this server's surface.
_FileLock = state._FileLock
_LockFile = state._LockFile


def room_log(group_id):
    """The posts this tool made into that room, oldest first."""
    return room.room_log(group_id, BUDGET_PATH, read_json)


def log_room_post(group_id, post):
    """Remember a post this tool made."""
    return room.log_room_post(group_id, post, BUDGET_PATH, budget_lock,
                              read_json, write_json)


def count_room_event(group_id, kind):
    """Count one brief event in the room's counters."""
    return room.count_room_event(group_id, kind, BUDGET_PATH, budget_lock,
                                 read_json, write_json)


def merge_posts(transcript, logged):
    """The transcript plus the posts this tool made, one post each."""
    return room.merge_posts(transcript, logged)


def brief_quota(group_id, human_at, seed=0):
    """Take one brief's slot in that room; the count before it."""
    return room.brief_reserve(group_id, human_at, seed, BUDGET_PATH,
                               budget_lock, read_json, write_json)


def brief_release(group_id):
    """Give a reserved brief slot back: the brief did not go out."""
    return room.brief_release(group_id, BUDGET_PATH, budget_lock,
                               read_json, write_json)


def human_posted_at(posts):
    """When the human last spoke in that room, in ms."""
    return room.human_posted_at(posts)


def resolve_bot(name):
    """The bot a caller means by `name` (a name, a short name, or an id)."""
    wanted = (name or "").strip().lower()
    if not wanted:
        raise ToolError("`to` is required: which bot should land the work")
    rows = roster()
    if wanted in rows:
        target = rows[wanted]
        if target["kind"] == "group":
            raise ToolError("%s is a group, not a bot" % target["name"])
        if target["deleted"] or target["hidden"]:
            raise ToolError("%s is hidden or deleted, so it cannot be reached" % target["name"])
        return target
    matches = []
    for bot_id, info in rows.items():
        if info["kind"] == "group" or info["deleted"] or info["hidden"]:
            continue
        if wanted in handles(info["name"]):
            matches.append(info)
    if not matches:
        raise ToolError(
            "no bot is called %r. Use list_reach_targets to see the bot IDs." % name)
    if len(matches) > 1:
        raise ToolError(
            "%r is ambiguous: it matches %s. Use the bot ID from list_reach_targets "
            "(not a name): %s."
            % (name, ", ".join(m["name"] for m in matches),
               ", ".join(m["id"] for m in matches)))
    return matches[0]


# --- the tools ---------------------------------------------------------------

# Lane A - reach a bot.
REACH_DESCRIPTION = (
    "路一 · 找人干活：把一件工作派给另一个机器人，让它用自己的后台 thread（Claude Code）落地。"
    "群聊回合里不能直接 add_task（只有在自己的私聊里才可以），所以由这个工具"
    "把工作单投递到对方自己的私聊；对方在那个回合里就能派自己的后台 thread。"
    "结果会自动回到你这个私聊（带【outreach 回流】标记，会把你叫醒），不用轮询。"
    "这个服务器**只**靠自己的工作目录认出你是谁（`from` 只是抬头，不作数）。\n"
    "调用前必须先调 `list_reach_targets` 看 botlist，并把返回的 **bot ID (UUID)** 填进 `to`；"
    "不要用名字或简称。\n"
    "默认只要一个非空的 `body`（要转给对方的内容）；兼容旧调用方时也接受"
    "goal / context / acceptance 三段。是否开启严格三段校验由策略文件里的"
    "`strict_workorder` 决定（默认 false）。"
)

REACH_SCHEMA = {
    "type": "object",
    "properties": {
        "to": {
            "type": "string",
            "description": "接活机器人的 bot ID (UUID)，必须先调 list_reach_targets 从 botlist 取；不要填名字或简称。",
        },
        "title": {
            "type": "string",
            "description": "一句话标题。",
        },
        "body": {
            "type": "string",
            "description": "默认工作单正文：要转给对方的内容（非空）。"
                           "策略 strict_workorder=true 时改用下面的三段。",
        },
        "goal": {
            "type": "string",
            "description": "可选（legacy / strict 模式）：这次要对方做成什么。",
        },
        "context": {
            "type": "string",
            "description": "可选（legacy / strict 模式）：已经定下来的结论、边界、限制。",
        },
        "acceptance": {
            "type": "string",
            "description": "可选（legacy / strict 模式）：怎么算做完、交付什么、怎么回报。",
        },
        "from": {
            "type": "string",
            "description": "你的名字，写在投递抬头里，例如 \"Bob\"。"
                           "只当抬头看：认人只认这个服务器的工作目录，写在这里的名字不作数。",
        },
        "note": {
            "type": "string",
            "description": "可选：补充说明、截止时间、需要注意的地方。",
        },
    },
    "required": ["to", "title"],
}

REACH_SELF_DESCRIPTION = (
    "路一 · 自己给自己派活：把工作单投进**你自己的私聊**，让宿主在你自己的私聊回合里"
    "起后台 thread。\n"
    "为什么需要它：群聊回合里不能 add_task（宿主只在**自己的私聊**里放行），"
    "所以在群里被 @ 的 bot 自己起不了 thread。往你自己的私聊投一份工作单，"
    "宿主会把它排队到你群里这一轮结束之后，那时你的私聊回合起来，add_task 就放行了。"
    "（这条链路 2026-11-26 在线量过：条目先 queued，群里那一轮结束后变 sent，"
    "私聊回合里 thread 起来了。）\n"
    "三道护栏：同一时间只接一份自派活；两次自派之间至少隔 60 秒；"
    "【自派】turn 里不能再自派（那是自己问自己）。\n"
    "结论回到**你自己的私聊**（带【outreach 回流】标记）。要不要进群说明，"
    "由你在群里自己决定 —— 这个工具不替你往群里发。\n"
    "默认只要一个非空的 `body`（要转给自己后台任务的内容）；兼容旧调用方时也接受"
    "goal / context / acceptance 三段。是否开启严格三段校验由策略文件里的"
    "`strict_workorder` 决定（默认 false）。"
)

REACH_SELF_SCHEMA = {
    "type": "object",
    "properties": {
        "title": {
            "type": "string",
            "description": "一句话标题。",
        },
        "body": {
            "type": "string",
            "description": "默认工作单正文：要交给后台任务的内容（非空）。"
                           "策略 strict_workorder=true 时改用下面的三段。",
        },
        "goal": {
            "type": "string",
            "description": "可选（legacy / strict 模式）：这次要自己做成什么。",
        },
        "context": {
            "type": "string",
            "description": "可选（legacy / strict 模式）：已经定下来的结论、边界、限制。",
        },
        "acceptance": {
            "type": "string",
            "description": "可选（legacy / strict 模式）：怎么算做完、交付什么、怎么回报。",
        },
        "note": {
            "type": "string",
            "description": "可选：补充说明、截止时间、需要注意的地方。",
        },
    },
    "required": ["title"],
}

STATUS_DESCRIPTION = (
    "路一 · 找人干活：取回你派过活的那个机器人的结果：它在自己私聊里的最新回复、"
    "它的后台任务状态，以及那份活有没有已经自动回传给你。"
    "结果本来就会自己回来（【outreach 回流】）；这个工具是紧急时自己去取的那条路，"
    "取到了就把自动回传撤掉，免得再叫醒你一次。"
    "撤掉的只是你自己派的那一份：认不出你是谁，就一份都不撤（那可能不是你派的活）。"
    "对方刚接活时给 waitSeconds，就能等它的后台 thread 跑完、"
    "并把等待期间才发回它私聊的报告一起带回来；"
    "这个等待等的是结果，不是一句「收到」——所以它不会提前结束。"
)

SPEAK_DESCRIPTION = (
    "路二 · 进群说话：私聊里的 bot 用它把话投进群聊、唤醒某个成员，"
    "那个成员会在群里用自己的话回答（它正在别的窗口忙也行，宿主会排队，"
    "并在群里写明「它会忙完后在这里回答」）。"
    "投递的这一行在群里显示为用户消息（带 [outreach · 你的名字] 标记）并标记为 pasted；"
    "bot 自己的话是它在群里的那条回复。"
    "群里有一道预算：刷屏、成环（a→b→c→a）和没人回话的投递都会被拦下来，"
    "被拦下时按它给的说法做（不要重试）。"
    "群里不能 @ 所有人：必须点名一个成员（to），消息里也不能写 @all / @everyone。"
    "注意：群聊回合里不要用这个工具 —— 你本来就能在群里 @ 人。"
)

SPEAK_SCHEMA = {
    "type": "object",
    "properties": {
        "message": {
            "type": "string",
            "description": "要让群里听到的内容：写清楚要谁做什么（最多 4000 字）。",
        },
        "to": {
            "type": "string",
            "description": "要唤醒的成员（必须在这个群里），例如 \"Alice\"。"
                           "**必填**：群里不能 @ 所有人，不点名就等于叫醒整个群。",
        },
        "group": {
            "type": "string",
            "description": "群名；这台机器只有一个群时可以省略。",
        },
        "from": {
            "type": "string",
            "description": "你的名字，写在 [outreach · 你的名字] 标记里。这个服务器靠工作目录认人，"
                           "这里的名字只是抬头，不作数。",
        },
        "waitSeconds": {
            "type": "integer",
            "description": "可选：等群里的回复（0-300，默认 0）。要等就必须点名 to："
                           "等自己会死锁，工具会拒绝。",
        },
        "raw": {
            "type": "boolean",
            "description": "可选：去掉 [outreach · …] 标记（同时也不做冷却检查）。",
        },
        "cooldownSeconds": {
            "type": "integer",
            "description": "可选：同一个投递者的冷却时间（默认 60 秒，0 关闭），防止往群里刷屏。",
        },
    },
    "required": ["message", "to"],
}

STATUS_SCHEMA = {
    "type": "object",
    "properties": {
        "to": {
            "type": "string",
            "description": "那个机器人的 bot ID (UUID)，先从 list_reach_targets 的 botlist 取；不要填名字。",
        },
        "since": {
            "type": "integer",
            "description": "可选：只取这个序号之后的回复（reach 返回的 seq）。",
        },
        "waitSeconds": {
            "type": "integer",
            "description": "可选：等它的后台 thread 跑完再返回（0-300 秒，默认 0 不等）。"
                           "对方刚接活时用这个，才能在一个回合里把结果带回来。",
        },
        "from": {
            "type": "string",
            "description": "你的名字。只当抬头看：认人只认工作目录，写在这里的名字不作数。",
        },
    },
    "required": ["to"],
}

CLOSE_DESCRIPTION = (
    "路一 · 显式关单：时间不再自动结案（只有末行带 [OUTREACH_DONE:<id>] 的回复才结案），"
    "所以对方忘写标记、或者彻底挂死的时候，由**派活的人**用这个工具把这份活关掉"
    "（state=aborted），释放「一个 bot 同时只接一份活」的锁，回流和超时提醒一并停掉。"
    "只关你自己派的活；关单是决定不是删除 —— 工单文件保留，写明是谁在什么时候为什么关的。"
    "关单之前可以考虑让它补一条末行带标记的短回复（多晚都算数）。"
)

CLOSE_SCHEMA = {
    "type": "object",
    "properties": {
        "to": {
            "type": "string",
            "description": "接活机器人的 bot ID (UUID)，从 list_reach_targets 的 botlist 取 —— 关的是**你自己**派给 TA 的活。",
        },
        "id": {
            "type": "string",
            "description": "可选：要关的工单号（JOB_ID / 短号都行）。不写就关进行中的那一单；"
                           "匹配到多份时工具会列出来让你指明。",
        },
        "note": {
            "type": "string",
            "description": "可选：关单原因（会留在工单文件里）。",
        },
    },
    "required": ["to"],
}

TOOLS = [
    {
        "name": "reach",
        "description": REACH_DESCRIPTION,
        "inputSchema": REACH_SCHEMA,
    },
    {
        "name": "reach_self",
        "description": REACH_SELF_DESCRIPTION,
        "inputSchema": REACH_SELF_SCHEMA,
    },
    {
        "name": "reach_status",
        "description": STATUS_DESCRIPTION,
        "inputSchema": STATUS_SCHEMA,
    },
    {
        "name": "reach_close",
        "description": CLOSE_DESCRIPTION,
        "inputSchema": CLOSE_SCHEMA,
    },
    {
        "name": "speak_in_group",
        "description": SPEAK_DESCRIPTION,
        "inputSchema": SPEAK_SCHEMA,
    },
    {
        "name": "list_reach_targets",
        "description": "两条路的名录（botlist）。路一 · 能接活的机器人（名字、bot ID、后端、所属群组）："
                       "每次调用 reach / reach_status / reach_close 前必须先查这里，"
                       "并把返回的 bot ID (UUID) 填进 to，不要用名字。"
                       "路二 · 可以发话的群（群名、成员）：想在群里说话前先查这里。",
        "inputSchema": {"type": "object", "properties": {}},
    },
]


# The work order's rules live in their own module; these are the same
# functions, reached through this server.
strip_invisible = workorder.strip_invisible
is_placeholder = workorder.is_placeholder
work_order_body = workorder.work_order_body
work_order_length = workorder.work_order_length
work_order_has_word = workorder.work_order_has_word
work_order_normal = workorder.work_order_normal
compose_work_order = workorder.compose_work_order
cut_for_echo = workorder.cut_for_echo
validate_work_order = workorder.validate_work_order
build_payload = workorder.build_payload
job_marker = workorder.job_marker


def last_content_line(text):
    """The last line of a reply that says something.

    Only that line is looked at: the marker protocol says the marker is on
    the LAST line of the result, so a marker quoted in the body is a
    mention, not a claim.  A line that only opens or closes a code fence is
    skipped, so a result that ends with a fenced block still counts.
    """
    for line in reversed((text or "").splitlines()):
        stripped = line.strip()
        if not stripped:
            continue
        if FENCE_RE.match(stripped):
            continue
        return stripped
    return ""


def clean_last_line(text):
    """The last line of a reply, without its decoration and without its end.

    The decoration a reply puts around its marker (backticks, asterisks,
    quotes) and the punctuation its sentence ends with are removed, so
    "**[OUTREACH_DONE:1a2b3c4d]**。" still ends with the marker.  The
    marker's own "]" is never removed: it is part of the marker.
    """
    line = last_content_line(text).strip(DECORATION + " \t\r\n")
    line = line.rstrip(TRAILING_PUNCTUATION)
    return line.strip(DECORATION + " \t\r\n")


def has_marker(text, short_id):
    """Whether this reply ends with THAT job's completion marker.

    Exact: the marker of another job does not count, so two jobs for the
    same bot are told apart by the marker and not by the order in which
    they were filed.  The marker is read through the same parser as
    `reply_marker`, so it is found when it is wrapped in backticks or
    followed by a full stop, and it is not found when it is quoted in the
    body of the reply.
    """
    marker = job_marker(short_id)
    if not marker:
        return False
    return clean_last_line(text).endswith(marker)


def order_marker(order):
    """The marker of a filed job, or "" for a job filed before the protocol."""
    if not isinstance(order, dict):
        return ""
    short_id = order.get("shortId") or ""
    if not short_id:
        return ""
    return job_marker(short_id)


def reply_marker(text):
    """The job id a reply claims to complete, or "" if it carries none.

    The claim is the marker at the END of the last line, read through the
    same parser as `has_marker`: a marker quoted in the body, or on an
    earlier line, is a mention of another job and not a claim - so a reply
    that talks about an older job does not take that job's marker away
    from this one.
    """
    match = MARKER_TAIL_RE.search(clean_last_line(text))
    return match.group(1) if match else ""


work_order_id = workorder.work_order_id


# --- which lane a dispatch came from ------------------------------------------
#
# A job dispatched IN a group must, when it is done, go back into THAT
# group.  The host writes every tool call into its database, so the lane
# the call happened in can be read from there: `bot_id` is the lane the
# call happened in, and `data.author` is the bot that called.
#
# The rule is fail-closed: anything that cannot be told apart is PRIVATE.
# A private dispatch that inherits a group's origin would put a bot's work
# into a group it was never dispatched in, and a group that inherits a
# private dispatch would hear about work nobody asked it about.

# How many tool rows are read.  The window has to be wide enough for a busy
# room and narrow enough to stay cheap.
ORIGIN_ROW_LIMIT = 200
# The statuses a call that is still running has.  The host writes the row
# of a tool call BEFORE the tool body runs and finishes it after, so while
# this server is running the row of THIS call is the pending one.
ORIGIN_LIVE_STATUS = ("pending", "in_progress")
# The name this server is registered under.  The host names a server's
# tools `<server>_<tool>`, so the title of OUR call always carries it - and
# the title of another server's tool does not, even when that tool ends in
# the same word.
ORIGIN_NAMESPACE = "codync_outreach"
# How old the row of THIS call may be.  The host writes it just before the
# body runs: measured over 267 live outreach calls on the VPS, the work
# order that followed the row was posted 30 ms to 420 ms later (the
# outliers are calls that were refused and posted nothing).  So a row that
# is a minute old is not this call - it is a row the host never finished,
# from a call that died, and it must never stand in for this one: a
# private dispatch would inherit the dead call's group.
ORIGIN_MAX_AGE_MS = 60_000


def tool_title_matches(title, tool):
    """Whether a tool title names THIS tool.

    The host renames an MCP server's tools so they cannot clash with
    another server's: the same `reach` shows up as `reach`,
    `app-codync_outreach_reach` or `mcp__codync_outreach__reach`.  So the
    title is matched by SUFFIX - and the character before the match has to
    be a separator, or `xreach` (another tool) would read as `reach`.

    The title also has to carry THIS server's name.  A tool of another
    server that happens to end in `reach` is another server's call, and
    its lane is not our lane.
    """
    if not title or not tool:
        return False
    if not title.endswith(tool):
        return False
    if ORIGIN_NAMESPACE not in title:
        return False
    if len(title) == len(tool):
        return True
    before = title[len(title) - len(tool) - 1]
    # The character before the match has to be a separator, not part of a
    # longer word: `xreach` is another tool, not `reach`.  An underscore IS
    # a separator - the host names a server's tools
    # `<server>_<tool>`, so `codync_outreach_reach` and
    # `mcp__codync_outreach__reach` are this tool.
    return not (before.isascii() and before.isalnum())


def origin_rows(tool_name, caller_id, db_path=None, limit=ORIGIN_ROW_LIMIT):
    """This caller's running calls of this tool:
    [(seq, bot_id, turn, at, entry)].

    These are the rows that could be this call: the rows of this bot that
    are still running and whose title names THIS tool.  There is no way
    to tell them apart by anything else - the host gives the tool no
    handle of its own - so the caller needs exactly one, and it needs it
    to be young.

    The row's TURN is carried along: the host writes the turn when it
    inserts the row of a call (upstream: `self.add(EntryKind::Tool, turn,
    data)`), so the row says which RESPONSE the call belongs to - and that
    is what tells us which message started it.

    None when the database cannot be read: the caller then treats the
    dispatch as private, which is the safe answer.  A locked database is
    read once more after a moment - a locked database is a transient
    error - but the read is never polled for: every millisecond of waiting
    is a millisecond in which the other lane's row can overtake ours.
    """
    path = db_path if db_path is not None else DB_PATH
    for attempt in range(2):
        rows = _tool_rows(path, limit, caller_id)
        if rows is None:
            if attempt == 0:
                time.sleep(0.1)
                continue
            return None
        now = now_ms()
        matched = []
        for seq, bot_id, turn, created_at, data in rows:
            try:
                entry = json.loads(data) or {}
            except (TypeError, ValueError):
                continue
            if not isinstance(entry, dict):
                continue
            if (entry.get("status") or "") not in ORIGIN_LIVE_STATUS:
                continue
            if (entry.get("author") or "") != caller_id:
                continue
            try:
                age = now - int(created_at or 0)
            except (TypeError, ValueError):
                continue
            if age > ORIGIN_MAX_AGE_MS or age < 0:
                # A running row that is a minute old is a row the host
                # never finished - a call that died.  It is not this call,
                # and it is not a candidate either: it must never stand in
                # for this one, and it must never hide this one either.
                continue
            if not tool_title_matches(entry.get("title") or "", tool_name):
                continue
            matched.append((seq, bot_id, turn, created_at, entry))
        return matched
    return None


def _tool_rows(db_path, limit, author=None):
    """The newest tool rows of the database:
    [(seq, bot_id, turn, created_at, data)].

    `author` narrows the rows to one caller.  The rows of the whole
    database are thousands, and the newest two hundred of them are gone in
    a busy room - then the caller's own row is not in the window any more
    and the dispatch silently loses its origin.  The narrow read uses the
    JSON1 extension; a database without it falls back to the wide window,
    and the filter is done in Python either way.
    """
    try:
        db = sqlite3.connect("file:%s?mode=ro" % db_path, uri=True)
    except sqlite3.Error:
        return None
    try:
        if author:
            try:
                return list(db.execute(
                    "select seq, bot_id, turn, created_at, data from entries "
                    "where kind='tool' and json_valid(data) "
                    "and json_extract(data,'$.author')=? "
                    "order by seq desc limit ?", (author, limit)))
            except sqlite3.Error:
                pass        # no JSON1 here: the wide window below
        return list(db.execute(
            "select seq, bot_id, turn, created_at, data from entries where kind='tool' "
            "order by seq desc limit ?", (limit,)))
    except sqlite3.Error:
        return None
    finally:
        db.close()


def origin_group(tool_name, caller_id):
    """The group a dispatch was made in, or None for a private dispatch.

    Exactly one candidate row means exactly one lane is running this call.
    Two of them mean two lanes are running at once, and there is no way to
    tell which one is ours - so the answer is private, because a private
    dispatch that inherits a group's origin would put a bot's work into a
    group it was never dispatched in.

    The candidate has to be THIS call and not an older one: the host
    writes the row of a call just before the body runs, so a running row
    that is a minute old is a row the host never finished - a call that
    died and left its row behind.  Such a row must never stand in for
    this call: a private dispatch would inherit the dead call's group.
    """
    try:
        rows = roster()
    except ToolError:
        return None
    matched = origin_rows(tool_name, caller_id)
    if not matched or len(matched) != 1:
        return None
    seq, bot_id, _turn, created_at, _entry = matched[0]
    try:
        age = now_ms() - int(created_at or 0)
    except (TypeError, ValueError):
        return None
    if age > ORIGIN_MAX_AGE_MS or age < 0:
        # Too old to be this call (or a clock that went backwards): this is
        # a row left behind by a call that died, not our own row.
        return None
    if not bot_id or bot_id == caller_id:
        return None      # the bot's own private lane
    info = rows.get(bot_id)
    if not info or info.get("kind") != "group":
        return None
    return {"id": bot_id, "name": info.get("name") or bot_id}


# --- the origin, recovered from the transcript -------------------------------
#
# The dispatch records the group when the lane could be told (see
# `origin_group`).  When it could not - two lanes running at once, the row
# too old, the transcript locked - the job file says nothing, and the
# dispatcher would never hear that there IS a group to close the loop in.
# The gap would be silent.
#
# The transcript still knows, and the chain is exact rather than a guess:
#
#   the work order of THIS job (it carries the job's own nonce) was posted
#   into the target's chat, and the tool row that wrote it was written a
#   moment earlier, in the lane the dispatch happened in.
#
# The rule is the dispatch's own rule: exactly ONE candidate, and it has to
# be a group lane.  Two candidates - including the caller's own private lane
# running at the same time - mean the answer is private, because a private
# dispatch that inherits a group's origin would put a bot's work into a
# group it was never dispatched in.


ORIGIN_RECOVER_WINDOW_MS = 120_000


def origin_group_of_job(order, db_path=None):
    """The group a job came from, recovered from the transcript.

    Returns (group, reason).  The group is None when the transcript cannot
    say - and the reason says why, so a gap is never silent:

      "recorded"    the job file already had it
      "recovered"   found it in the transcript
      "private"     this job was dispatched in a private chat
      "ambiguous"   two lanes at once: the answer is private
      "unreadable"  the transcript could not be read
    """
    if not isinstance(order, dict):
        return None, "unreadable"
    group_id = (order.get("originGroupId") or "").strip()
    if group_id:
        name = (order.get("originGroupName") or "").strip()
        return {"id": group_id, "name": name or group_id}, "recorded"
    nonce = (order.get("nonce") or "").strip()
    caller = (order.get("callerBotId") or "").strip()
    if not nonce or not caller:
        return None, "private"
    path = db_path if db_path is not None else DB_PATH
    try:
        db = sqlite3.connect("file:%s?mode=ro" % path, uri=True)
    except sqlite3.Error:
        return None, "unreadable"
    try:
        # The work order of THIS job, found by its nonce.
        try:
            posted = list(db.execute(
                "select seq, bot_id, created_at from entries "
                "where kind='user' and json_valid(data) "
                "and json_extract(data,'$.clientNonce')=? "
                "order by seq desc limit 1", (nonce,)))
        except sqlite3.Error:
            return None, "unreadable"
        if not posted:
            return None, "private"
        posted_at = int(posted[0][2] or 0)
        if not posted_at:
            return None, "unreadable"
        # The tool rows that could have written it: this caller's calls of
        # this tool, in the window before the work order went out.  The
        # caller's OWN lane counts as a candidate - that is the candidate
        # that made the dispatch ambiguous in the first place.
        try:
            rows = list(db.execute(
                "select seq, bot_id, turn, created_at, data from entries "
                "where kind='tool' and json_valid(data) "
                "and json_extract(data,'$.author')=? "
                "and created_at between ? and ? order by created_at",
                (caller, posted_at - ORIGIN_RECOVER_WINDOW_MS, posted_at)))
        except sqlite3.Error:
            return None, "unreadable"
    except sqlite3.Error:
        return None, "unreadable"
    finally:
        db.close()
    lanes = {}
    for _seq, bot_id, _turn, _at, data in rows:
        if not bot_id:
            continue
        try:
            entry = json.loads(data) or {}
        except (TypeError, ValueError):
            continue
        if not isinstance(entry, dict):
            continue
        if (entry.get("author") or "") != caller:
            continue
        if not tool_title_matches(entry.get("title") or "", "reach"):
            continue
        lanes[bot_id] = True
    if not lanes:
        return None, "private"
    if len(lanes) != 1:
        # Two lanes at once: the same answer the dispatch gave.
        return None, "ambiguous"
    lane = list(lanes.keys())[0]
    if lane == caller:
        return None, "private"     # the bot's own private lane
    try:
        bots = roster()
    except ToolError:
        return None, "unreadable"
    info = bots.get(lane)
    if not info or info.get("kind") != "group":
        return None, "private"
    return {"id": lane, "name": info.get("name") or lane}, "recovered"


def job_group(order, db_path=None):
    """The group a job came from, or None.  The reason is kept aside."""
    group, _reason = origin_group_of_job(order, db_path)
    return group


# --- the closing note ---------------------------------------------------------
#
# One job, one voice: the downstream does not post into the group, so the
# dispatcher has to close the loop - and the one moment it is sure to read
# is the moment the result comes back into its own chat.
#
# The note says three things: which group the job came from, that this bot
# is the one return voice for it, and HOW to close it (one path, not two).
#
# It is a hint, not a mechanism - the members' own words still decide what
# is said.  What the note removes is the AMBIGUITY about whether the group
# needs to hear back, which let results sit unanswered.


def dri_closing_mechanism(order):
    """The ONE path to close the loop, with the bot's own name / target ID.

    `to="自己"` is not a member of the group and the tool refuses it, so
    the note names the calling bot for speak_in_group; reach_status takes the
    target's bot ID (falling back to the legacy name only when an older
    order has no targetBotId).  The wording is neutral transport guidance; a
    deployment's `closing_hint_template` wraps it via `{mechanism}`.
    """
    name = (order.get("callerBotName") or "").strip() or "你自己"
    target = (order.get("targetBotId") or order.get("targetBotName") or "").strip() or "对方"
    return (
        "回群只有一条路：speak_in_group(to=\"%s\", waitSeconds=0, "
        "message=\"<一行触发语>\")，"
        "然后在群聊回合里用**自己的话**说明结果或回应群里的提问。"
        "触发语只写一句「活干完了」这类，**别把结论整段贴进去** —— 那不是你自己的话。"
        "群回合里要是看不到私聊里的结果细节，先 reach_status(to=\"%s\", waitSeconds=0) "
        "把它取回来再说明。"
        "这份活只回群一次：回过就不要再派、再发。" % (name, target)
    )


def dri_closing_note(order, group=None):
    """The closing hint for a delegated job that came from a group.

    Empty when the job does not need it:

    * a self-dispatch - the result is already in the bot's own chat, and
      the group already heard the brief;
    * a private dispatch - there is no group to close the loop in;
    * the second delivery of the same job - the hint was already given, and
      a second one would wake the dispatcher twice for one job.

    The note is the hint; WHETHER the job has a group is a separate
    question (`job_group`), because the second delivery of a group job
    still has to be told that the group is waiting.  The group is passed
    in when the caller already knows it: looking it up reads the
    transcript, and the delivery timer looks it up once per delivery.

    The wording comes from the policy's `closing_hint_template` (default:
    workorder.DEFAULT_CLOSING_HINT_TEMPLATE).  Supported placeholders:
    {group}, {name}, {target}, {mechanism}.
    """
    if not isinstance(order, dict):
        return ""
    if order.get("selfDispatch"):
        return ""
    if order.get("deliveredSeq"):
        return ""      # not the first delivery: the hint went out already
    if group is None:
        group = job_group(order)
    if not group:
        return ""
    group_name = group.get("name") or group.get("id") or ""
    caller_name = (order.get("callerBotName") or "").strip()
    target_name = (order.get("targetBotName") or "").strip()
    mechanism = dri_closing_mechanism(order)
    try:
        policy = group_policy(group.get("id") or "", group_name)
        template = policy.get("closing_hint_template")
    except Exception:
        template = None
    if not isinstance(template, str) or not template.strip():
        template = workorder.DEFAULT_CLOSING_HINT_TEMPLATE
    values = {"group": group_name, "name": caller_name,
              "target": target_name, "mechanism": mechanism}
    try:
        hint = template.format(**values)
    except (KeyError, IndexError, ValueError, AttributeError, TypeError):
        hint = workorder.DEFAULT_CLOSING_HINT_TEMPLATE.format(**values)
    return hint


# --- the anti-self-excitation lock ---------------------------------------------
#
# The system's brief is a QUESTION the room is asked, and the answer to it
# is the target's own words.  A dispatch made in the response a brief
# started is the loop: brief -> answer -> work -> brief -> answer -> ...
# and it never ends, because every answer looks like a fresh question.
#
# The lock is structural and not a prompt: it reads the transcript and
# finds out what started THIS very response.
#
# The rule is measured, not guessed.  A turn number belongs to a RESPONSE,
# not to a row (measured on the live group: 149 turn values hold more than
# one row, and rows per turn range from 1 to 2113), and the entry that
# started a response is the newest `user` entry of the lane whose turn is
# BELOW the response's turn.  That rule resolved 887 of 887 group-lane
# tool rows with no ambiguity at all.  The seq rule - "the newest user
# entry before this row" - is NOT the same thing: it disagrees on 1287 of
# 4081 rows, because a brief that lands in the middle of a running
# response is newer by seq but starts no response.  Using it would refuse
# legitimate work - the boss's own order, dispatched from the very turn
# the boss said it in.
#
# So the trigger is found by TURN.  The seq rule is NOT a fallback: a row
# whose turn is unknown has NO trigger, and the dispatch goes out.


def group_turn_trigger(bot_id, turn, seq, db_path=None):
    """The entry that started the response this call is in: (nonce, seq).

    The nonce is "" when the trigger cannot be told - and then nothing is
    proved, so nothing is refused.

    An unknown turn is not a reason to fall back to the seq rule.  The seq
    rule is the thing this whole function exists to avoid: a brief that
    lands in the middle of a running response is newer by seq and starts
    no response, so the seq rule would refuse the boss's own order (it
    disagrees with the turn rule on 1287 of 4081 live tool rows).  An
    unknown turn therefore means NO TRIGGER, and the dispatch goes out -
    the loop stays bounded by the brief quota, the one-live-job-per-target
    rule and the room's own budget.
    """
    path = db_path if db_path is not None else DB_PATH
    if turn is None:
        return "", 0
    try:
        db = sqlite3.connect("file:%s?mode=ro" % path, uri=True)
    except sqlite3.Error:
        return "", 0
    try:
        rows = list(db.execute(
            "select seq, turn, data from entries "
            "where bot_id=? and kind='user' and turn is not null and turn < ? "
            "order by turn desc, seq desc limit 5", (bot_id, int(turn))))
    except sqlite3.Error:
        return "", 0
    except (TypeError, ValueError):
        return "", 0
    finally:
        db.close()
    for useq, _uturn, data in rows:
        try:
            entry = json.loads(data) or {}
        except (TypeError, ValueError):
            continue
        if not isinstance(entry, dict):
            continue
        return entry.get("clientNonce") or "", int(useq or 0)
    return "", 0


def brief_started_this_turn(bot_id, turn, seq, db_path=None):
    """Whether the system's brief started the response this call is in."""
    nonce, _useq = group_turn_trigger(bot_id, turn, seq, db_path)
    return bool(nonce) and nonce.startswith(room.BRIEF_NONCE_PREFIX)


def refuse_brief_triggered_dispatch(tool_name, caller_id):
    """Refuse a dispatch that the system's brief started.

    The brief asks the target a question.  The answer is the target's own
    words - not a new piece of work, and not a new work order.  A
    dispatch made in the response a brief started is how the loop is made:
    brief -> answer -> work -> brief -> answer.

    It fails OPEN where it cannot tell: a transcript that cannot be read,
    a call that cannot be singled out, a lane that is not a room.  No
    proof, no refusal - a bot must not be locked out of its own work by a
    transcript that does not say what started it.  The loop stays bounded
    by the brief quota, the one-live-job-per-target rule and the room's
    own budget.
    """
    try:
        rows = roster()
    except ToolError:
        return
    matched = origin_rows(tool_name, caller_id)
    if not matched or len(matched) != 1:
        return          # which call is this? unknown: no proof, no refusal
    seq, bot_id, turn, _created_at, _entry = matched[0]
    if not bot_id or bot_id == caller_id:
        return          # the bot's own private lane
    info = rows.get(bot_id)
    if not info or info.get("kind") != "group":
        return          # not a room: a brief is only ever posted into a room
    if not brief_started_this_turn(bot_id, turn, seq):
        return
    raise ToolError(
        "这一轮是系统回群简报触发的，不是新的工作交办。\n"
        "简报是系统问的一句话，它的回答是你自己那几句话 —— 不是再派一件活出去。\n"
        "在简报这一轮里派活或者自派，绕回来就是：简报 → 回话 → 干活 → 简报 → ……\n"
        "要做的事：直接在群里说明结果。**不要重试这次派活** —— "
        "要接新活，等新的交办消息。\n"
        "（私聊里直接交代的活不受这条限制。）")


# --- the per-group policy -----------------------------------------------------
#
# The groups, the roster and the membership are NOT copied into this tool.
# They are read from the host every time they are needed - roster(),
# visible_groups(), origin_rows() - because a copy of a roster is a copy
# that goes stale, and a stale copy decides wrongly in both directions: it
# refuses work that should go through, and lets work through that should
# not.  The group of a dispatch is OBSERVED, not declared: it is the lane
# the call happened in.
#
# What IS per group is the POLICY: the few rules that are the group's own.
# It is data and not code, so one mechanism serves every group and the operator
# fills this file in once, at setup:
#
#     {
#       "defaults": {
#         "strict_workorder": false,
#         "brief_template": "[outreach] @{handle} 后台任务（{name}）已完成，..."
#       },
#       "groups": {
#         "<group id or name>": {
#           "briefing_mode": "dri",
#           "chief": "",
#           "allow_cross_group_reach": false,
#           "brief_quota_without_boss": 3,
#           "strict_workorder": false,
#           "brief_template": "...",
#           "closing_hint_template": "...",
#           "closing_nudge_template": "..."
#         }
#       }
#     }
#
# `defaults` is optional and applies to every group and to global/private
# calls; a per-group entry overrides it.  The older shape without
# `defaults` keeps working.  A file that cannot be read is the same as no
# file, and the defaults are the strict ones (cross-group reach denied, three
# briefs, strict_workorder off), so a broken policy cannot open a hole by
# accident.
POLICY_MODE = "dri"
POLICY_DEFAULTS = {
    "briefing_mode": POLICY_MODE,
    "chief": "",
    "allow_cross_group_reach": False,
    "brief_quota_without_boss": room.BRIEF_MAX,
    "strict_workorder": False,
    "brief_template": workorder.DEFAULT_BRIEF_TEMPLATE,
    "closing_hint_template": workorder.DEFAULT_CLOSING_HINT_TEMPLATE,
    "closing_nudge_template": workorder.DEFAULT_CLOSING_NUDGE_TEMPLATE,
}


def policy_path():
    """Where the per-group policy lives."""
    return os.path.join(STATE_DIR, "group_policy.json")


def load_group_policy():
    """The policy file as it is on disk.  Never raises.

    A file that exists but cannot be read is reported as broken: the
    defaults are then used (the strict ones), and the fact that the file
    is broken is said out loud - a policy nobody can read is not a policy.
    """
    path = policy_path()
    if not os.path.isfile(path):
        return {}
    raw = read_json(path, None)
    if not isinstance(raw, dict):
        return {"__broken__": True}
    return raw


def group_policy(group_id, group_name=""):
    """The policy for one group, or the global defaults when group_id is empty.

    Layers, lowest first: built-in POLICY_DEFAULTS, file-level `defaults`
    (also accepted as top-level keys for convenience), then the matching
    per-group entry.  The group is named by its id or by its name: the
    operator should not have to look an id up to write a rule down.
    """
    raw = load_group_policy()
    broken = bool(raw.get("__broken__")) if isinstance(raw, dict) else False
    policy = dict(POLICY_DEFAULTS)
    if isinstance(raw, dict) and isinstance(raw.get("defaults"), dict):
        for key in POLICY_DEFAULTS:
            if key in raw["defaults"]:
                policy[key] = raw["defaults"][key]
    if isinstance(raw, dict):
        for key in POLICY_DEFAULTS:
            if key in raw and key not in ("defaults", "groups"):
                policy[key] = raw[key]
    groups = raw.get("groups") if isinstance(raw, dict) else None
    entry = None
    if group_id and isinstance(groups, dict):
        entry = groups.get(group_id)
    if entry is None and isinstance(groups, dict):
        wanted = (group_name or "").strip().lower()
        for key, value in groups.items():
            if wanted and str(key).strip().lower() == wanted:
                entry = value
                break
    entry = entry if isinstance(entry, dict) else {}
    for key in POLICY_DEFAULTS:
        if key in entry:
            policy[key] = entry[key]
    try:
        quota = int(policy["brief_quota_without_boss"])
    except (TypeError, ValueError):
        quota = POLICY_DEFAULTS["brief_quota_without_boss"]
    policy["brief_quota_without_boss"] = max(0, quota)
    policy["allow_cross_group_reach"] = _policy_bool(policy["allow_cross_group_reach"])
    policy["strict_workorder"] = _policy_bool(policy["strict_workorder"])
    policy["briefing_mode"] = str(policy["briefing_mode"] or POLICY_MODE)
    policy["chief"] = str(policy["chief"] or "")
    policy["brief_template"] = _policy_template(
        policy["brief_template"], workorder.DEFAULT_BRIEF_TEMPLATE)
    policy["closing_hint_template"] = _policy_template(
        policy["closing_hint_template"], workorder.DEFAULT_CLOSING_HINT_TEMPLATE)
    policy["closing_nudge_template"] = _policy_template(
        policy["closing_nudge_template"], workorder.DEFAULT_CLOSING_NUDGE_TEMPLATE)
    policy["warnings"] = policy_warnings(policy, broken)
    return policy


def _policy_bool(value):
    if isinstance(value, str):
        return value.strip().lower() in ("1", "true", "yes", "on")
    return bool(value)


def _policy_template(value, fallback):
    if isinstance(value, str) and value.strip():
        return value
    return fallback


def strict_workorder_for(tool_name):
    """Whether the strict three-part work-order validation is on for this call.

    The policy of the call's origin group wins; a private/global call (or a
    call whose caller cannot be resolved yet) uses the global defaults.
    """
    origin = None
    try:
        rows = roster()
        caller = caller_bot(rows)
        if caller:
            origin = origin_group(tool_name, caller["id"])
    except Exception:
        origin = None
    try:
        if origin:
            policy = group_policy(origin.get("id") or "",
                                  origin.get("name") or "")
        else:
            policy = group_policy("", "")
        return bool(policy.get("strict_workorder"))
    except Exception:
        return bool(POLICY_DEFAULTS.get("strict_workorder"))


def policy_warnings(policy, broken=False):
    """What the policy asks for that this build does not do.

    A rule that is silently ignored is worse than no rule: the operator would
    believe the room behaves the way the file says, and it does not.  So
    the difference is said out loud, to the agent that has to live with it.
    """
    warnings = []
    if broken:
        warnings.append(
            "group_policy.json 读不出来（文件坏了或不是 JSON），这一轮按默认规则走："
            "默认简报模式、每个群最多 %d 条简报、不许往群外派。修好那个文件再改。"
            % POLICY_DEFAULTS["brief_quota_without_boss"])
    mode = policy.get("briefing_mode") or POLICY_MODE
    if mode != POLICY_MODE:
        warnings.append(
            "group_policy.json 里这个群的 briefing_mode 写的是 %r，这一版只实现了 %r"
            "（被点名的成员回话；委托结果由派活方决定是否回群说明），所以按 %r 走了；"
            "chief 模式（唯一出口）这一版还没有实现。"
            % (mode, POLICY_MODE, POLICY_MODE))
    if policy.get("chief") and mode == POLICY_MODE:
        warnings.append(
            "group_policy.json 里这个群写了 chief=%r，但 briefing_mode 是 %r，"
            "所以这个 chief 这一版还用不上。"
            % (policy["chief"], POLICY_MODE))
    return warnings


def refuse_cross_group_reach(origin, target, policy=None):
    """A dispatch made in a group may only reach that group's members.

    A group is a boundary.  The group of a dispatch is OBSERVED - it is
    the lane the call happened in - so the boundary needs no table and no
    copy of the roster: it is read live from the host.

    The door opens only where the policy file says so, and the default is
    closed: the exception is written down, the rule is not.  A dispatch
    with no group at all (a private chat, or a lane that could not be
    told apart from another lane's) is not a group dispatch, so this rule
    does not touch it.
    """
    if policy is None:
        policy = group_policy(origin.get("id"), origin.get("name") or "")
    if policy.get("allow_cross_group_reach"):
        return
    try:
        groups = visible_groups()
    except ToolError:
        return
    group = groups.get(origin.get("id"))
    if not group:
        return
    members = set(group.get("members") or [])
    if target["id"] in members:
        return
    raise ToolError(
        "%s 不在「%s」这个群里，而这一轮是在这个群里接到活的。\n"
        "群是边界：从群里接的活不往群外派 —— 那个 bot 不在这个群里，"
        "它看不到这个群的上下文，回来的话也没有人认领。\n"
        "要么派给群里的成员，要么让用户在私聊里交代（私聊不受这条限制）。\n"
        "（这个群里确实要往群外派，就在 group_policy.json 里给「%s」写 "
        "allow_cross_group_reach: true。）"
        % (target["name"], origin.get("name") or origin.get("id"),
           origin.get("name") or origin.get("id")))


# --- the brief back into the group --------------------------------------------
#
# A job dispatched in a group gets ONE short line back into that group when
# it is done: the line names the task and asks the target to say the
# conclusion in its own words.  A job dispatched only in a private chat
# stays private - no brief at all.
#
# The line carries NO result: the result is the target's to say, in the
# group, in its own words.  It names exactly one member - the target -
# because a line that names nobody wakes the WHOLE group (that is the
# `@所有人` the tool refuses everywhere else).


def mentions_handle(text, handle):
    """Whether the text mentions `@handle` the way the host reads it.

    The host wakes a member when the text holds `@<handle>` and the
    handle is not followed by an ASCII letter, digit or `_` - so `@alice`
    wakes Alice but `@Alina` does not.  A non-ASCII character after the
    handle is fine: that is the end of the word.
    """
    handle = (handle or "").strip().lower()
    if not handle:
        return False
    body = (text or "").lower()
    needle = "@" + handle
    start = 0
    while True:
        index = body.find(needle, start)
        if index < 0:
            return False
        after = body[index + len(needle):index + len(needle) + 1]
        if not after or not (after.isascii() and (after.isalnum() or after == "_")):
            return True
        start = index + 1


def woken_members(text, group, rows):
    """The members the host would wake for this text.

    The host wakes every member when nobody is named, so the brief has to
    name exactly one member: the target.
    """
    woken = set()
    for member_id in group.get("members") or []:
        info = rows.get(member_id)
        if not info or info.get("deleted") or info.get("hidden"):
            continue
        for handle in handles(info.get("name")):
            if mentions_handle(text, handle):
                woken.add(member_id)
                break
    return woken


def task_box(target_bot_id, db_path=None):
    """The target's task box: the tasks it is running.

    The host's own key/value row `work.<bot id>` holds the bot's task list.
    **[live, 2026-11-27]** The row is a JSON **LIST** of task objects - not
    a dict with a "tasks" key.  The first reading of it assumed the dict
    shape, and the unit test was written to that same wrong shape, so the
    whole suite was green while the live feature found no task at all.

    So both shapes are read: a list is the list, and a dict is taken from
    its "tasks" key.  A shape that is neither is no tasks - and no task id
    is better than a wrong one.
    """
    path = db_path if db_path is not None else DB_PATH
    try:
        db = sqlite3.connect("file:%s?mode=ro" % path, uri=True)
    except sqlite3.Error:
        return []
    try:
        row = db.execute("select v from kv where k=?",
                         ("work.%s" % target_bot_id,)).fetchone()
    except sqlite3.Error:
        return []
    finally:
        db.close()
    if not row:
        return []
    try:
        payload = json.loads(row[0])
    except (TypeError, ValueError):
        return []
    if isinstance(payload, dict):
        payload = payload.get("tasks") or []
    if not isinstance(payload, list):
        return []
    return [task for task in payload if isinstance(task, dict)]


def target_task_id(target_bot_id, short_id, db_path=None):
    """The id of the task this job became, or "" when it cannot be told.

    The target's task box is a row of the host's own key/value table:
    `work.<bot id>` holds the bot's task LIST (a JSON list of task objects).
    The task that carries this job's JOB_ID in its brief is the task this
    job became, and the completion marker in the result is the fallback.  A
    job that names no task (or names several) is named by its title
    instead: a wrong task id sends the bot to the wrong work.
    """
    if not short_id:
        return ""
    tasks = task_box(target_bot_id, db_path)
    if not tasks:
        return ""
    pattern = re.compile(r"JOB_ID:\s*" + re.escape(short_id) + r"(?![0-9A-Za-z])")
    matched = [task for task in tasks if pattern.search(task.get("brief") or "")]
    if len(matched) == 1:
        return str(matched[0].get("id") or "")
    if matched:
        return ""      # several: the job is named instead
    marker = "[OUTREACH_DONE:%s]" % short_id
    matched = [task for task in tasks if marker in (task.get("result") or "")]
    if len(matched) == 1:
        return str(matched[0].get("id") or "")
    return ""


def brief_nonce(order_id):
    """The nonce of one brief: the same brief twice is the same post."""
    return "%s%s" % (room.BRIEF_NONCE_PREFIX, order_id)


def post_room_line(group_id, line, nonce, now, policy):
    """Post one brief-shaped line into a room, through the room's budget.

    The one place a system line goes into a group: the budget (the brief
    cap, the breaker, the loop rules) is asked, a refused line gives its
    slot back, and a line the host already has (the same nonce posted
    before) counts as posted.  Returns (posted, why): `posted` is True when
    the line is in the room, `why` is the budget's own refusal text when it
    is not; a send failure raises, after giving the slot back - the caller
    decides whether that is fatal.

    `policy` is the group's own (the caller resolves it - it knows the
    group's name, and the per-group quota lives there).
    """
    attempt = {"id": "", "name": room.BRIEF_NAME, "text": line, "now": now,
               "nonce": nonce}
    try:
        posts = merge_posts(room_posts(group_id, roster()), room_log(group_id))
    except ToolError:
        return False, ""
    # The quota: how many briefs this room has had since the HUMAN's last
    # real message in it.  The human's message is the post with no sender.
    human_at = human_posted_at(posts)
    # On the first count of this room the briefs that already went out are
    # counted too, so an upgrade does not hand the room a fresh quota.
    seed = len([post for post in posts
                if room.is_brief(post) and post["at"] > human_at])
    try:
        briefs = brief_quota(group_id, human_at, seed)
    except Exception:
        briefs = 0
    budget = {"posts": posts, "trippedAt": room_breaker(group_id),
              "briefsSinceHuman": briefs,
              "briefQuota": policy["brief_quota_without_boss"]}
    try:
        allowed, _refusal, why = decide_room_post(budget, attempt)
    except ToolError:
        allowed, why = False, ""
    if not allowed:
        # The slot is given back: the line did not go out, so it must not
        # be counted against the room.
        try:
            brief_release(group_id)
        except Exception:
            pass
        # A refused line is counted: the room was asked and the answer did
        # not go out.
        try:
            count_room_event(group_id, "nearTrigger")
        except Exception:
            pass
        return False, why
    try:
        api("send", {
            "botId": group_id,
            "text": line,
            # The same line twice is the same post: the host returns the
            # entry it already has for a repeated nonce.
            "clientNonce": nonce,
            # Not the boss's words, and not the target's: it is the system
            # asking for a conclusion.
            "pasted": [line],
        })
    except ToolError:
        try:
            brief_release(group_id)
        except Exception:
            pass
        raise
    logged = log_room_post(group_id, {
        "id": "",
        "name": room.BRIEF_NAME,
        "text": line,
        "at": now,
        "nonce": nonce,
    })
    if not logged:
        # The post was already in the room's log: the line went out before
        # (the host keeps one entry per nonce).  The slot that was reserved
        # for it is given back - it was not a new post.
        try:
            brief_release(group_id)
        except Exception:
            pass
    return True, ""


def notify_brief_blocked(order, group, why):
    """Tell the caller that their brief did not go out, and why.

    A swallowed brief looked like a feature that never fired: the job said
    delivered, the room never heard the conclusion, and nobody knew why.
    The send repeats whenever the brief is retried, but the nonce is one
    per job, so the host keeps ONE entry for it - the first refusal's
    wording is the one that sticks.
    """
    caller_id = (order or {}).get("callerBotId")
    if not caller_id:
        return
    group_name = ((group or {}).get("name")
                  or (order or {}).get("originGroupId") or "源群")
    text = ("【outreach】你的群简报没有发出去（群「%s」）：%s\n"
            "可以直接在群里说明，或等下一次回群条件满足后再试。"
            % (group_name, (why or "被群里的发言预算拦下了").strip()))
    try:
        api("send", {"botId": caller_id, "text": text,
                     "clientNonce": "outreach-brief-blocked-%s"
                                    % (order or {}).get("id"),
                     "pasted": [text]})
    except ToolError:
        pass          # the notification must never break the bookkeeping


def maybe_brief(order, now=None):
    """The one short line back into the group the job came from.

    A job the bot dispatched to ITSELF gets one line back into that group
    when it is done: the line names the task and asks the target to say the
    conclusion in its own words.  A job dispatched to somebody ELSE gets no
    brief - its result goes back to the dispatcher in the dispatcher's own
    private chat, and the dispatcher decides whether to report it to the
    group, in the dispatcher's own voice.

    That is the difference between one voice and two for one job: a
    delegated job that also posted its own brief would produce two voices
    in the group for the same work.  A delegate that briefs the room over
    the dispatcher's head is a room with two throats.

    A job dispatched only in a private chat stays private - it gets no
    brief at all.

    The line is posted once: the nonce is the one-shot guard (the host
    returns the entry it already has for a repeated nonce), and
    `briefPostedAt` on the job is the second one.
    """
    if not isinstance(order, dict):
        return False
    group_id = order.get("originGroupId")
    if not group_id:
        return False           # a private job stays private
    if not order.get("selfDispatch"):
        # Only a job the bot gave ITSELF is reported by the bot that did
        # the work.  A job the bot gave to somebody else is reported by the
        # bot that dispatched it - otherwise the delegate reports over the
        # dispatcher's head, and the room hears the same work twice.
        return False
    if order.get("briefPostedAt"):
        return False           # it has been posted already
    order_id = order.get("id")
    if not order_id:
        return False
    if now is None:
        now = now_ms()
    try:
        groups = visible_groups()
    except ToolError:
        return False
    group = groups.get(group_id)
    if not group:
        return False
    policy = group_policy(group_id, group.get("name") or "")
    try:
        rows = roster()
    except ToolError:
        return False
    target_id = order.get("targetBotId")
    caller_id = order.get("callerBotId")
    members = set(group.get("members") or [])
    if target_id not in members or caller_id not in members:
        # The target or the caller is not in that group any more: the brief
        # would wake a group that is not waiting for it.
        return False
    target = rows.get(target_id)
    if not target:
        return False
    task_id = target_task_id(target_id, order.get("shortId") or "")
    # The handle has to wake the target and nobody else: a handle that
    # wakes another member is refused, and a line that names nobody wakes
    # the WHOLE group.  The names are tried in the order the host reads
    # them - the first word first, because that is the one the boss
    # writes - and the first one that wakes exactly the target is used.
    line = ""
    for handle in brief_handles(target, group, rows):
        candidate = workorder.compose_brief_line(
            handle, task_id, order.get("title") or "",
            template=policy.get("brief_template"))
        if not candidate.startswith("[outreach]"):
            candidate = "[outreach] " + candidate
        if len(candidate) > workorder.BRIEF_MAX_CHARS:
            candidate = candidate[:workorder.BRIEF_MAX_CHARS]
        if room.EVERYONE_MENTION.search(candidate):
            continue
        if woken_members(candidate, group, rows) == {target_id}:
            line = candidate
            break
    if not line:
        # No name of the target wakes the target alone: the brief is
        # refused - and it is counted, so that a brief that never goes out
        # is visible in the log instead of looking like a feature that
        # never fires.
        try:
            count_room_event(group_id, "refusedHandle")
        except Exception:
            pass
        notify_brief_blocked(order, group,
                             "在「%s」里找不到一个只唤醒 TA 一个人的名字"
                             % (group.get("name") or group_id))
        return False
    nonce = brief_nonce(order_id)
    posted, why = post_room_line(group_id, line, nonce, now, policy)
    if not posted:
        # The room's budget refused the brief.  The caller is told - a
        # swallowed brief must not look like a posted one.
        notify_brief_blocked(order, group, why)
        return False
    order["briefPostedAt"] = now
    return True


def dispatcher_spoke_in_group(order, since_ms):
    """Whether the dispatcher has spoken in the source group since `since_ms`.

    The read-only check behind the awaiting-close patrol: a dispatcher who
    already took the loop to the group must not be nagged.  The rule is the
    standing measurement's (the prove script's): an AGENT entry in the
    group lane whose author is the dispatcher and whose text says
    something - the system's own trigger lines are USER entries, so they
    cannot pass for the dispatcher's voice.

    An UNREADABLE transcript counts as spoken: the patrol fails open, and
    a reminder that never fires is quieter than one that nags a dispatcher
    who already reported.
    """
    group_id = (order.get("originGroupId") or "").strip()
    caller = (order.get("callerBotId") or "").strip()
    if not group_id or not caller:
        return True          # nothing to check: do not nag
    try:
        db = sqlite3.connect("file:%s?mode=ro" % DB_PATH, uri=True)
    except sqlite3.Error:
        return True
    try:
        rows = db.execute(
            "select data from entries "
            "where bot_id=? and kind='agent' and created_at>=? "
            "order by seq desc limit 200",
            (group_id, int(since_ms or 0)))
        for (data,) in rows:
            try:
                entry = json.loads(data) or {}
            except (TypeError, ValueError):
                continue
            if not isinstance(entry, dict):
                continue
            if (entry.get("author") or "") != caller:
                continue
            if ((entry.get("text") or "").strip()) in ("", "(pass)"):
                continue
            return True
    except (sqlite3.Error, TypeError, ValueError):
        return True
    finally:
        db.close()
    return False


def escalate_close(order, now=None):
    """One line in the source group: the dispatcher has not closed the loop.

    The group already holds the trigger line the delivery asked for; this
    is the escalation for the loop that is STILL open half an hour later.
    It is a brief-shaped post: it names exactly one member (the dispatcher),
    it goes through the same room budget as a brief, and it carries no
    conclusion - the dispatcher still says that in their own words.

    Wording comes from the policy's `closing_nudge_template` or the neutral
    default.  Supported placeholders: {handle}, {name} (title cut to 40),
    {title}, {group}, {elapsed_min}, {target}, {mechanism}.

    Returns True when the line went out (or was already out), False when it
    could not be posted - the caller logs which of the two happened.
    """
    group_id = (order.get("originGroupId") or "").strip()
    caller_id = (order.get("callerBotId") or "").strip()
    if not group_id or not caller_id:
        return False
    if now is None:
        now = now_ms()
    try:
        groups = visible_groups()
    except ToolError:
        return False
    group = groups.get(group_id)
    if not group:
        return False
    try:
        rows = roster()
    except ToolError:
        return False
    caller = rows.get(caller_id)
    if not caller or caller_id not in set(group.get("members") or []):
        return False         # the dispatcher is not in that group any more
    elapsed_min = max(1, int((now - (order.get("deliveredAt") or now)) / 60000))
    policy = group_policy(group_id, group.get("name") or "")
    template = policy.get("closing_nudge_template")
    if not isinstance(template, str) or not template.strip():
        template = workorder.DEFAULT_CLOSING_NUDGE_TEMPLATE
    title_text = order.get("title") or "那份活"
    values = {
        "name": title_text[:40],
        "title": title_text,
        "group": group.get("name") or group_id,
        "elapsed_min": elapsed_min,
        "target": caller.get("name") or "",
        "mechanism": dri_closing_mechanism(order),
    }
    line = ""
    for handle in brief_handles(caller, group, rows):
        vals = dict(values)
        vals["handle"] = handle
        try:
            candidate = template.format(**vals)
        except (KeyError, IndexError, ValueError, AttributeError, TypeError):
            vals["name"] = title_text[:40]
            candidate = workorder.DEFAULT_CLOSING_NUDGE_TEMPLATE.format(**vals)
        if not candidate.startswith("[outreach]"):
            candidate = "[outreach] " + candidate
        if len(candidate) > workorder.BRIEF_MAX_CHARS:
            candidate = candidate[:workorder.BRIEF_MAX_CHARS]
        if room.EVERYONE_MENTION.search(candidate):
            continue
        if woken_members(candidate, group, rows) == {caller_id}:
            line = candidate
            break
    if not line:
        # No name wakes the dispatcher alone: the line is refused, counted,
        # and the private reminder is all the loop gets - still better than
        # a line that wakes the whole room.
        try:
            count_room_event(group_id, "refusedHandle")
        except Exception:
            pass
        return False
    nonce = "outreach-close-nudge-%s" % order.get("id")
    try:
        posted, _why = post_room_line(group_id, line, nonce, now, policy)
    except ToolError:
        return False
    return posted


def dispatch_to(caller, target, title, goal, context, acceptance, note,
                self_dispatch=False, tool_name="reach", body=""):
    """Put one work order into the target's own chat, and file the job.

    The one place a work order goes out, so the rules are the same for a
    dispatch to another bot and for a self-dispatch: the same content digest,
    the same one-live-job-per-target rule, the same lock, the same job file.

    `tool_name` is the tool this dispatch came in through: it is what tells
    the origin detector which call in the host's transcript is THIS one.
    """
    source = caller["name"]
    # The job id is the digest of the work order's content - no timestamp in
    # it.  The same work order twice is therefore the same job: a retry
    # after a timeout cannot double-post, the host returns the entry it
    # already has for a repeated nonce, and the completion marker in the
    # work order is the same both times.
    digest = work_order_id(target["id"], source, title, goal, context,
                            acceptance, note, body=body)
    if not isinstance(digest, str) or not digest:
        raise ToolError(
            "refusing to dispatch: the generated work-order id is empty or invalid")
    nonce = "reach-%s" % digest
    job_id = digest[:24]
    short_id = digest[:8]
    if not re.fullmatch(r"[0-9a-f]{8}", short_id):
        raise ToolError(
            "refusing to dispatch: the generated shortId is not an 8-hex id (%r)"
            % (short_id,))
    payload = build_payload(source, title, goal, context, acceptance, note,
                            short_id, self_dispatch, body=body)

    # The same work order twice is the same post: the host returns the entry
    # it already has for a repeated nonce.  The job file says so too, so the
    # second call does not go out at all - and the first one's delivery
    # record is left alone.
    # The lane this dispatch happened in.  A job dispatched in a group gets
    # one short line back into that group when it is done; a dispatch made
    # in a private chat gets none - and so does a dispatch whose lane
    # cannot be told apart from another lane's.
    origin = origin_group(tool_name, caller["id"])

    # Group separation.  A group is a boundary: work that comes in through
    # its door does not walk out to somebody who is not on the other side
    # of it.  The policy file is the only thing that opens the door, and
    # the default is closed - the exception is written down, the rule is
    # not.
    policy = {}
    if origin:
        policy = group_policy(origin["id"], origin.get("name") or "")
        refuse_cross_group_reach(origin, target, policy)

    existing = read_json(order_path(job_id), None)
    if isinstance(existing, dict) and existing.get("id"):
        return (
            "这活已经派过了（seq=%s）：宿主认得同一份工作单，不会再发一遍，"
            "回传也还在原来那一份上（%s）。要重做同一件事，就换一份内容再派。"
            % (existing.get("sinceSeq"),
               "已经回传" if existing.get("state") == "delivered" else "还在等对方回话"))

    # One live job per target.  Two jobs for the same bot at the same time
    # cannot be told apart afterwards - the target runs them as background
    # threads and they finish in any order - so a late report would be taken
    # for the newer job's answer while the older job is never answered at
    # all.  The second one is refused here rather than queued.
    #
    # The check and the send are under one per-target lock.  Without it two
    # agents could both read "no live job", both send, and both file: two
    # jobs for one target, exactly the case the check exists to prevent.
    # The lock is per target, so two different targets never wait on each
    # other, and it is a real file lock, so it holds across processes (every
    # bot has its own server process).
    with target_lock(target["id"]):
        blocking = blocking_job(target["id"], read_orders(), now_ms())
        if blocking:
            raise ToolError(
                "%s 手上还有一份活没交完：「%s」（派出于 %s）。"
                "同一个 bot 同一时间只接一份活 —— 两份活的结果会分不清谁是谁的，"
                "晚回来的那份会被当成另一份的答案。"
                "等它回来再派；急的话先 reach_status(to=\"%s\") 看它到哪了。"
                % (target["name"], blocking.get("title"),
                   when_text(blocking.get("createdAt")), target["id"]))

        # The moment the work order goes out.  A reply that lands after this
        # is this job's answer; one that landed before it is not - which is
        # what keeps a repeated (identical) work order from picking up the
        # old answer again.  It is taken BEFORE the send, because the target
        # may answer while the call is still in flight.
        dispatched_at = now_ms()
        answer = api("send", {
            "botId": target["id"],
            "text": payload,
            "clientNonce": nonce,
            # No human typed this; it is a dispatch.  `pasted` keeps
            # the target's memory from taking it as the user's own words.
            "pasted": [payload],
        }, timeout=SEND_TIMEOUT)
        seq = (answer.get("entry") or {}).get("seq")
        try:
            seq = int(seq)
        except (TypeError, ValueError):
            seq = 0

        # The job is filed so the result comes back on its own: the delivery
        # timer watches the target and posts the report into the caller's own
        # chat, which wakes the caller.  Nobody has to poll.
        #
        # The work order has ALREADY gone out at this point, so the file is
        # written even if the job file's lock cannot be taken: a job that is
        # not filed is a result that never comes back.
        file_order_after_send({
            "id": job_id,
            "nonce": nonce,
            "shortId": short_id,
            "callerBotId": caller["id"],
            "callerBotName": caller["name"],
            "targetBotId": target["id"],
            "targetBotName": target["name"],
            # Where the job came from.  Empty for a private dispatch: only
            # a job that was dispatched IN a group goes back into it.
            "originGroupId": origin["id"] if origin else "",
            "originGroupName": origin["name"] if origin else "",
            "title": title,
            "sinceSeq": seq,
            "sinceAt": dispatched_at,
            "createdAt": dispatched_at,
            "state": "pending",
            "deliveredSeq": None,
            "deliveries": 0,
            "selfDispatch": bool(self_dispatch),
        })

    if self_dispatch:
        return (
            "已经把工作单投进你自己的私聊（seq=%s）。\n"
            "你群里这一轮还在跑，宿主会把它排在后面：等这一轮结束，你的私聊回合就起来，"
            "在那里 add_task 起后台 thread（只有在自己的私聊里才放行）。\n"
            "结论会回到这个私聊（带【outreach 回流】标记，会把你叫醒）。%s\n\n"
            "投递内容：\n%s"
            % (seq, policy_note(policy), payload))
    return (
        "已把工作单投递给 %s（%s），它的私聊 seq=%s。\n"
        "它会在自己的回合里派后台 thread，结果回到它的私聊。\n"
        "结果会自动回到你这个私聊（带【outreach 回流】标记，会把你叫醒），"
        "不用轮询；紧急时也可以 reach_status(to=\"%s\") 自己去取。%s\n\n"
        "投递内容：\n%s"
        % (target["name"], target["id"], seq, target["id"],
           policy_note(policy), payload))


def policy_note(policy):
    """What the policy file has to say about this dispatch, if anything.

    A rule that is silently ignored is worse than no rule, so a policy the
    tool cannot honour is said out loud in the answer the agent reads.
    """
    warnings = (policy or {}).get("warnings") or []
    if not warnings:
        return ""
    return "\n（注意：" + "；".join(warnings) + "）"


def tool_reach(args):
    """Give another bot a piece of work."""
    to = as_text(args.get("to")).strip()
    title = as_text(args.get("title")).strip()
    # The note is NOT cut here: the job id is the digest of the note as
    # it is, so a note that differs only past the cut point still makes
    # a different job.  The cut happens where the body is written (see
    # build_payload).
    note = as_text(args.get("note")).strip()
    if not title:
        raise ToolError("`title` is required")
    # The work order is checked before anything else: what is wrong with
    # the work order does not depend on who is calling or on who gets it,
    # so the caller gets the same answer every time.
    parts = validate_work_order(args, "reach",
                                strict=strict_workorder_for("reach"))

    target = resolve_bot(to)
    rows = roster()
    caller = caller_bot(rows)
    # The caller has to be known before anything is filed: the job file says
    # who the result comes back to, and the loop guards need the chain.  An
    # unknown caller used to slip past both of them (the guards live inside
    # `if caller:`), so the chain could close on itself.  Now it is refused
    # instead - with the one way out, spelled out.
    if not caller:
        raise ToolError(
            "这个服务器没认出你是谁，所以不敢替你派活：工作目录对不上（现在的工作目录是 %s）。"
            "唯一的修法是在这个 bot 自己的工作目录里跑这个服务器 —— 认人只认工作目录，"
            "调用里写的 from 只当抬头看，不作数。认不出人就没有回传地址，派出去的活会没有着落。"
            % (os.getcwd() or "(空)"))
    # The work order names the sender: the bot this server runs inside.  The
    # working directory names it and nothing else does.
    source = caller["name"]

    # A dispatch made in the response a brief started is the loop: brief ->
    # answer -> work -> brief -> answer.  The lock reads the transcript and
    # finds out what started THIS response.
    refuse_brief_triggered_dispatch("reach", caller["id"])

    # A bot may not dispatch to a bot that is already upstream of it: that is
    # the chain A -> B -> C -> A, and it never ends.  A one-node loop (A -> A)
    # is a closed loop too - unless the bot dispatches to ITSELF on purpose,
    # which is `reach_self`.
    if target["id"] == caller["id"]:
        raise ToolError(
            "这条派活链会闭成环：%s 不能把活派给自己 —— 自己派给自己，就是自己等自己。"
            "要人接活就派给链外的 bot，或者把结论自己说清楚。\n"
            "（要在自己的私聊里起后台 thread，用 reach_self：那是同一条路，"
            "只是工作单投进你自己的私聊。）" % caller["name"])
    chain = dispatch_chain(caller["id"], read_orders())
    if target["id"] in chain:
        raise ToolError(
            "这条派活链会闭成环：%s 已经在这条链的上游（%s → … → %s）。"
            "把活派回上游的 bot 只会让它绕回来。要么派给链外的人，"
            "要么把结论自己说清楚。"
            % (rows.get(target["id"], {}).get("name", target["name"]),
               rows.get(chain[0], {}).get("name", chain[0]), caller["name"]))

    return dispatch_to(caller, target, title, parts["goal"], parts["context"],
                        parts["acceptance"], note, tool_name="reach",
                        body=parts["body"])


def own_chat_entries(bot_id, since_seq):
    """The bot's own chat entries from `since_seq` on: [(seq, kind, turn, data)].

    Read from the database, read-only, and without a window: the history
    API's limit made the answer of the turn depend on how busy the chat
    was.  None when the transcript cannot be read.

    The turn is kept as it is: a NULL turn stays None (the round is
    unknown), and only a turn that is really there becomes a number.  A
    NULL turn and a turn 0 are not the same thing - one says "we do not
    know which round this is", the other says "this is the first round".
    """
    try:
        db = sqlite3.connect("file:%s?mode=ro" % DB_PATH, uri=True)
    except sqlite3.Error:
        return None
    try:
        rows = list(db.execute(
            "select seq, kind, turn, data from entries "
            "where bot_id=? and seq>=? order by seq", (bot_id, since_seq)))
    except sqlite3.Error:
        return None
    finally:
        db.close()
    entries = []
    for seq, kind, turn, data in rows:
        try:
            entry = json.loads(data) or {}
        except (TypeError, ValueError):
            entry = {}
        if not isinstance(entry, dict):
            entry = {}
        try:
            turn = int(turn) if turn is not None else None
        except (TypeError, ValueError):
            turn = None
        entries.append((int(seq), kind, turn, entry))
    return entries


def in_self_dispatch_turn(bot_id, orders):
    """Whether the turn this server runs in is one a self-dispatch started.

    The self-dispatch work order is a user entry in the bot's own chat, and
    that entry is what started the current turn.  The guard fires only when
    ALL of this holds:
      (a) there is a LIVE self-dispatch job for this bot: its state is
          "pending" and it has not waited longer than the stale limit -
          the same predicate the one-live-self-dispatch guard uses;
      (b) that job's work order entry - the user entry with seq ==
          sinceSeq in the bot's own chat - exists and its text starts with
          【自派】;
      (c) the turn that work order started has not answered yet: there is
          no agent entry with data.final == true IN THAT TURN (the work
          order's own turn, from the entries' turn column).  When that turn
          is NULL - the round is then unknown - any final answer after the
          work order counts: a bot must not be locked out of its own work
          by a transcript that does not say which round it is.

    The turn is the scope, and it has to be: "some agent entry after the
    work order" is not the same thing.  An unrelated turn answering would
    release the guard while the 【自派】 turn is still running - the loop
    would be unguarded - and a 【自派】 turn that never answers (it was
    interrupted) would hold the guard until the stale limit.

    The one exception is the NULL turn: when the work order's own entry
    does not say which round it is, the round cannot be told apart, and
    then any answer after the work order counts.  That is the loose side
    of the choice on purpose: a bot must not be locked out of its own
    work by a transcript that does not say which round it is.  On a
    transcript that does fill in the turn (a self-dispatch work order row
    with a turn number), the strict rule is the one that runs.

    The guard is released by any of these:
      (i) the turn's answer lands - an agent entry with final=true in that
          turn.  A final=false agent entry is a host notice
          ("Task dispatched to background thread"), not the answer, so it
          does NOT release the guard;
      (ii) the job leaves "pending" (delivered, aborted or expired) or the
          lock-release limit passes (JOB_STALE_SECONDS - four hours, the
          deadlock backstop only: it releases the guard, it closes nothing);
      (iii) a newer 【自派】 work order arrives in the chat - that one is
          the turn this guard is about.

    The transcript is read from the database, without a window.  The guard
    used to look only at the newest user entry in the bot's own chat, and
    since the delivery timer no longer posts a copy of a self-dispatch
    result into that chat, the work order stayed the newest user entry for
    good - so every later `reach_self` was refused, for ever.  If the
    transcript cannot be read the guard does NOT fire: a missing
    transcript must not lock a bot out of its own work.
    """
    now = now_ms()
    jobs = [order for order in orders
            if order.get("selfDispatch") and order.get("targetBotId") == bot_id
            and order.get("state") == "pending"
            and now - (order.get("createdAt") or 0) < JOB_STALE_SECONDS * 1000]
    if not jobs:
        return False
    for job in jobs:
        since = job.get("sinceSeq")
        if since is None:
            continue
        entries = own_chat_entries(bot_id, since)
        if entries is None:
            return False  # no transcript: fail open, do not lock the bot out
        work_order = None
        work_turn = None
        answered = False
        superseded = False
        for seq, kind, turn, data in entries:
            if kind == "user" and seq == since:
                work_order = data
                work_turn = turn
            elif kind == "user" and seq > since and \
                    (data.get("text") or "").startswith("【自派】"):
                # A NEWER self-dispatch work order.  That one is the turn
                # this guard is about, not this one: the guard follows the
                # newest work order, so this job does not hold it.
                superseded = True
            elif kind == "agent" and work_order is not None \
                    and data.get("final") is True \
                    and (work_turn is None or turn == work_turn):
                # The answer of the turn THIS work order started.  The turn
                # is the scope: an agent entry of some LATER turn answering
                # does not mean this work order's turn has answered, and
                # this work order's turn answering does not mean a later
                # turn has.  Without the scope the guard fires while the
                # 【自派】 turn is still running (an unrelated turn's answer
                # would release it) or it holds on after that turn is over.
                #
                # The turn of the work order may be NULL - the round is then
                # unknown.  Then any final answer counts (the old, lenient
                # rule): a bot must not be locked out of its own work by a
                # transcript that does not say which round it is.  When the
                # turn IS known, only an answer of exactly that turn counts
                # - an answer whose own turn is unknown cannot prove that it
                # belongs to that round.
                answered = True
        if work_order is None:
            continue
        if not (work_order.get("text") or "").startswith("【自派】"):
            continue
        if superseded:
            continue
        if answered:
            continue
        return True
    return False


def tool_reach_self(args):
    """Put a work order into this bot's OWN private chat.

    A bot that is in a group turn cannot start a background thread: the host
    admits `add_task` only in the bot's own chat.  But a message posted into
    the bot's own private chat while it is busy is QUEUED, and it runs later
    as a private-chat turn - and there `add_task` is admitted.  That is the
    way around, and it is measured, not guessed: the private-chat queue
    measurement (2026-11-26) showed the work order queued while the group
    turn was running, the entry turning `sent` when that turn ended, and the
    private-chat turn starting the thread.

    The guards: one live self-dispatch at a time, a cooldown between two of
    them, and no self-dispatch from a turn that a self-dispatch started
    (that is how self-asking becomes an endless loop).
    """
    title = as_text(args.get("title")).strip()
    # The note is NOT cut here: the job id is the digest of the note as
    # it is, so a note that differs only past the cut point still makes
    # a different job.  The cut happens where the body is written (see
    # build_payload).
    note = as_text(args.get("note")).strip()
    if not title:
        raise ToolError("`title` is required")
    # The same work order rules as `reach`, from the same function: what a
    # work order has to look like does not depend on who it is for.
    parts = validate_work_order(args, "reach_self",
                                strict=strict_workorder_for("reach_self"))

    rows = roster()
    caller = caller_bot(rows)
    if not caller:
        raise ToolError(
            "这个服务器没认出你是谁，所以不敢自派活：工作目录对不上（现在的工作目录是 %s）。"
            "唯一的修法是在这个 bot 自己的工作目录里跑这个服务器 —— 认人只认工作目录。"
            % (os.getcwd() or "(空)"))

    now = now_ms()
    orders = read_orders()
    # No self-dispatch out of a turn that a self-dispatch started: the
    # 【自派】 turn is the one the private-chat work order produced, and a
    # self-dispatch there would be the second round of the same loop.
    #
    # This one is checked FIRST, on purpose.  Its condition (a live
    # self-dispatch) is the same as the guard below, so when both apply
    # this is the one that says WHY: a bot that is still inside the
    # 【自派】 turn must be told it is a loop, not that it has "a job
    # running" - a bot that reads the second message as "wait and retry"
    # is exactly the loop this guard is there to stop.
    if in_self_dispatch_turn(caller["id"], orders):
        raise ToolError(
            "这一轮就是【自派】turn（它由你自己投进私聊的那份工作单起的）。"
            "自派的 turn 里不要再自派 —— 那就是自己问自己。结论写清楚就行。")
    # A self-dispatch made in the response a brief started is the same loop
    # in another shape: the brief asked a question, and the answer is the
    # target's own words, not another work order.
    refuse_brief_triggered_dispatch("reach_self", caller["id"])
    # One live self-dispatch at a time.  The same rule as for a normal
    # dispatch, and for the same reason: two live jobs for one bot cannot be
    # told apart afterwards.
    live = [order for order in orders
            if order.get("selfDispatch") and order.get("state") == "pending"
            and now - (order.get("createdAt") or 0) < JOB_STALE_SECONDS * 1000]
    if live:
        raise ToolError(
            "你手上还有一份自派的活没交完：「%s」（派出于 %s）。"
            "自派一份活时，先等它回来 —— 两份自派的活会分不清谁是谁的。"
            % (live[0].get("title"), when_text(live[0].get("createdAt"))))
    # The cooldown: two self-dispatches in a row is a loop with extra steps.
    past = [order.get("createdAt") or 0 for order in orders if order.get("selfDispatch")]
    if past and now - max(past) < SELF_COOLDOWN_SECONDS * 1000:
        wait = int((SELF_COOLDOWN_SECONDS * 1000 - (now - max(past))) / 1000) + 1
        raise ToolError(
            "你刚自派过一份活，等 %d 秒再派 —— "
            "自派会变成自己问自己、自己答自己的循环。" % wait)

    return dispatch_to(caller, caller, title, parts["goal"], parts["context"],
                        parts["acceptance"], note, self_dispatch=True,
                        tool_name="reach_self", body=parts["body"])



def newest_thread_activity(target_id):
    """The newest entry time across a target's thread lanes: ms, or None.

    The host's task list carries no `ended_at`, but a thread has a lane of
    its own in the transcript (`bots` rows whose config names the parent in
    `threadOf`), and the lane's newest entry is a good stand-in for "the
    thread was active this moment" - which is exactly the report-writing
    window the stuck alert must not talk over.

    `config` is parsed per row in Python, not with json_extract: one
    malformed row then costs only itself, not the whole answer (the same
    convention `roster` uses).  None on ANY error or when the target has no
    thread lanes - the grace may only REDUCE false alerts, never block a
    real one.
    """
    try:
        db = sqlite3.connect("file:%s?mode=ro" % DB_PATH, uri=True)
    except sqlite3.Error:
        return None
    try:
        lanes = []
        for bot_id, raw in db.execute("select id, config from bots"):
            if not bot_id or not str(bot_id).startswith("thread-"):
                continue
            try:
                config = json.loads(raw)
            except (TypeError, ValueError):
                continue
            if not isinstance(config, dict):
                continue
            if config.get("threadOf") == target_id:
                lanes.append(bot_id)
        if not lanes:
            return None
        marks = list(db.execute(
            "select max(created_at) from entries where bot_id in (%s)"
            % ",".join("?" * len(lanes)), lanes))
    except (sqlite3.Error, TypeError, ValueError):
        return None
    finally:
        db.close()
    newest = marks[0][0] if marks and marks[0] else None
    try:
        return int(newest) if newest is not None else None
    except (TypeError, ValueError):
        return None

def _db_replies(target_id, since):
    """The target's replies, read straight from the transcript database.

    The history API answers only the LAST 60 entries of a chat, and a busy
    target pushes its report out of that window - which is how a marker
    could land in the transcript and never be seen.  The database has no
    window.  None when the transcript cannot be read (the caller falls back
    to the API).

    Same shape as `target_replies`: [(seq, data, at)], oldest first, with
    the turn-closing "(pass)" and the empty texts filtered out.
    """
    try:
        db = sqlite3.connect("file:%s?mode=ro" % DB_PATH, uri=True)
    except sqlite3.Error:
        return None
    try:
        rows = list(db.execute(
            "select seq, data, created_at from entries "
            "where bot_id=? and kind='agent' and seq>? order by seq",
            (target_id, int(since or 0))))
    except (sqlite3.Error, TypeError, ValueError):
        return None
    finally:
        db.close()
    replies = []
    for seq, data, at in rows:
        try:
            entry = json.loads(data) or {}
        except (TypeError, ValueError):
            entry = {}
        if not isinstance(entry, dict):
            entry = {}
        text = (entry.get("text") or "").strip()
        if text in ("", "(pass)"):
            continue  # the turn-closing "(pass)" says nothing
        try:
            replies.append((int(seq), entry, int(at or 0)))
        except (TypeError, ValueError):
            continue
    return replies


def target_replies(target_id, since):
    """The target's own replies in its chat: [(seq, data, at)], oldest first.

    The database is read first (no window - the history API answers only
    the LAST 60 entries of a chat, and a busy target pushes its report out
    of that window, which is how a marker could land in the transcript and
    never be seen).  A NON-EMPTY database read is authoritative: the API
    reads the same store, so asking it too would be a second call for the
    same answer on every timer pass.  An EMPTY or unreadable read falls
    back to the API - a lane that says nothing is exactly where the API's
    answer costs nothing and can only add.
    """
    replies = _db_replies(target_id, since)
    if replies:
        return replies
    entries = (api("history", {"botId": target_id, "limit": 60}).get("entries") or [])
    replies = []
    for entry in entries:
        if entry.get("kind") != "agent":
            continue
        try:
            seq = int(entry.get("seq") or 0)
        except (TypeError, ValueError):
            seq = 0
        if since is not None:
            try:
                if seq <= int(since):
                    continue
            except (TypeError, ValueError):
                pass
        data = entry.get("data") or {}
        text = (data.get("text") or "").strip()
        if text in ("", "(pass)"):
            continue  # the turn-closing "(pass)" says nothing
        try:
            at = int(entry.get("createdAt") or 0)
        except (TypeError, ValueError):
            at = 0
        replies.append((seq, data, at))
    replies.sort(key=lambda item: item[0])
    return replies


def target_tasks(target_id):
    """The target's background threads: ([task], error)."""
    try:
        return (api("chatCall", {"botId": target_id, "name": "work_status"}).get("tasks") or []), None
    except ToolError as error:
        return [{"error": str(error)}], error


def tasks_are_terminal(tasks):
    return bool(tasks) and all(
        str(task.get("status")) in TERMINAL for task in tasks if "error" not in task)


def reply_flags(created, at):
    """The reply ages the closing rules look at.

    The same numbers everywhere - the delivery timer and `reach_status`
    must never disagree about the same reply:
      grace_over: the reply itself has sat for the acknowledgement window
                  (REPLY_GRACE).  It needs the reply's own timestamp: a
                  reply with no timestamp is never over the grace;
      stale_over: the job has waited for the lock-release limit
                  (JOB_STALE_SECONDS).  It releases the one-job lock and
                  the self-dispatch guards; it CLOSES NOTHING - a job with
                  a marker protocol is closed by its marker and by nothing
                  else.  It needs the job's own timestamp: a job that was
                  never filed is not stale.

    A job that was never filed (created 0) is not stale: "now - 0" is the
    whole epoch, and that would make every reply the result of every job.
    """
    now = now_ms()
    created = created or 0
    at = at or 0
    return {
        "grace_over": at > 0 and (now - at) >= REPLY_GRACE * 1000,
        "stale_over": created > 0 and (now - created) >= JOB_STALE_SECONDS * 1000,
    }


def reply_is_final(text, tasks, grace_over=False, stale_over=False,
                   short_id=None, delivered=False):
    """Whether a reply is the result, or only an acknowledgement of the work.

    Every job has a `shortId`, and the completion marker is the ONLY thing
    that closes it.  Nothing else does - not the age of the reply, not the
    age of the job, not the length of the text, not the state of the thread
    list.  An unmarked reply is intermediate FOREVER: it is never delivered
    as the result, and the timers only talk about it (the stale patrol's
    heartbeat and stuck alert).  A job without a `shortId` is never final:
    there is no marker it could carry.

    The other arguments remain so every caller shares one signature and one
    set of reply flags; they close nothing.
    """
    body = (text or "").strip()
    if not short_id:
        return False
    return has_marker(body, short_id)


def deliver_orders(target_id, caller_id):
    """The jobs filed for `target_id`, newest first."""
    orders = [order for order in read_orders() if order.get("targetBotId") == target_id]
    if caller_id:
        mine = [order for order in orders if order.get("callerBotId") == caller_id]
        if mine:
            return mine
    return orders


def job_replies(order, replies):
    """The replies that answer this job: the ones that came after it.

    Two filters, and both matter.  The seq: the target's newest reply may be
    older than this job - the target may have been talking to somebody else.
    The time: the work order is posted before the job is filed, so a reply
    that landed between the two is still this job's answer - but a reply from
    *before* this dispatch is not, even if it has a higher seq than the work
    order (which is what happens when the same work order is dispatched
    twice: the host returns the entry it already has, and its old reply is
    still there).
    """
    since_seq = order.get("sinceSeq") or 0
    since_at = order.get("sinceAt") or 0
    out = [reply for reply in replies if reply[0] > since_seq]
    if since_at:
        # A reply with no timestamp is kept: the seq filter still applies,
        # and a missing time must not throw the answer away.
        out = [reply for reply in out if not reply[2] or reply[2] >= since_at]
    return out


def job_bounds(orders):
    """For each job, the (seq, at) of the next job for the same target.

    Two jobs for the same target overlap in the transcript: the older job
    must not take the reply that answers the newer one.
    """
    by_target = {}
    for order in orders:
        by_target.setdefault(order.get("targetBotId"), []).append(order)
    bounds = {}
    for jobs in by_target.values():
        jobs.sort(key=lambda job: job.get("createdAt") or 0)
        for index, job in enumerate(jobs):
            if index + 1 >= len(jobs):
                continue
            later = jobs[index + 1]
            bounds[job.get("id")] = (later.get("sinceSeq") or 0, later.get("sinceAt") or 0)
    return bounds


def job_own_replies(order, replies, bound=None):
    """The replies that answer this job: the ones that came after it,
    and not the ones that came after the NEXT job for the same target."""
    out = job_replies(order, replies)
    if not bound:
        return out
    upper_seq, upper_at = bound
    short_id = order.get("shortId") or ""
    kept = []
    for reply in out:
        if (not upper_seq or reply[0] < upper_seq) \
                and (not upper_at or reply[2] < upper_at):
            kept.append(reply)
            continue
        # The bound says the reply belongs to the newer job - unless it
        # carries THIS job's marker: the marker is the exact assignment
        # and it wins.
        if short_id and has_marker((reply[1].get("text") or "").strip(), short_id):
            kept.append(reply)
    return kept


def own_replies_by_job(target_id, caller_id, replies):
    """The replies of each of the caller's own jobs, by the timer's rule.

    The rule is the delivery timer's: for every job of this target the NEXT
    job's (sinceSeq, sinceAt) is its upper bound, and a reply that landed
    after that belongs to the newer job - even when that job belongs to
    another caller.  A reply that carries THIS job's marker beats the
    bound: the marker is the exact assignment.

    Returns {seq: (job, reply)} - the job of THIS caller that owns each
    reply.  A reply that no job of this caller owns is not in the map, and
    it is therefore not this caller's result.

    One rule, in one place: the status and the delivery timer must not
    disagree about the same reply.
    """
    target_jobs = [order for order in read_orders()
                   if order.get("targetBotId") == target_id]
    bounds = job_bounds(target_jobs)
    owned = {}
    jobs = [order for order in target_jobs
            if caller_id and order.get("callerBotId") == caller_id]
    jobs.sort(key=lambda order: order.get("createdAt") or 0)
    for order in jobs:
        for reply in job_own_replies(order, replies, bounds.get(order.get("id"))):
            owned.setdefault(reply[0], (order, reply))
    return owned


def tool_reach_status(args):
    to = as_text(args.get("to")).strip()
    since = args.get("since")
    target = resolve_bot(to)
    wait = clamp_int(args.get("waitSeconds"), 0, MAX_WAIT, 0)

    # The caller's own jobs for this target come first: they carry the
    # completion markers, and it is the marker a reply carries that makes it
    # the result of one job and not another.
    #
    # Only the CALLER's own jobs may be taken off the timer.  If the caller is
    # not identified, the jobs on this target may well belong to another bot,
    # and marking them delivered would leave that bot waiting for a result
    # that is never coming - so nothing is marked.
    rows = roster()
    caller = caller_bot(rows)
    orders = deliver_orders(target["id"], caller["id"] if caller else None)
    # The jobs of THIS caller for this target.  Only those may be taken off
    # the timer, and only those make a reply "the result of one of my jobs":
    # a reply that belongs to somebody else's job is not this caller's
    # result, and the delivery timer will never send it either.
    own_orders = [order for order in orders
                  if caller and order.get("callerBotId") == caller["id"]]
    markers = [order.get("shortId") for order in own_orders if order.get("shortId")]
    # Which reply answers which job.  ONE rule for the whole function: the
    # boundaries the delivery timer uses (job_bounds / job_own_replies), over
    # this target's jobs.  A reply that landed after the NEXT job for this
    # target was filed belongs to that job - even when that job belongs to
    # another caller - so it is not this caller's result, and the timer will
    # not send it either.  The display and the marking must use the same
    # rule, or they contradict each other.
    owned = {}

    def refresh_ownership():
        """Say which of the caller's jobs owns which reply.

        The timer's rule, not a second one: a reply that belongs to no job
        of this caller is not this caller's result.
        """
        owned.clear()
        owned.update(own_replies_by_job(
            target["id"], caller["id"] if caller else None, replies))

    def owner_of(seq):
        """The caller's job a reply answers, or None."""
        return owned.get(seq, (None, None))[0]

    def is_final(text, tasks, order=None, at=None):
        """Whether a reply is the result of one of the caller's own jobs.

        Every marker of the caller's own jobs is checked, so a reply that
        carries the marker of the caller's SECOND job is that job's result
        and not a foreign one.  The timers are the ones the delivery timer
        uses, so the two never disagree about the same reply.  Every job
        has a shortId; an unmarked reply is never final, and a job that is
        already delivered does not take another unmarked reply either.
        """
        body = (text or "").strip()
        for short_id in markers:
            if has_marker(body, short_id):
                return True
        if order is None:
            # The reply answers no job of this caller: it is not the result
            # of anything the caller dispatched, and the delivery timer
            # would never bring it back either.  So it is not shown as a
            # result - the caller must not read it as one.
            return False
        flags = reply_flags(order.get("createdAt") or 0, at or 0)
        delivered = bool(order.get("deliveredSeq"))
        # Every job has a shortId and the marker is the only closer; a job
        # without one is never final.  The job that owns the reply decides -
        # not the first job in the list, which may be a different one.
        return reply_is_final(body, tasks, short_id=order.get("shortId") or "",
                              delivered=delivered, **flags)

    replies = target_replies(target["id"], since)
    refresh_ownership()
    tasks, error = target_tasks(target["id"])

    if wait:
        # The report lands in the target's chat AFTER its thread finishes, so
        # the history has to be read again once the wait is over - the reply
        # that arrives during the wait is the one the caller is waiting for.
        #
        # The wait is on the deadline, not on the task list: right after a
        # `reach` the target may not have started its thread yet, and an
        # empty task list is the normal case, not a reason to return early.
        deadline = time.time() + wait
        answered_at = None
        while True:
            if error is not None:
                break
            if time.time() >= deadline:
                break
            # The wait ends on the RESULT, not on any reply.  An
            # acknowledgement ("收到") is not the result: the report lands
            # after the thread finishes, and returning the ack would leave
            # the caller holding a "收到" instead of the work.
            if replies:
                newest = replies[-1]
                newest_text = (newest[1].get("text") or "").strip()
                if is_final(newest_text, tasks, order=owner_of(newest[0]),
                            at=newest[2]):
                    break  # the result is there
                if answered_at is None:
                    answered_at = time.time()
                # Nothing is running for the target: give that answer a grace
                # period, then stop.  "Nothing is running" means an empty task
                # list OR a list whose threads are all finished - a leftover
                # finished thread must not burn the whole wait.
                if (not tasks or tasks_are_terminal(tasks)) \
                        and time.time() - answered_at >= REPLY_GRACE:
                    break
            time.sleep(3)
            tasks, error = target_tasks(target["id"])
            replies = target_replies(target["id"], since)
            refresh_ownership()

    lines = ["目标：%s（%s，backend=%s）" % (target["name"], target["id"], target["backend"])]
    if replies:
        # Show the newest reply that IS the result if there is one, and the
        # newest reply otherwise.
        final = [reply for reply in replies
                 if is_final((reply[1].get("text") or "").strip(), tasks,
                             order=owner_of(reply[0]), at=reply[2])]
        seq, data, _ = (final or replies)[-1]
        author = (roster().get(data.get("author")) or {}).get("name") or data.get("author") or target["name"]
        text = (data.get("text") or "").strip()
        if len(text) > MAX_REPLY:
            text = text[:MAX_REPLY] + "\n…（回复过长，已截断）"
        lines += ["", "最新回复（seq=%s，%s）：" % (seq, author), text]
        if not final:
            if owner_of(seq) is None:
                # This reply answers no job of this caller at all: it is not
                # the result of anything the caller dispatched, and the
                # delivery timer will never bring it back either.
                lines.append("（注意：这一条不属于你派的任何一份活 —— 它不是你的活的结果。"
                             "你在这个私聊里派过活的话，回复会以那份活的 JOB_ID 标记出现。）")
            else:
                # Say it plainly: an unmarked reply is intermediate, and it
                # stays intermediate - time closes nothing any more.
                lines.append("（注意：这一条还没有带完成标记，所以不会被回流 —— 等多久都不会。"
                             "它以「末行带 [OUTREACH_DONE:<id>]」的那条回复为准；对方忘了写就让它"
                             "补一条末行带标记的短回复，多晚都算数。不等了可以用 reach_close 关单。）")
        if len(replies) > 1:
            lines.append("（这个私聊里共有 %d 条有内容的回复，shown 的是最新的一条结果）" % len(replies))
    else:
        lines += ["", "还没有回复。"]
    lines += ["", "后台任务："]
    if not tasks:
        lines.append("（没有任务）")
    for task in tasks:
        if "error" in task:
            lines.append("- 读取失败：%s" % task["error"])
            continue
        lines.append("- %s" % json.dumps(task, ensure_ascii=False)[:MAX_TASK])

    # The job this caller filed for that target, and whether it has been
    # brought back yet.  A caller that fetched the result itself takes the
    # job off the delivery timer, so the timer does not wake it for a result
    # it already has.
    if orders:
        lines += ["", "回传："]
        for order in orders[:5]:
            if order.get("state") == "delivered":
                lines.append("- 「%s」已回传（%s 次，seq=%s）" % (
                    order.get("title"), order.get("deliveries") or 0, order.get("deliveredSeq")))
            elif order.get("state") == "aborted":
                lines.append("- 「%s」已关单（%s）" % (
                    order.get("title"),
                    "你的 reach_close" if order.get("abortedAt") else "已关闭"))
            else:
                lines.append("- 「%s」还在等对方交卷（只有末行带完成标记的回复会回流；"
                             "超时只提醒，不结案）" % order.get("title"))
    if not caller:
        lines.append("")
        lines.append("没认出你是谁，所以没有动任何一份回传：那份活可能不是你派的。")
    # The boundaries the delivery timer uses: for each job of this target the
    # NEXT job's (sinceSeq, sinceAt) is its upper bound - a reply that
    # landed after that belongs to the newer job.  The timer computes this
    # over ALL the target's jobs, not only the caller's, so the status has to
    # do the same or the two would disagree about the same reply.
    target_orders = [order for order in read_orders()
                     if order.get("targetBotId") == target["id"]]
    bounds = job_bounds(target_orders)
    # One reply answers one job: the seqs already delivered for this target
    # are spoken for, and may not be taken again.
    used = set(order.get("deliveredSeq") for order in target_orders
               if order.get("state") == "delivered" and order.get("deliveredSeq"))
    # Oldest first: the older job has the first claim on the replies that
    # came in while it was the live one (the timer walks the jobs the same
    # way).
    pending = [order for order in own_orders if order.get("state") == "pending"]
    # A job that was closed WITHOUT its marker (a file left by the old
    # time-based rules) is corrected here too: the marker reply - the only
    # thing that ever closes a job - is looked for past the wrong
    # deliveredSeq, and the file's record is put right.  Time closed
    # nothing; a job whose recorded "result" carries no marker was never
    # really answered.
    pending += [order for order in own_orders
                if order.get("state") == "delivered"
                and (order.get("shortId") or "")
                and not has_marker(order.get("deliveredText") or "",
                                   order.get("shortId"))]
    pending.sort(key=lambda order: order.get("createdAt") or 0)
    corrected = None
    for order in pending:
        # This job's OWN replies: the ones that came after the work order
        # was filed, and before the NEXT job for this target took over.
        # The target's newest reply may be older than this job (the target
        # was talking to somebody else), and marking the job delivered with
        # that reply would swallow the answer this job is waiting for.
        own = job_own_replies(order, replies, bounds.get(order.get("id")))
        if not own:
            continue
        # The newest reply that IS the result - not simply the newest reply.
        # The delivery timer walks the replies newest first and takes the
        # first one that is a result, skipping the acknowledgements; if the
        # status took the newest reply of all, one "收到" on top of the
        # report would hide the report, and the status and the timer would
        # answer differently about the same transcript.
        short_id = order.get("shortId") or ""
        delivered_seq = order.get("deliveredSeq") or 0
        for seq, data, at in reversed(own):
            if seq <= delivered_seq:
                break  # already delivered
            if seq in used:
                continue  # another job for this target already took this reply
            text = (data.get("text") or "").strip()
            flags = reply_flags(order.get("createdAt") or 0, at)
            if not reply_is_final(text, tasks, short_id=short_id,
                                  delivered=bool(order.get("deliveredSeq")), **flags):
                continue  # only an acknowledgement so far
            if order.get("deliveredText") == text:
                continue  # the same words again: nothing new to wake the caller for
            was_wrong = (order.get("state") == "delivered"
                         and not has_marker(order.get("deliveredText") or "",
                                            short_id))
            order["state"] = "delivered"
            order["deliveredSeq"] = seq
            order["deliveredLen"] = len(text)
            order["deliveredText"] = text
            order["deliveredAt"] = now_ms()
            order["deliveries"] = (order.get("deliveries") or 0) + 1
            used.add(seq)
            # The group the job came from has to hear about it, even when
            # the caller fetched the result itself.  The brief is one shot
            # (the nonce), so it does not matter which of the two paths
            # gets there first.
            try:
                maybe_brief(order)
            except Exception:
                # A brief that fails must not stop the bookkeeping: the
                # result IS in, and the job has to say so.
                pass
            write_order(order)
            if was_wrong:
                corrected = (order.get("title") or "那份活", seq)
            break
    if corrected:
        lines.append("")
        lines.append("（已纠正：「%s」此前被旧规则误标成已交付了一条没带标记的回执；"
                     "现在以带标记的正式交卷为准（seq=%s），工单记录已改回来。）"
                     % (corrected[0], corrected[1]))
    return "\n".join(lines)


def tool_reach_close(args):
    """Close one of the caller's OWN jobs by hand.

    Time no longer closes anything, so a job whose target will never post
    its marker needs a human decision: the dispatcher confirms the target
    forgot the marker or died, and this tool releases the one-job lock and
    stops the chase (state=aborted).  The file stays on disk with who
    closed it and why - a closed job is a decision, not a deletion.  Only
    the job the CALLER dispatched can be closed here: closing somebody
    else's job would blind whoever is still waiting for it.
    """
    to = as_text(args.get("to")).strip()
    wanted = as_text(args.get("id") or "").strip()
    note = as_text(args.get("note") or "").strip()
    rows = roster()
    caller = caller_bot(rows)
    if not caller:
        raise ToolError(
            "认不出你是谁（这个服务器要跑在派活那个 bot 的工作目录里），"
            "所以不能关单：关错人的单会让等结果的那个人永远等下去。")
    if not to:
        raise ToolError("要关哪份活？to 写接活的 bot ID (UUID)，先用 list_reach_targets 查 botlist。")
    target = resolve_bot(to)
    orders = [order for order in read_orders()
              if order.get("targetBotId") == target["id"]
              and order.get("callerBotId") == caller["id"]]
    if wanted:
        candidates = [order for order in orders
                      if order.get("id") == wanted
                      or order.get("shortId") == wanted
                      or ((order.get("id") or "").startswith(wanted))]
        if not candidates:
            raise ToolError(
                "你在 %s 名下没有「%s」这份活（查的是你自己派的单）。"
                "reach_status 可以列出你在 TA 名下的活。"
                % (target["name"], wanted))
    else:
        candidates = [order for order in orders
                      if order.get("state") == "pending"]
        if not candidates:
            states = [("已回传" if order.get("state") == "delivered"
                       else "已关单" if order.get("state") == "aborted"
                       else order.get("state") or "未知")
                      for order in orders]
            raise ToolError(
                "你在 %s 名下没有进行中的活%s。要关某一单，用 id 指明。"
                % (target["name"],
                   ("（现有的：%s）" % "、".join(states)) if states else ""))
    if len(candidates) > 1:
        raise ToolError(
            "「%s」匹配到 %d 份活，用 id 指明关哪一份：%s"
            % (wanted, len(candidates),
               "、".join((order.get("shortId") or order.get("id") or "?")
                         for order in candidates)))
    order = candidates[0]
    state = order.get("state")
    if state == "aborted":
        return "这份活已经关过了（「%s」），不用再关。" % (order.get("title") or "没有标题")
    if state == "delivered":
        raise ToolError(
            "「%s」已经回传过结果了，不用关。"
            % (order.get("title") or "没有标题"))
    if state == "expired":
        raise ToolError(
            "「%s」已经过期（超过 %d 小时没有人交卷），锁早就放开了，不用关。"
            % (order.get("title") or "没有标题", ORDER_TTL // 3600))
    now = now_ms()
    order["state"] = "aborted"
    order["abortedAt"] = now
    order["abortNote"] = note
    write_order(order)
    lines = ["已关单：「%s」（%s）。" % (order.get("title") or "没有标题",
                                       order.get("shortId") or order.get("id")),
             "%s 现在可以接新的活了；这份活不会再回流、不会再提醒。"
             % target["name"]]
    if note:
        lines.append("关单原因：%s" % note)
    lines.append("对方如果后来又交了带标记的卷，那份回复会留在 TA 的私聊里 —— "
                 "关单是你替这份活做的决定。")
    return "\n".join(lines)


def tool_list_reach_targets(args):
    rows = roster()
    caller = caller_bot(rows)
    if caller:
        lines = ["这个服务器跑在 %s，认出调用者是 %s（%s）。" % (
            os.getcwd(), caller["name"], caller["id"])]
    else:
        lines = ["这个服务器跑在 %s，没认出调用者是谁：结果没法自动回传，from 要写对。" % os.getcwd()]
    lines += ["", "路一 · 能接活的机器人（botlist）："
              "调用 reach / reach_status / reach_close 时，to 填下面括号里的 bot ID (UUID)，不要填名字。"]
    for info in sorted(rows.values(), key=lambda i: i["name"]):
        if info["kind"] == "group" or info["deleted"] or info["hidden"]:
            continue
        groups = ("、".join(info["groups"])) if info["groups"] else "-"
        lines.append("- %s（%s，backend=%s，群组：%s）" % (
            info["name"], info["id"], info["backend"], groups))
    hidden = [i["name"] for i in rows.values() if (i["hidden"] or i["deleted"]) and i["kind"] != "group"]
    if hidden:
        lines.append("（隐藏或已删除、无法投递的：%s）" % "、".join(hidden))
    groups = visible_groups()
    if groups:
        lines.append("路二 · 可以发话的群：")
        for group in sorted(groups.values(), key=lambda g: g["name"]):
            members = "、".join(rows[m]["name"] for m in group["members"] if m in rows)
            lines.append("- %s（%s，成员：%s）" % (group["name"], group["id"], members or "-"))
    return "\n".join(lines)


def clamp_int(value, low, high, fallback):
    try:
        return max(low, min(high, int(value)))
    except (TypeError, ValueError):
        return fallback


def as_bool(value):
    """A flag as a boolean: 'false' and '0' are false, not true."""
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return bool(value)
    if isinstance(value, str):
        return value.strip().lower() in ("1", "true", "yes", "on")
    return False


def as_text(value):
    """An argument as a string: an agent may pass a number or an object."""
    return workorder.as_text(value)


def wait_for_reply(group_id, after_seq, seconds, expect_author=None):
    """The room's first answer after the trigger, and the 'busy' notice if there is one.

    `(pass)` is the turn-closing non-answer (the room uses it too), and only
    the member that was woken counts as the answer when the caller named one.
    """
    deadline = time.time() + seconds
    notice = None
    while True:
        entries = (api("history", {"botId": group_id, "limit": 40}).get("entries") or [])
        ordered = []
        for entry in entries:
            try:
                seq = int(entry.get("seq") or 0)
            except (TypeError, ValueError):
                seq = 0
            ordered.append((seq, entry))
        ordered.sort(key=lambda item: item[0])
        for seq, entry in ordered:
            if seq <= after_seq:
                continue
            data = entry.get("data") or {}
            if entry.get("kind") == "notice":
                text = data.get("text") or ""
                if "busy in another chat" in text:
                    notice = text
                continue
            if entry.get("kind") != "agent":
                continue
            text = (data.get("text") or "").strip()
            if not text or text == "(pass)":
                continue
            if expect_author and data.get("author") != expect_author:
                continue  # somebody else answered first
            return data, notice
        if time.time() >= deadline:
            return None, notice
        time.sleep(3)


def tool_speak_in_group(args):
    """Put a message into the group and wake a member; the member answers in the room."""
    message = as_text(args.get("message")).strip()
    if not message:
        raise ToolError("`message` is required: what the room should hear")
    if len(message) > MAX_MESSAGE:
        raise ToolError(
            "`message` 太长了（%d 字，最多 %d）。群里那一行要短：把细节留在你自己的私聊里。"
            % (len(message), MAX_MESSAGE))
    to = as_text(args.get("to")).strip()
    raw = as_bool(args.get("raw"))
    wait = clamp_int(args.get("waitSeconds"), 0, MAX_WAIT, 0)
    cooldown = clamp_int(args.get("cooldownSeconds"), 0, 600, 60)

    # 群里不能 @ 所有人.  Two ways it happens, and both are refused before
    # anything is posted: naming nobody (the host then wakes every member -
    # that is @ 所有人 by another name) and writing @all / @everyone in the
    # text.  Both are checked before the group is even looked up, so the
    # refusal costs nothing.
    if not to:
        raise ToolError(
            "群里不能 @ 所有人：必须点名一个成员（`to`）。"
            "不点名就等于 @ 所有人 —— 整个群都会被叫醒，几个 bot 一起开口，群里就乱了。"
            "要谁回答就写谁的名字。")
    everyone = room.EVERYONE_MENTION.search(message)
    if everyone:
        raise ToolError(
            "群里不能 @ 所有人：这条消息里有「%s」。要谁说话就点名谁（`to`）。"
            % everyone.group(0))

    group = resolve_group(as_text(args.get("group")).strip())
    rows = roster()
    # The [outreach · …] tag names the caller: the bot this server runs
    # inside, and only the working directory can say which bot that is.
    caller = caller_bot(rows)
    # Same as `reach`: the caller has to be known.  A post without a known
    # sender is a post nobody can hold to account - the flood guard and the
    # loop guard both count by sender, and a forged sender is a forged post.
    if not caller:
        raise ToolError(
            "没认出你是谁，所以不敢往这个群里说话：工作目录对不上（现在的工作目录是 %s）。"
            "唯一的修法是在这个 bot 自己的工作目录里跑这个服务器 —— 认人只认工作目录，"
            "调用里写的 from 只当抬头看，不作数。"
            % (os.getcwd() or "(空)"))
    source = caller["name"]

    target = None
    mention = ""
    warnings = []
    if to:
        target = resolve_member(group, to, rows)
        handle, warnings = mention_handle(target, group, rows)
        mention = "@%s " % handle

    marker = "" if raw else ("[outreach · %s]" % source if source else "[outreach]")
    text = ("%s " % marker if marker else "") + mention + message

    # Waiting for yourself would deadlock: the room turn for this bot is queued
    # behind the turn that is calling this tool, and that turn cannot end while
    # the tool waits.
    if wait:
        if not target:
            raise ToolError(
                "点名要谁回答再等：唤醒整个群会把你自己也叫上，而你的群聊回合排在你当前这一轮"
                "后面 —— 等自己就是死锁。用 waitSeconds 0。")
        if source.strip().lower() in handles(target["name"]):
            raise ToolError(
                "你就是被唤醒的那个成员，等自己会死锁（你的回合要等这个工具返回才能结束，"
                "而你的群聊回合排在你后面）。用 waitSeconds 0：你这一轮结束后会在群里发言。")

    nonce = "speak-%s" % hashlib.sha256(
        ("%s\n%s\n%s\n%s\n%s" % (group["id"], source, to.lower(), message,
                                  "raw" if raw else "tagged")).encode("utf-8")
    ).hexdigest()[:32]

    # The room's budget: no flooding, no loops, no talking where nobody
    # answers.  It is read off the room's own transcript, so a repeated post
    # (the same nonce) is not counted twice.
    #
    # The attempt is identified the way the transcript identifies its posts:
    # by the bot's id when the caller is known, by its name when it is not.
    # `same_sender` compares the id first and the name second, so a caller
    # that the server could not identify still matches its own earlier posts
    # instead of quietly getting a fresh budget.
    attempt = {
        "id": caller["id"] if caller else "",
        "name": caller["name"] if caller else (source or ""),
        "text": text,
        "now": now_ms(),
    }
    posts = merge_posts(room_posts(group["id"], rows), room_log(group["id"]))
    budget = {"posts": posts, "trippedAt": room_breaker(group["id"])}
    allowed, refusal, why = decide_room_post(budget, attempt)
    if not allowed:
        if refusal == "ring":
            trip_breaker(group["id"], now_ms())
        raise ToolError(why)

    if marker and cooldown:
        now = int(time.time() * 1000)
        # NOTE: never name a loop variable `text` here: it would rebind the
        # message we are about to send.
        posts = recent_posts(group["id"])
        # A retry of the same content is not a new post: the host returns the
        # entry it already has, so the cooldown must not refuse it.
        if not any(posted_nonce == nonce for _, posted_nonce, _ in posts):
            for created, posted_nonce, posted_text in posts:
                if not posted_text.startswith(marker):
                    continue
                age = (now - created) / 1000.0
                if age < cooldown:
                    raise ToolError(
                        "你刚在群里投过消息（%.0f 秒前），冷却 %d 秒内不要再投（防止刷屏）。"
                        % (age, cooldown))
                break  # only the newest tagged post matters

    answer = api("send", {
        "botId": group["id"],
        "text": text,
        "clientNonce": nonce,
        # The boss never typed this line either: it is marked as pasted so no
        # memory takes it as the user's own words.
        "pasted": [text],
    })
    seq = (answer.get("entry") or {}).get("seq")
    try:
        seq = int(seq)
    except (TypeError, ValueError):
        seq = 0

    # The tool's own log of what it posted.  A raw post carries no marker,
    # so the transcript cannot say who sent it - without this the flood and
    # ring guards would not see it.
    log_room_post(group["id"], {
        "id": attempt["id"],
        "name": attempt["name"],
        "text": text,
        "at": attempt["now"],
        "nonce": nonce,
    })

    lines = [
        "已把消息投进群 %s（seq=%s）。" % (group["name"], seq),
        "群里这一行显示为用户消息（带 [outreach · …] 转达标记）：%s" % text,
    ]
    if target:
        lines.append("被唤醒的是 %s；它会在群里用自己的话回答。" % target["name"])
        for other in warnings:
            lines.append(
                "注意：@%s 也会叫到 %s（宿主按 @词 匹配，第一个词撞名了）。"
                % (handle, other))

    if wait and seq:
        reply, notice = wait_for_reply(
            group["id"], seq, wait, target["id"] if target else None)
        if reply:
            author = rows.get(reply.get("author"), {}).get("name") or reply.get("author") or "某个成员"
            text_reply = (reply.get("text") or "").strip()
            if len(text_reply) > MAX_REPLY:
                text_reply = text_reply[:MAX_REPLY] + "\n…（回复过长，已截断）"
            lines += ["", "群里的回复（%s）：" % author, text_reply]
        else:
            lines.append("等了 %d 秒还没有人回复。" % wait)
            if notice:
                lines.append("群里写了：%s" % notice)
    elif wait:
        lines.append("宿主没有给这条消息返回 seq，所以没有等回复。")
    return "\n".join(lines)


HANDLERS = {
    "reach": tool_reach,
    "reach_self": tool_reach_self,
    "reach_status": tool_reach_status,
    "reach_close": tool_reach_close,
    "list_reach_targets": tool_list_reach_targets,
    "speak_in_group": tool_speak_in_group,
}


# --- the MCP wire ------------------------------------------------------------


def call_tool(name, arguments):
    handler = HANDLERS.get(name)
    if handler is None:
        raise ToolError("no such tool: %s" % name)
    if not isinstance(arguments, dict):
        arguments = {}
    return handler(arguments)


def handle_message(message):
    """One JSON-RPC request -> one JSON-RPC response (or None for a notice)."""
    if not isinstance(message, dict):
        # A frame that is not an object is a bad request, not a reason to die.
        return {
            "jsonrpc": "2.0",
            "id": None,
            "error": {"code": -32600, "message": "Invalid Request: not an object"},
        }
    method = message.get("method")
    request_id = message.get("id")
    if request_id is None:
        return None  # a notification: nothing to answer
    try:
        if method == "initialize":
            wanted = (message.get("params") or {}).get("protocolVersion")
            version = wanted if wanted in PROTOCOL_VERSIONS else DEFAULT_PROTOCOL_VERSION
            return {
                "jsonrpc": "2.0",
                "id": request_id,
                "result": {
                    "protocolVersion": version,
                    "capabilities": {"tools": {}},
                    "serverInfo": {"name": SERVER_NAME, "version": SERVER_VERSION},
                    "instructions": (
                        "两条路：路一 · 找人干活 —— reach 把工作单投递给另一个机器人的私聊，"
                        "让它用自己的后台 thread 落地；结果会自动回到你这个私聊（【outreach 回流】），"
                        "reach_status 是紧急时自己去取的那条路。"
                        "路二 · 进群说话 —— speak_in_group 把一行触发语投进群、叫醒某个成员，"
                        "它会在群里用自己的话回答；群里成环或刷屏会被拦下来。"
                        "list_reach_targets 是两条路的名录。"
                    ),
                },
            }
        if method == "ping":
            return {"jsonrpc": "2.0", "id": request_id, "result": {}}
        if method == "tools/list":
            return {"jsonrpc": "2.0", "id": request_id, "result": {"tools": TOOLS}}
        if method == "resources/list":
            return {"jsonrpc": "2.0", "id": request_id, "result": {"resources": []}}
        if method == "prompts/list":
            return {"jsonrpc": "2.0", "id": request_id, "result": {"prompts": []}}
        if method == "tools/call":
            params = message.get("params") or {}
            name = params.get("name") or ""
            arguments = params.get("arguments") or {}
            try:
                text = call_tool(name, arguments)
                result = {"content": [{"type": "text", "text": text}], "isError": False}
            except ToolError as error:
                result = {"content": [{"type": "text", "text": str(error)}], "isError": True}
            except Exception as error:  # a tool must never take the server down
                result = {"content": [{"type": "text", "text": "tool failed: %s" % error}],
                          "isError": True}
            return {"jsonrpc": "2.0", "id": request_id, "result": result}
        return {
            "jsonrpc": "2.0",
            "id": request_id,
            "error": {"code": -32601, "message": "Method not found: %s" % method},
        }
    except Exception as error:
        return {
            "jsonrpc": "2.0",
            "id": request_id,
            "error": {"code": -32603, "message": str(error)},
        }


def write_message(payload, use_content_length):
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    if use_content_length:
        out = b"Content-Length: %d\r\n\r\n" % len(data) + data
    else:
        out = data + b"\n"
    os.write(1, out)


def frames():
    """Read the client's frames: newline JSON, or Content-Length framed."""
    buffer = b""
    while True:
        try:
            chunk = os.read(0, 65536)
        except OSError:
            break
        if not chunk:
            break
        buffer += chunk
        while True:
            head = buffer[:16].lower()
            if head.startswith(b"content-length:") or head.startswith(b"content-type:"):
                separator = buffer.find(b"\r\n\r\n")
                width = 4
                if separator < 0:
                    separator = buffer.find(b"\n\n")
                    width = 2
                if separator < 0:
                    break
                header = buffer[:separator].decode("latin1", "replace")
                match = re.search(r"content-length:\s*(\d+)", header, re.I)
                if not match:
                    buffer = buffer[separator + width:]
                    continue
                length = int(match.group(1))
                start = separator + width
                if len(buffer) < start + length:
                    break
                body = buffer[start:start + length].decode("utf-8", "replace")
                buffer = buffer[start + length:]
                if body.strip():
                    yield body, True
                continue
            newline = buffer.find(b"\n")
            if newline < 0:
                break
            line = buffer[:newline].decode("utf-8", "replace").strip()
            buffer = buffer[newline + 1:]
            if line:
                yield line, False


def serve():
    for text, use_content_length in frames():
        try:
            message = json.loads(text)
        except ValueError:
            write_message({
                "jsonrpc": "2.0",
                "id": None,
                "error": {"code": -32700, "message": "Parse error"},
            }, use_content_length)
            continue
        if isinstance(message, list):
            for item in message:
                response = handle_message(item)
                if response is not None:
                    write_message(response, use_content_length)
            continue
        response = handle_message(message)
        if response is not None:
            write_message(response, use_content_length)
    return


# --- the names that live in the server's own modules ---------------------------
#
# The modules own these numbers, and the server reads them from there when
# they are asked for - not a copy made at import time, so there is one
# place that owns them and one place that changes them.
_MOVED_CONSTANTS = {
    "GOAL_MIN_CHARS": ("workorder", "GOAL_MIN_CHARS"),
    "CONTEXT_MIN_CHARS": ("workorder", "CONTEXT_MIN_CHARS"),
    "ACCEPTANCE_MIN_CHARS": ("workorder", "ACCEPTANCE_MIN_CHARS"),
    "WORK_ORDER_MAX_FIELD": ("workorder", "WORK_ORDER_MAX_FIELD"),
    "WORK_ORDER_MAX_NOTE": ("workorder", "WORK_ORDER_MAX_NOTE"),
    "WORK_ORDER_FIELDS": ("workorder", "WORK_ORDER_FIELDS"),
    "WORK_ORDER_MIN_CHARS": ("workorder", "WORK_ORDER_MIN_CHARS"),
    "PLACEHOLDER_WORDS": ("workorder", "PLACEHOLDER_WORDS"),
    "WORK_ORDER_DECORATION": ("workorder", "WORK_ORDER_DECORATION"),
    "WORK_ORDER_INVISIBLE": ("workorder", "WORK_ORDER_INVISIBLE"),
    "MARKER_PREFIX": ("workorder", "MARKER_PREFIX"),
    "BRIEF_MAX_CHARS": ("workorder", "BRIEF_MAX_CHARS"),
    "BRIEF_NONCE_PREFIX": ("room", "BRIEF_NONCE_PREFIX"),
    "BRIEF_NAME": ("room", "BRIEF_NAME"),
    "BRIEF_MAX": ("room", "BRIEF_MAX"),
    "EVERYONE_MENTION": ("room", "EVERYONE_MENTION"),
    "RELAY_SUFFIX": ("room", "RELAY_SUFFIX"),
    "SENDER_WINDOW_MS": ("room", "SENDER_WINDOW_MS"),
    "SENDER_MAX": ("room", "SENDER_MAX"),
    "RING_WINDOW_MS": ("room", "RING_WINDOW_MS"),
    "ESCALATE_WINDOW_MS": ("room", "ESCALATE_WINDOW_MS"),
    "ESCALATE_MAX": ("room", "ESCALATE_MAX"),
    "BREAKER_COOLDOWN_MS": ("room", "BREAKER_COOLDOWN_MS"),
    "STATE_RANK": ("state", "STATE_RANK"),
}


def __getattr__(name):
    """The names that live in the server's own modules."""
    target = _MOVED_CONSTANTS.get(name)
    if target is None:
        raise AttributeError("module %r has no attribute %r" % (__name__, name))
    modules = {"workorder": workorder, "state": state, "room": room}
    return getattr(modules[target[0]], target[1])


def __dir__():
    """The names of this module, the moved ones included.

    A module-level `__getattr__` answers a name it is asked for, but
    `dir()` does not know about it - so a name that IS there looks like it
    is not.  That is how a moved constant gets "fixed" by adding a second
    copy of it.
    """
    return sorted(set(list(globals()) + list(_MOVED_CONSTANTS)))


def main():
    if "--version" in sys.argv:
        print("%s %s" % (SERVER_NAME, SERVER_VERSION))
        return 0
    if "--preflight" in sys.argv:
        ok, lines = preflight()
        for line in lines:
            print(line)
        return 0 if ok else 1
    serve()
    return 0


if __name__ == "__main__":
    sys.exit(main())
