#!/bin/bash
# Install the codync-outreach MCP server: two lanes a bot uses to reach the
# conversations it cannot write to by itself.
#
# Lane A - reach a bot.  A bot may not start a background thread from a group
# room turn: `add_task` is admitted only in the bot's own chat (the host's
# `own_chat` check in `host/src/chat/work/tools.rs`).  A room turn can steer a
# thread that already runs, but it cannot start one, so "agree in the group,
# then hand it to another bot" stops at the dispatch.  `reach`
# closes that hop without touching the host: it posts the work order into the
# target bot's OWN chat, where the target's own turn runs and may start its
# own background thread (its Claude Code thread in advisor mode).  The report
# comes back to that private chat; the delivery timer brings it back to the
# CALLER and wakes the caller, so nobody has to poll.
#
# Lane B - reach a room.  A bot in its own private chat cannot write into a
# group at all (no API writes a message as a bot), so `speak_in_group` posts
# a trigger line that wakes a member - and the member answers in the room in
# its own voice.
#
# Two guards keep the two lanes from running away: a dispatch chain may not
# close a loop (A -> B -> C -> A), and a room may not be flooded, looped in,
# or talked at where nobody answers.
#
# It is registered in the Antigravity CLI's own
# `~/.gemini/config/mcp_config.json` - and the minimal transport skill and
# transport rules are published, so agents know how to call it.  Team roles,
# reporting workflows, and writing-style rules are NOT installed by default;
# see examples/team-rules-template.md for an optional reference.
set -uo pipefail

if [ "${CODYNC_ENABLE_RETIRED_OUTREACH:-}" != "1" ]; then
  echo "  !! outreach is retired/archived (2026-12-30); this legacy installer is disabled." >&2
  echo "     Set CODYNC_ENABLE_RETIRED_OUTREACH=1 explicitly to run it (not for production)." >&2
  exit 2
fi

ALLOW_DOWNGRADE=0
usage() {
  cat <<'USAGE'
Install codync-outreach (MCP server, delivery timer, minimal transport skill/rules).

Usage: install-codync-outreach-mcp.sh [--allow-downgrade]

  --allow-downgrade   Permit installing a staged version older than the
                      already-installed SERVER_VERSION (for legacy migration,
                      e.g. a 5.0.0 install moving to 1.0.0).  Without this
                      flag a downgrade is refused.
  -h, --help          Show this help and exit.
USAGE
}
for arg in "$@"; do
  case "$arg" in
    --allow-downgrade) ALLOW_DOWNGRADE=1 ;;
    -h|--help) usage; exit 0 ;;
    *)
      echo "  !! unknown argument: $arg" >&2
      usage >&2
      exit 2
      ;;
  esac
done

BIN_DIR="$HOME/.local/bin"
GEMINI_DIR="$HOME/.gemini/config"
CODYNC_HOME="${CODYNC_HOME:-$HOME/.codync}"
CODYNC_PORT="${CODYNC_PORT:-19222}"
MCP_CONFIG="${CODYNC_MCP_CONFIG:-$GEMINI_DIR/mcp_config.json}"
SKILL_DIR="${CODYNC_SKILL_DIR:-$GEMINI_DIR/skills/codync-outreach}"
UNIT_DIR="$HOME/.config/systemd/user"
STATE_DIR="$CODYNC_HOME/outreach"
SHARE_DIR="$HOME/.local/share/codync-outreach"
export CODYNC_HOME CODYNC_PORT
HERE="$(cd "$(dirname "$0")" && pwd)"
EXT="$(cd "$HERE/.." && pwd)"
SERVER_SOURCE="$EXT/codync-outreach-mcp.py"
DELIVER_SOURCE="$EXT/codync-outreach-deliver.py"
WORKORDER_SOURCE="$EXT/codync-outreach-workorder.py"
STATE_SOURCE="$EXT/codync-outreach-state.py"
ROOM_SOURCE="$EXT/codync-outreach-room.py"
SKILL_SOURCE="$EXT/templates/codync-outreach-skill.md"
INSTRUCTIONS_SOURCE="$EXT/tools/codync-set-instructions.py"
OUTREACH_RULES_SOURCE="$EXT/templates/codync-outreach-rules.md"
TESTS_SOURCE="$EXT/tests/test-outreach.py"
SERVER="$BIN_DIR/codync-outreach-mcp.py"
DELIVER="$BIN_DIR/codync-outreach-deliver.py"
# The server loads its own three modules from ITS directory: they go with
# it, into the same one.
WORKORDER="$BIN_DIR/codync-outreach-workorder.py"
STATE="$BIN_DIR/codync-outreach-state.py"
ROOM="$BIN_DIR/codync-outreach-room.py"
PATCHER="$BIN_DIR/codync-set-instructions.py"

