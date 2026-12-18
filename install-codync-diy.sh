#!/usr/bin/env bash
# Install the Codync DIY stack.
#
# 1. Print the compatibility matrix from compatibility.json.
# 2. Unless --skip-outreach is given, run the in-repo outreach extension installer.
# 3. Register codync_outreach in Claude Code (~/.claude.json) for each explicit
#    --claude-project and for existing bot workspaces under
#    $CODYNC_HOME/bots/*/workspace.
set -euo pipefail

ALLOW_DOWNGRADE=0
SKIP_OUTREACH=0
CLAUDE_PROJECTS=()

usage() {
  cat <<'USAGE'
Install Codync DIY (compatibility summary, outreach extension, Claude Code MCP
registration).

Usage: bash install-codync-diy.sh [options]

Options:
  --allow-downgrade      Forward --allow-downgrade to the outreach installer
                         (permit migrating from an older installed version).
  --claude-project DIR   Register codync_outreach in Claude Code for DIR.
                         Repeatable. Existing bot workspaces under
                         $CODYNC_HOME/bots/*/workspace are also discovered.
  --skip-outreach        Skip running the outreach extension installer. Intended
                         for isolated testing of the packaging layer; only the
                         Claude Code registration is applied.
  -h, --help             Show this help and exit.

Environment:
  PYTHON                 Python 3 interpreter to use (default: python3)
  CODYNC_HOME            Codync host home (default: $HOME/.codync)
  CODYNC_PORT            Codync host API port (default: 19222)
USAGE
}

while [ "$#" -gt 0 ]; do
  case "$1" in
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

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
COMPAT_JSON="$ROOT/compatibility.json"
REGISTER_PY="$ROOT/ops/register-claude-mcp.py"
OUTREACH_INSTALL="$ROOT/extensions/01-outreach/ops/install-codync-outreach-mcp.sh"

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
            "  module %s: version=%s path=%s"
            % (
                module_id,
                details.get("version", "?"),
                details.get("path", "?"),
            )
        )
        for requirement in details.get("requirements", []):
            print("    * %s" % requirement)
    behavior = data.get("installer_behavior")
    if behavior:
        print("  installer_behavior: %s" % behavior)


main(sys.argv[1])
PYEOF

if [ "$SKIP_OUTREACH" -eq 0 ]; then
  if [ ! -f "$OUTREACH_INSTALL" ]; then
    echo "  !! missing outreach extension installer: $OUTREACH_INSTALL" >&2
    echo "     checkout is missing the extension; re-clone the repo or run: git checkout -- extensions/01-outreach" >&2
    exit 1
  fi
  echo "== Installing outreach extension =="
  outreach_args=()
  if [ "$ALLOW_DOWNGRADE" -eq 1 ]; then
    outreach_args+=(--allow-downgrade)
  fi
  if ! bash "$OUTREACH_INSTALL" "${outreach_args[@]}"; then
    echo "  !! outreach extension installer failed" >&2
    exit 1
  fi
else
  echo "== Skipping outreach extension installer (--skip-outreach) =="
fi

# Collect explicit project directories plus existing auto-discovered bot
# workspaces. Never auto-register $HOME itself.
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
