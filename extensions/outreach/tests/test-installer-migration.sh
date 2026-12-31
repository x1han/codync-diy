#!/bin/bash
# Installer migration test: a legacy installed SERVER_VERSION 5.0.0 must not
# silently block the staged 1.0.0; the installer refuses without
# --allow-downgrade and proceeds with it.  Runs on Linux/CI (systemctl is
# shimmed; HOME is a temporary directory; no host is required).
set -euo pipefail

HERE="$(cd "$(dirname "$0")" && pwd)"
EXT="$(cd "$HERE/.." && pwd)"
INSTALLER="$EXT/ops/install-codync-outreach-mcp.sh"

work="$(mktemp -d)"
cleanup() { rm -rf "$work"; }
trap cleanup EXIT

home="$work/home"
shim="$work/shim"
mkdir -p "$home/.local/bin" "$home/.codync" "$shim"

# Fake systemd user client: enough for enable/daemon-reload/is-active/list-timers.
cat > "$shim/systemctl" <<'SH'
#!/bin/sh
case "${1:-}" in
  --user)
    case "${2:-}" in
      is-active) echo active; exit 0 ;;
      list-timers) exit 0 ;;
      *) exit 0 ;;
    esac
    ;;
  is-active) echo active; exit 0 ;;
  *) exit 0 ;;
esac
SH
chmod +x "$shim/systemctl"

# A dummy legacy installed server (the downgrade guard reads SERVER_VERSION).
cat > "$home/.local/bin/codync-outreach-mcp.py" <<'LEGACY'
#!/usr/bin/env python3
SERVER_VERSION = "5.0.0"
LEGACY
chmod +x "$home/.local/bin/codync-outreach-mcp.py"

# Minimal empty host schema so the installer's stdio smoke preserves its
# identity-refusal checks (no usable bot) rather than failing on a missing DB.
python3 - "$home/.codync/codync.db" <<'PY'
import sqlite3
import sys
db = sqlite3.connect(sys.argv[1])
try:
    db.execute("create table bots(id text primary key, deleted integer, config text)")
    db.execute("create table entries(seq integer primary key, bot_id text, "
               "kind text, turn integer, data text, created_at integer, updated_at integer)")
    db.execute("create table kv(k text primary key, v text)")
    db.commit()
finally:
    db.close()
PY

run_installer() {
  local log="$1"
  shift
  local enable="${RETIRED_OUTREACH:-0}"
  (
    unset CODYNC_HOME CODYNC_PORT CODYNC_MCP_CONFIG CODYNC_SKILL_DIR
    unset CODYNC_ENABLE_RETIRED_OUTREACH
    if [ "$enable" = "1" ]; then
      export CODYNC_ENABLE_RETIRED_OUTREACH=1
    fi
    export HOME="$home"
    export PATH="$shim:$PATH"
    export PYTHON=python3
    bash "$INSTALLER" "$@"
  ) >"$log" 2>&1
}

# 0. Direct invocation without the explicit retired-extension env is blocked.
set +e
run_installer "$work/guard.log"
guard_status=$?
set -e
if [ "$guard_status" -ne 2 ]; then
  echo "!! installer should refuse direct invocation without CODYNC_ENABLE_RETIRED_OUTREACH=1 (got $guard_status)"
  cat "$work/guard.log"
  exit 1
fi
grep -q "CODYNC_ENABLE_RETIRED_OUTREACH=1" "$work/guard.log" || {
  echo "!! guard refusal did not name CODYNC_ENABLE_RETIRED_OUTREACH=1"
  cat "$work/guard.log"
  exit 1
}
if [ -f "$home/.gemini/config/mcp_config.json" ]; then
  echo "!! guarded refusal wrote mcp_config.json"
  exit 1
fi
grep -q 'SERVER_VERSION = "5.0.0"' "$home/.local/bin/codync-outreach-mcp.py" || {
  echo "!! guarded refusal changed the installed legacy server"
  exit 1
}
echo "  ok   direct invocation blocked without CODYNC_ENABLE_RETIRED_OUTREACH=1"

# 1. Without --allow-downgrade: refused, legacy install untouched.
set +e
RETIRED_OUTREACH=1 run_installer "$work/refuse.log"
refuse_status=$?
set -e
if [ "$refuse_status" -eq 0 ]; then
  echo "!! installer should have refused the legacy downgrade without --allow-downgrade"
  cat "$work/refuse.log"
  exit 1