log() { echo "  $*"; }

for source in "$SERVER_SOURCE" "$DELIVER_SOURCE" "$WORKORDER_SOURCE" \
              "$STATE_SOURCE" "$ROOM_SOURCE" "$SKILL_SOURCE" \
              "$INSTRUCTIONS_SOURCE" "$OUTREACH_RULES_SOURCE" \
              "$TESTS_SOURCE"; do
  if [ ! -f "$source" ]; then
    echo "  !! $source is missing - the server, the delivery timer, the instruction patcher, the tests and this installer live together"
    exit 1
  fi
done
if [ -n "${PYTHON:-}" ]; then
  if [ -x "$PYTHON" ]; then
    PYTHON_BIN="$PYTHON"
  else
    PYTHON_BIN="$(command -v "$PYTHON" 2>/dev/null || true)"
  fi
else
  PYTHON_BIN="$(command -v python3 2>/dev/null || true)"
fi
if [ -z "$PYTHON_BIN" ] || [ ! -x "$PYTHON_BIN" ]; then
  echo "  !! python3 is missing or PYTHON does not resolve to an executable (set PYTHON to a python3 binary)"
  exit 1
fi

# The downgrade guard.  The installer installs whatever is staged next to it,
# and a stale staging directory (an old copy left on the box) would silently
# overwrite a newer installed server.  The version lives in the server itself
# (SERVER_VERSION), so both sides are read the same way; a side without the
# marker counts as 0.0.0, so any marked version upgrades an old install.
version_of() {
  "$PYTHON_BIN" - "$1" <<'PYEOF'
import io, re, sys
try:
    text = io.open(sys.argv[1], encoding="utf-8").read()
except OSError:
    print("0.0.0")
    raise SystemExit(0)
match = re.search(r'^SERVER_VERSION\s*=\s*"(\d+)\.(\d+)\.(\d+)"', text, re.M)
print("%d.%d.%d" % tuple(int(p) for p in match.groups()) if match else "0.0.0")
PYEOF
}
staged_version="$(version_of "$SERVER_SOURCE")"
installed_version="0.0.0"
if [ -f "$SERVER" ]; then
  installed_version="$(version_of "$SERVER")"
fi
# The verdict is the EXIT STATUS, not stdout: a capture would lose a
# decision that is only signalled by sys.exit, and the guard would never
# fire (that bug shipped once and the dry test "passed" on it).
if ! "$PYTHON_BIN" - "$staged_version" "$installed_version" <<'PYEOF'
import sys
def key(version):
    return tuple(int(part) for part in version.split("."))
sys.exit(1 if key(sys.argv[1]) < key(sys.argv[2]) else 0)
PYEOF
then
  if [ "$ALLOW_DOWNGRADE" = "1" ]; then
    echo "  warning: --allow-downgrade: staged $staged_version is OLDER than"
    echo "           installed $installed_version; continuing with the legacy migration."
  else
    echo "  !! refusing to install: the staged server ($staged_version) is OLDER than the"
    echo "     installed one ($installed_version).  This staging directory may be stale -"
    echo "     deploy from the repo instead.  For a legacy migration, re-run with:"
    echo "     --allow-downgrade"
    exit 1
  fi
