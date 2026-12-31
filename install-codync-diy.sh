#!/usr/bin/env bash
# Install the Codync DIY stack.
#
# 1. Print the compatibility matrix from compatibility.json.
# 2. The legacy in-repo outreach extension and its Claude Code codync_outreach
#    MCP registration are retired and skipped by default. They run only when
#    --enable-retired-outreach is explicitly passed.
set -euo pipefail

ALLOW_DOWNGRADE=0
ENABLE_RETIRED_OUTREACH=0
SKIP_OUTREACH=0
CLAUDE_PROJECTS=()

usage() {
  cat <<'USAGE'
Install Codync DIY (compatibility summary; retired outreach is skipped by
default).

Usage: bash install-codync-diy.sh [options]

Options:
  --enable-retired-outreach
                         Run the legacy retired outreach extension installer
                         and register codync_outreach in Claude Code (~/.claude.json).
                         Not recommended for production: outreach is retired and
                         replaced by Codync 2.66.1 native send_message + rounds +
                         publish_artifact.
  --allow-downgrade      Forward --allow-downgrade to the legacy outreach
                         installer. Requires --enable-retired-outreach.
  --claude-project DIR   With --enable-retired-outreach, register codync_outreach
                         in Claude Code for DIR. Repeatable. Existing bot
                         workspaces under $CODYNC_HOME/bots/*/workspace are also
                         discovered.
  --skip-outreach        Deprecated no-op: retired outreach is skipped by default.
                         Conflicts with --enable-retired-outreach.
  -h, --help             Show this help and exit.

Environment:
  PYTHON                 Python 3 interpreter to use (default: python3)
  CODYNC_HOME            Codync host home (default: $HOME/.codync)
  CODYNC_PORT            Codync host API port (default: 19222)
USAGE
}

while [ "$#" -gt 0 ]; do
  case "$1" in
    --enable-retired-outreach)
      ENABLE_RETIRED_OUTREACH=1
      shift
      ;;
    --allow-downgrade)
      ALLOW_DOWNGRADE=1
      shift
      ;;
    --skip-outreach)
      SKIP_OUTREACH=1
      shift
      ;;
    --claude-project)
      if [ "$#" -lt 2 ] || [ -z "$2" ]; then
        echo "  !! --claude-project requires a directory" >&2
        usage >&2
        exit 2
      fi
      CLAUDE_PROJECTS+=("$2")
      shift 2
      ;;
    --claude-project=*)
      value="${1#*=}"
      if [ -z "$value" ]; then
        echo "  !! --claude-project requires a directory" >&2
        usage >&2
        exit 2
      fi
      CLAUDE_PROJECTS+=("$value")
      shift
      ;;
    -h|--help)
      usage
      exit 0
      ;;
    *)
      echo "  !! unknown argument: $1" >&2
      usage >&2
      exit 2
      ;;
  esac
done

if [ "$SKIP_OUTREACH" -eq 1 ] && [ "$ENABLE_RETIRED_OUTREACH" -eq 1 ]; then
  echo "  !! --skip-outreach conflicts with --enable-retired-outreach" >&2
  exit 2
fi
if [ "$ALLOW_DOWNGRADE" -eq 1 ] && [ "$ENABLE_RETIRED_OUTREACH" -eq 0 ]; then
  echo "  !! --allow-downgrade requires --enable-retired-outreach (retired outreach is skipped by default)" >&2
  exit 2
fi
if [ "$SKIP_OUTREACH" -eq 1 ]; then
  echo "  warning: --skip-outreach is deprecated and now a no-op; retired outreach is skipped by default" >&2
fi

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
COMPAT_JSON="$ROOT/compatibility.json"
REGISTER_PY="$ROOT/ops/register-claude-mcp.py"
OUTREACH_INSTALL="$ROOT/extensions/outreach/ops/install-codync-outreach-mcp.sh"

# Verify the repo root looks complete before doing anything.
for required in "$COMPAT_JSON" "$REGISTER_PY" "$ROOT/registry.json"; do
  if [ ! -f "$required" ]; then
    echo "  !! not a complete codync-diy repo root: missing $required" >&2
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
  echo "  !! python3 is missing or PYTHON does not resolve to an executable" >&2
  exit 1
fi

CODYNC_HOME="${CODYNC_HOME:-$HOME/.codync}"
CODYNC_PORT="${CODYNC_PORT:-19222}"
SERVER="$HOME/.local/bin/codync-outreach-mcp.py"
export CODYNC_HOME CODYNC_PORT

echo "== Codync DIY compatibility matrix =="
"$PYTHON_BIN" - "$COMPAT_JSON" <<'PYEOF'
import json
import sys


def main(path):
    with open(path, "r", encoding="utf-8") as handle:
        data = json.load(handle)
    host = data.get("host", "codync-host")
    print("  runtime: %s" % data.get("supported_runtime", "unknown"))
    for item in data.get("tested", []):
        print(
            "  tested: %s %s [%s] verified_at=%s"
            % (
                host,
                item.get("version", "?"),
                item.get("status", "?"),
                item.get("verified_at", "?"),
            )
        )
        notes = item.get("notes")
        if notes:
            print("    notes: %s" % notes)
    modules = data.get("modules", {})
    for module_id, details in modules.items():
        print(
            "  module %s: version=%s path=%s%s"
            % (
                module_id,
                details.get("version", "?"),
                details.get("path", "?"),
                " status=%s" % details.get("status")
                if details.get("status")
                else "",
            )
        )
        for requirement in details.get("requirements", []):
            print("    * %s" % requirement)
    behavior = data.get("installer_behavior")
    if behavior:
        print("  installer_behavior: %s" % behavior)


main(sys.argv[1])
PYEOF

if [ "$ENABLE_RETIRED_OUTREACH" -eq 0 ]; then
  echo "== Skipping retired outreach extension installer and codync_outreach registration =="
  echo "  outreach: retired/archived 2026-12-30; use --enable-retired-outreach to run legacy install+registration"
  echo "  replacement: Codync 2.66.1 native send_message + rounds + publish_artifact"
  echo "Done."
  exit 0
fi

if [ ! -f "$OUTREACH_INSTALL" ]; then
  echo "  !! missing outreach extension installer: $OUTREACH_INSTALL" >&2
  echo "     checkout is missing the retired extension; re-clone the repo or run: git checkout -- extensions/outreach" >&2
  exit 1
fi
echo "== Installing retired outreach extension (--enable-retired-outreach) =="
outreach_args=()
if [ "$ALLOW_DOWNGRADE" -eq 1 ]; then
  outreach_args+=(--allow-downgrade)
fi
if ! CODYNC_ENABLE_RETIRED_OUTREACH=1 bash "$OUTREACH_INSTALL" "${outreach_args[@]}"; then
  echo "  !! outreach extension installer failed" >&2
  exit 1
fi

# Legacy Claude Code MCP registration path (explicit opt-in only).
PROJECTS=()
for project in "${CLAUDE_PROJECTS[@]+"${CLAUDE_PROJECTS[@]}"}"; do
  PROJECTS+=("$project")
done

shopt -s nullglob
for workspace in "$CODYNC_HOME"/bots/*/workspace; do
  if [ -d "$workspace" ]; then
    PROJECTS+=("$workspace")
  fi
done
shopt -u nullglob

if [ "${#PROJECTS[@]}" -eq 0 ]; then
  echo "  warning: no Claude Code project directories found; skipped Claude Code MCP registration." >&2
  echo "  hint: pass --claude-project DIR or create $CODYNC_HOME/bots/<bot>/workspace" >&2
  echo "Done."
  exit 0
fi

echo "== Registering codync_outreach in Claude Code =="
register_args=(
  --server "$SERVER"
  --python "$PYTHON_BIN"
  --codync-home "$CODYNC_HOME"
  --port "$CODYNC_PORT"
)
for project in "${PROJECTS[@]}"; do
  register_args+=(--project "$project")
done
if ! "$PYTHON_BIN" "$REGISTER_PY" "${register_args[@]}"; then
  echo "  !! Claude Code MCP registration failed" >&2
  exit 1
fi

echo "== Summary =="
echo "  python: $PYTHON_BIN"
echo "  server: $SERVER"
echo "  CODYNC_HOME: $CODYNC_HOME"
echo "  CODYNC_PORT: $CODYNC_PORT"
echo "  Claude Code projects: ${#PROJECTS[@]}"
echo "Done."