fi
grep -q -- "--allow-downgrade" "$work/refuse.log" || {
  echo "!! refusal did not mention --allow-downgrade"
  cat "$work/refuse.log"
  exit 1
}
grep -q '5.0.0' "$work/refuse.log" || {
  echo "!! refusal did not name the installed legacy version"
  cat "$work/refuse.log"
  exit 1
}
grep -q 'SERVER_VERSION = "5.0.0"' "$home/.local/bin/codync-outreach-mcp.py" || {
  echo "!! refused install changed the installed legacy server"
  exit 1
}
if [ -f "$home/.gemini/config/mcp_config.json" ]; then
  echo "!! refused install wrote mcp_config.json"
  exit 1
fi
echo "  ok   legacy 5.0.0 downgrade refused without --allow-downgrade"

# 2. With --allow-downgrade: migration proceeds and installs 1.0.0.
if ! RETIRED_OUTREACH=1 run_installer "$work/allow.log" --allow-downgrade; then
  echo "!! installer failed with --allow-downgrade"
  cat "$work/allow.log"
  exit 1
fi

for file in codync-outreach-mcp.py codync-outreach-deliver.py \
            codync-outreach-workorder.py codync-outreach-state.py \
            codync-outreach-room.py codync-set-instructions.py; do
  [ -f "$home/.local/bin/$file" ] || {
    echo "!! missing installed file: $file"
    cat "$work/allow.log"
    exit 1
  }
done
grep -q 'SERVER_VERSION = "1.0.0"' "$home/.local/bin/codync-outreach-mcp.py" || {
  echo "!! installed server is not 1.0.0"
  exit 1
}
[ -f "$home/.gemini/config/mcp_config.json" ] || {
  echo "!! mcp_config.json was not written"
  exit 1
}
grep -q 'codync_outreach' "$home/.gemini/config/mcp_config.json" || {
  echo "!! mcp_config.json has no codync_outreach entry"
  exit 1
}
[ -f "$home/.config/systemd/user/codync-outreach-deliver.service" ] || {
  echo "!! systemd service unit is missing"
  exit 1
}
[ -f "$home/.config/systemd/user/codync-outreach-deliver.timer" ] || {
  echo "!! systemd timer unit is missing"
  exit 1
}
[ -f "$home/.local/share/codync-outreach/outreach-rules.md" ] || {
  echo "!! minimal transport rules are missing"
  exit 1
}
[ -f "$home/.gemini/config/skills/codync-outreach/SKILL.md" ] || {
  echo "!! minimal transport skill is missing"
  exit 1
}
[ -f "$home/.codync/outreach/group_policy.json" ] || {
  echo "!! group_policy.json is missing"
  exit 1
}
grep -q '"strict_workorder"' "$home/.codync/outreach/group_policy.json" || {
  echo "!! group_policy.json has no strict_workorder default"
  exit 1
}
echo "  ok   legacy 5.0.0 migrated to 1.0.0 with --allow-downgrade"
echo "  ok   installed modules, mcp_config, systemd units, rules, skill and policy"

# 3. A clean machine with no codync-host DB/token yet: the install must
# still complete (preflight is non-fatal), and the default policy must be
# created with strict_workorder off.
fresh="$work/fresh-home"
mkdir -p "$fresh"
set +e
(
  unset CODYNC_HOME CODYNC_PORT CODYNC_MCP_CONFIG CODYNC_SKILL_DIR
  unset CODYNC_ENABLE_RETIRED_OUTREACH
  export CODYNC_ENABLE_RETIRED_OUTREACH=1
  export HOME="$fresh"
  export PATH="$shim:$PATH"
  export PYTHON=python3
  bash "$INSTALLER"
) >"$work/fresh.log" 2>&1
fresh_status=$?
set -e
if [ "$fresh_status" -ne 0 ]; then
  echo "!! installer failed on a clean machine without codync-host"
  cat "$work/fresh.log"
  exit 1
fi
grep -q 'preflight: failed' "$work/fresh.log" || {
  echo "!! clean-machine preflight did not report the host as not ready"
  cat "$work/fresh.log"
  exit 1
}
grep -q '"strict_workorder": false' "$fresh/.codync/outreach/group_policy.json" || {
  echo "!! fresh install did not create the default policy"
  exit 1
}
if [ -e "$fresh/.local/share/codync-outreach/writing-rules.md" ]; then
  echo "!! fresh install installed writing-rules.md"
  exit 1
fi
echo "  ok   clean machine without codync-host installs and reports preflight not ready"
echo "every migration check passed"