fi
echo "  version: staged $staged_version -> installed $installed_version (ok)"

mkdir -p "$BIN_DIR" "$GEMINI_DIR/skills" "$SKILL_DIR" "$UNIT_DIR" "$STATE_DIR" "$SHARE_DIR"
chmod 0750 "$STATE_DIR"

echo "=== the server ==="
install -m 0755 "$SERVER_SOURCE" "$SERVER"
log "installed: $SERVER"

echo "=== the delivery timer ==="
install -m 0755 "$DELIVER_SOURCE" "$DELIVER"
log "installed: $DELIVER"
log "state: $STATE_DIR (one file per dispatched job)"

echo "=== the server's own modules ==="
install -m 0755 "$WORKORDER_SOURCE" "$WORKORDER"
install -m 0755 "$STATE_SOURCE" "$STATE"
install -m 0755 "$ROOM_SOURCE" "$ROOM"
log "installed: $WORKORDER, $STATE, $ROOM (the server loads them from its own directory)"

echo "=== the instruction patcher and transport rules ==="
install -m 0755 "$INSTRUCTIONS_SOURCE" "$PATCHER"
install -m 0644 "$OUTREACH_RULES_SOURCE" "$SHARE_DIR/outreach-rules.md"
log "installed: $PATCHER"
log "rules:    $SHARE_DIR/outreach-rules.md (minimal transport rules only;"
log "          writing/team rules are optional and not installed by default)"

echo "=== the per-group policy ==="
# The policy is DATA and it belongs to the operator: the installer only makes
# sure the file is there.  It never overwrites it - what the operator wrote
# down IS the point of the file.
#
# The groups, the roster and the membership are NOT in it, and must not
# be: those are read from the host every time they are needed.  A copy of
# a roster is a copy that goes stale, and a stale copy decides wrongly in
# both directions.
POLICY="$STATE_DIR/group_policy.json"
if [ ! -f "$POLICY" ]; then
  cat > "$POLICY" <<'POLICY'
{
  "version": 1,
  "defaults": {
    "strict_workorder": false
  },
  "groups": {}
}
POLICY
  chmod 0640 "$POLICY"
  log "created: $POLICY (global defaults: strict_workorder off, and built-in neutral transport wording)"
else
  log "kept: $POLICY (the operator's own file is never overwritten)"
fi

for file in "$SERVER" "$DELIVER" "$WORKORDER" "$STATE" "$ROOM" "$PATCHER"; do
  "$PYTHON_BIN" -m py_compile "$file" || exit 1
  if head -c 3 "$file" | od -An -tx1 | grep -qi "ef bb bf"; then
    echo "  !! $file has a BOM"
    exit 1
  fi
  if grep -q $'\r' "$file"; then
    echo "  !! $file has CRLF line endings"
    exit 1
  fi
done
log "syntax and encoding: ok (utf-8, no BOM, LF)"

echo
echo "=== the shared skill ==="
install -m 0644 "$SKILL_SOURCE" "$SKILL_DIR/SKILL.md"
log "installed: $SKILL_DIR/SKILL.md"

echo
echo "=== the MCP registration ==="
mkdir -p "$(dirname "$MCP_CONFIG")"
if [ -f "$MCP_CONFIG" ]; then
  cp "$MCP_CONFIG" "$MCP_CONFIG.bak.$(date +%Y%m%d%H%M%S)"
  log "backed up: $MCP_CONFIG"
else
  echo '{"mcpServers":{}}' > "$MCP_CONFIG"
  log "created: $MCP_CONFIG"
fi
"$PYTHON_BIN" - "$MCP_CONFIG" "$SERVER" "$PYTHON_BIN" "$CODYNC_HOME" "$CODYNC_PORT" "$HOME/.codync" <<'PY' || exit 1
import json, sys
path, server, python_bin, home, port, default_home = sys.argv[1:7]
try:
    with open(path, encoding="utf-8") as handle:
        config = json.load(handle)
