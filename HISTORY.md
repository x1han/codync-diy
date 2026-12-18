# History

- **2026-12-18 — Umbrella skeleton created.** `codync-diy` was initialized as the
  umbrella assembly repo for the Codync extension ecosystem.
  - `x1han/codync-outreach` is kept as a standalone MIT repo and frozen at
    `v1.0.0` (`cfbd9cfb6e9d10132bbd6adfe93bf56ce335d6df`); its README points to
    this umbrella.
  - The umbrella pins it as `modules/outreach` at that exact commit, and pins
    `x1han/agent-blackboard` `v0.1.0`
    (`12df72109c788932e1dbc7d30991e3bfdeb927d4`) as `modules/blackboard`.
  - `install-codync-diy.sh` and `ops/register-claude-mcp.py` add the unified
    packaging layer: compatibility matrix printing, outreach installer
    delegation, and idempotent Claude Code MCP registration in `~/.claude.json`.
  - Historical 5.0.0-era script copies under `codync/scripts` and
    `s2a-deploy/scripts` were marked read-only references via
    `HISTORICAL-OUTREACH.md`; they are not run or deployed from.