except (OSError, ValueError):
    config = {}
servers = config.setdefault("mcpServers", {})
entry = {"command": python_bin, "args": [server]}
if home != default_home or str(port) != "19222":
    entry["env"] = {"CODYNC_HOME": home, "CODYNC_PORT": str(port)}
servers["codync_outreach"] = entry
with open(path, "w", encoding="utf-8") as handle:
    json.dump(config, handle, ensure_ascii=False, indent=2)
    handle.write("\n")
print("  registered: codync_outreach -> %s" % server)
if "env" in entry:
    print("  env: CODYNC_HOME=%s CODYNC_PORT=%s" % (home, port))
print("  servers now: %s" % ", ".join(sorted(servers)))
PY

echo
echo "=== the delivery timer (the return leg) ==="
cat > "$UNIT_DIR/codync-outreach-deliver.service" <<EOF
[Unit]
Description=codync-outreach: bring a dispatched job's result back to its caller
After=codync-host.service
Wants=codync-host.service

[Service]
Type=oneshot
Environment=CODYNC_HOME=$CODYNC_HOME
Environment=CODYNC_PORT=$CODYNC_PORT
ExecStart=$PYTHON_BIN $DELIVER
EOF
cat > "$UNIT_DIR/codync-outreach-deliver.timer" <<EOF
[Unit]
Description=codync-outreach delivery timer

[Timer]
OnBootSec=2min
OnUnitActiveSec=20s
AccuracySec=5s

[Install]
WantedBy=timers.target
EOF
systemctl --user daemon-reload
systemctl --user enable --now codync-outreach-deliver.timer
log "timer: $(systemctl --user is-active codync-outreach-deliver.timer)"
log "next run: $(systemctl --user list-timers codync-outreach-deliver.timer --no-legend 2>/dev/null | head -1 | awk '{print $1, $2, $3}')"

echo
echo "=== the server answers (over stdio, the way the agent calls it) ==="
"$PYTHON_BIN" - "$SERVER" "$PYTHON_BIN" <<'PY' || exit 1
import importlib.util
import json
import subprocess
import sys

server = sys.argv[1]
python_bin = sys.argv[2]
process = subprocess.Popen(
    [python_bin, server],
    stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
    text=True, encoding="utf-8", bufsize=1,
)


def ask(payload):
    process.stdin.write(json.dumps(payload) + "\n")
    process.stdin.flush()
    return json.loads(process.stdout.readline())


hello = ask({"jsonrpc": "2.0", "id": 1, "method": "initialize",
             "params": {"protocolVersion": "2025-06-18", "capabilities": {}}})
print("  initialize: protocol %s, server %s %s" % (
    hello["result"]["protocolVersion"],
    hello["result"]["serverInfo"]["name"],
    hello["result"]["serverInfo"]["version"]))
process.stdin.write(json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized"}) + "\n")
process.stdin.flush()

listed = ask({"jsonrpc": "2.0", "id": 2, "method": "tools/list"})
names = [t["name"] for t in listed["result"]["tools"]]
print("  tools: %s" % ", ".join(names))

# `tools/list` is served from TOOLS and `tools/call` dispatches through
# HANDLERS - two separate structures.  A rename that edits only one of them
# ships a server that advertises a tool and then answers "no such tool".
spec = importlib.util.spec_from_file_location("srv", server)
module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(module)
if set(names) != set(module.HANDLERS):
    print("  !! tools/list and the handlers disagree: %s vs %s" % (
        sorted(names), sorted(module.HANDLERS)))
    sys.exit(1)
print("  every advertised tool has a handler")

# Call every tool over the wire.  The ones that would write are called with a
# target that cannot exist, so the answer is a refusal and nothing is posted.
# The last two are the group's own rules, which are refused before the group
# is even looked up.  `reach_self` is called too: the installer does not run
# in a bot's own directory, so the tool must refuse it - and that refusal is
# the proof that the identity check is in force.
calls = [
    ("list_reach_targets", {}, None),
    ("reach", {"to": "no-such-bot", "title": "装好之后跑一次派活冒烟",
               "body": "确认 outreach 服务器装好之后，默认的通用 work order body 能被接口正常收下；"
                       "目标不存在，所以这里只验接口，不会有任何东西被投出去。",
               "goal": "确认 outreach 服务器装好之后，工单接口能正常收下这份工作单",
               "context": "目标不存在，所以这里只验接口，不会有任何东西被投出去；"
                          "默认模式优先用 body，严格模式也能通过三段校验。",
               "acceptance": "工具要么明确说出目标不存在或为什么拒绝，不算崩溃。"}, None),
    ("reach_self", {"title": "装好之后跑一次自派冒烟",
                    "body": "确认 outreach 服务器装好之后，通用 work order body 能收下，"
                            "并且先被身份护栏拦下来；安装器不在任何一个 bot 自己的工作目录里。",
                    "goal": "确认 outreach 服务器装好之后，自派的工作单接口能正常收下这份活",
                    "context": "安装器不在任何一个 bot 自己的工作目录里，所以这一条只验护栏，"
                               "无论默认模式还是严格模式工作单本身都能通过校验。",
                    "acceptance": "工具要么先被身份护栏拦下来，要么明确说出为什么拒绝，不算崩溃。"},
     "没认出你是谁"),
    ("reach_status", {"to": "no-such-bot"}, None),
    ("reach_close", {"to": "no-such-bot"}, None),
    ("speak_in_group", {"message": "probe", "to": "no-such-bot", "from": "installer"}, None),
    ("speak_in_group", {"message": "probe", "from": "installer"}, "@ 所有人"),
    ("speak_in_group", {"message": "@all 大家看看", "to": "no-such-bot",
                        "from": "installer"}, "@ 所有人"),
]
for index, (name, arguments, expect) in enumerate(calls, 3):
    called = ask({"jsonrpc": "2.0", "id": index, "method": "tools/call",
                  "params": {"name": name, "arguments": arguments}})
    content = called["result"]["content"][0]
    first = content["text"].splitlines()[0] if content["text"] else ""
    print("  %-18s -> %s" % (name, first[:88]))
    if "no such tool" in content["text"]:
        print("  !! %s is advertised but not dispatchable" % name)
        sys.exit(1)
    if expect and expect not in content["text"]:
        if "bot roster is unreadable" in content["text"]:
            # A clean machine may not have a codync-host database yet: the
            # install must still complete, and preflight below reports the
            # host as not ready.  Nothing was dispatched in this branch.
            print("  -- %s: host database not ready, identity check skipped" % name)
        else:
            print("  !! %s should have refused with %r" % (name, expect))
            sys.exit(1)

process.stdin.close()
process.wait(timeout=10)
PY

echo
echo "=== the tests (the server's own rules, the host faked out) ==="
"$PYTHON_BIN" "$TESTS_SOURCE" "$SERVER" "$DELIVER" || exit 1

echo
echo "=== the delivery timer on a fake target (what it does with a reply) ==="
"$PYTHON_BIN" - "$SERVER" "$DELIVER" <<'PY' || exit 1
import importlib.util
import sys
import time

server_spec = importlib.util.spec_from_file_location("srv", sys.argv[1])
server = importlib.util.module_from_spec(server_spec)
server_spec.loader.exec_module(server)

deliver_spec = importlib.util.spec_from_file_location("dlv", sys.argv[2])
deliver = importlib.util.module_from_spec(deliver_spec)
deliver_spec.loader.exec_module(deliver)


class Fake:
    """The server, with the host replaced by a canned answer."""

    def __init__(self, replies, tasks=None):
        self.replies = replies
        self.tasks = tasks or []
        self.sent = []

    def __getattr__(self, name):
        return getattr(server, name)

    def target_replies(self, target_id, since):
        return [reply for reply in self.replies if reply[0] > (since or 0)]

    def target_tasks(self, target_id):
        return self.tasks, None

    def write_order(self, order):
        pass

    def api(self, method, body):
        self.sent.append(body)


def job(job_id, target, since_seq, created, short_id=""):
    return {"id": job_id, "targetBotId": target, "targetBotName": target,
            "callerBotId": "C", "callerBotName": "C", "title": job_id,
            "shortId": short_id, "sinceSeq": since_seq, "sinceAt": created,
            "createdAt": created, "state": "pending", "deliveredSeq": None,
            "deliveredLen": 0, "deliveries": 0}


now = int(time.time() * 1000)
old = now - 120 * 1000          # two minutes ago
# Every job has a marker protocol now, and the marker is the only thing
# that closes a job: the probes below use marked reports and assert that
# time closes NOTHING (it only talks - one heartbeat, one stuck alert).
marked_report = "结论：可以落地。" * 12 + "\n[OUTREACH_DONE:abcd1234]"

# 1. an acknowledgement while a thread runs is held back
fake = Fake([(100, {"text": "收到"}, old)], tasks=[{"status": "running"}])
one = job("a1", "T", 50, old - 1000, "abcd1234")
held = deliver.handle(fake, one, now, {}, None)
print("  %s an acknowledgement is held back while the thread runs" % (
    "ok  " if (held is False and not fake.sent) else "!!  "))
if held or fake.sent:
    sys.exit(1)

# 2. the marked report comes back at once, even while the thread runs
fake = Fake([(100, {"text": "收到"}, old),
             (110, {"text": marked_report}, now - 1000)],
            tasks=[{"status": "running"}])
two = job("a2", "T", 50, old - 1000, "abcd1234")
got = deliver.handle(fake, two, now, {}, None)
print("  %s a marked report comes back at once, even while the thread runs" % (
    "ok  " if (got and len(fake.sent) == 1
               and "abcd1234" in fake.sent[0]["text"]) else "!!  "))
if not got or len(fake.sent) != 1 or "abcd1234" not in fake.sent[0]["text"]:
    sys.exit(1)

# 3. one reply answers one job only
#    The two jobs share their sinceAt, so the bound between them does not
#    exclude the reply from the older one: it is the consumed set that stops
#    the second job from taking a reply that is already delivered.
fake = Fake([(100, {"text": marked_report}, old)])
jobs = [job("k1", "T", 50, old - 1000, "abcd1234"),
        job("k2", "T", 50, old - 1000, "efgh5678")]
bounds = fake.job_bounds(jobs)
consumed = {}
results = [deliver.handle(fake, job, now, consumed, bounds.get(job["id"])) for job in jobs]
print("  %s one reply answers one job only" % (
    "ok  " if (sum(1 for r in results if r) == 1 and len(fake.sent) == 1) else "!!  "))
if sum(1 for r in results if r) != 1 or len(fake.sent) != 1:
    sys.exit(1)

# 4. a 40-minute job with a running thread and an unmarked ack is NOT
#    delivered - time closes nothing - and the dispatcher gets ONE heartbeat
fake = Fake([(100, {"text": "收到"}, old)], tasks=[{"status": "running"}])
stale = job("s1", "U", 50, now - 40 * 60 * 1000, "abcd1234")
got = deliver.handle(fake, stale, now, {}, None)
print("  %s a 40-minute job is NOT delivered; one heartbeat went out" % (
    "ok  " if (got is False and len(fake.sent) == 1
               and fake.sent[0].get("clientNonce", "").startswith("outreach-heartbeat")
               and stale.get("state") == "pending") else "!!  "))
if got or len(fake.sent) != 1 or stale.get("state") != "pending":
    sys.exit(1)
deliver.handle(fake, stale, now, {}, None)
print("  %s the heartbeat fires once, not every pass" % (
    "ok  " if len(fake.sent) == 1 else "!!  "))
if len(fake.sent) != 1:
    sys.exit(1)

# 5. a 40-minute job with nothing running and a 12-minute silence gets ONE
#    stuck alert, with the target's last words verbatim - still no delivery
fake = Fake([(100, {"text": "卡住了，我先去查别的。"}, now - 12 * 60 * 1000)],
            tasks=[{"status": "done"}])
stuck = job("s2", "U", 50, now - 40 * 60 * 1000, "abcd1234")
got = deliver.handle(fake, stuck, now, {}, None)
print("  %s a silent thread-less job gets ONE stuck alert with the last words" % (
    "ok  " if (got is False and len(fake.sent) == 1
               and "卡住了" in fake.sent[0]["text"]
               and fake.sent[0].get("clientNonce", "").startswith("outreach-stuck"))
    else "!!  "))
if got or len(fake.sent) != 1 or "卡住了" not in fake.sent[0]["text"]:
    sys.exit(1)

# 6. a job with NO replies at all and no threads: the most stuck one of all
fake = Fake([], tasks=[])
empty = job("s3", "U", 50, now - 45 * 60 * 1000, "abcd1234")
got = deliver.handle(fake, empty, now, {}, None)
print("  %s a job with no replies at all still gets its stuck alert" % (
    "ok  " if (got is False and len(fake.sent) == 1
               and "还没有任何回复" in fake.sent[0]["text"]) else "!!  "))
if got or len(fake.sent) != 1 or "还没有任何回复" not in fake.sent[0]["text"]:
    sys.exit(1)

# 7. a delivered job is not relabelled expired
fake = Fake([])
done = job("d1", "U", 50, now - 40 * 60 * 1000, "abcd1234")
done["state"] = "delivered"
deliver.handle(fake, done, now, {}, None)
print("  %s a delivered job is not relabelled expired" % (
    "ok  " if done.get("state") == "delivered" else "!!  "))
if done.get("state") != "delivered":
    sys.exit(1)

# 8. an aborted job is left alone by the timer
fake = Fake([(100, {"text": marked_report}, old)])
gone = job("b1", "U", 50, now - 60 * 1000, "abcd1234")
gone["state"] = "aborted"
got = deliver.handle(fake, gone, now, {}, None)
print("  %s an aborted job is skipped, even with a marked reply in sight" % (
    "ok  " if (got is False and not fake.sent) else "!!  "))
if got or fake.sent:
    sys.exit(1)

# 9. a reply that landed before the dispatch is not this job's answer
fake = Fake([(100, {"text": marked_report}, old - 5000)])
early = job("e1", "U", 50, now - 1000, "abcd1234")
got = deliver.handle(fake, early, now, {}, None)
print("  %s a reply from before the dispatch is not this job's answer" % (
    "ok  " if (got is False and not fake.sent) else "!!  "))
if got or fake.sent:
    sys.exit(1)
PY

echo
echo "=== the delivery timer runs (one pass, nothing to deliver yet) ==="
"$PYTHON_BIN" "$DELIVER" || exit 1
log "the timer is armed: $(systemctl --user is-active codync-outreach-deliver.timer)"

echo
echo "=== preflight ==="
if "$PYTHON_BIN" "$SERVER" --preflight; then
  log "preflight: ok"
else
  log "preflight: failed - the install is complete, but the host is not ready yet."
  log "re-run once the host is up: $PYTHON_BIN $SERVER --preflight"
fi

echo
echo "=== state ==="
log "server:   $SERVER"
log "timer:    $DELIVER (every 20s)"
log "state:    $STATE_DIR"
log "skill:    $SKILL_DIR/SKILL.md"
log "register: $MCP_CONFIG"
echo
echo "  The agents pick the server up on their next turn (the Antigravity CLI"
echo "  reads mcp_config.json when it starts).  Then @-mention a bot in the"
echo "  group and ask it to hand the work to another bot - or, from a private"
echo "  chat, ask it to say something in the group (speak_in_group)."
echo
echo "  A job dispatched with reach comes back on its own: the timer posts the"
echo "  result into the caller's own chat, which wakes the caller."
