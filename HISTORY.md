# History

- **2026-12-18 — Consolidated into a self-contained monorepo (v0.2.0).**
  - Folded the frozen outreach component (`codync-outreach` v1.0.0,
    `cfbd9cfb6e9d10132bbd6adfe93bf56ce335d6df`) into `extensions/01-outreach`,
    with its root license, changelog, history, and usage guide (`USAGE.md`).
  - Folded `agent-blackboard` v0.1.0
    (`12df72109c788932e1dbc7d30991e3bfdeb927d4`) into
    `extensions/02-blackboard`; its tests, mutation harness, and benchmark
    assets are now exercised by the root CI workflow.
  - Removed `.gitmodules` and the former `modules/outreach` /
    `modules/blackboard` submodule layout. The v0.1.0 umbrella tag was
    submodule-based and is superseded/broken; v0.2.0 is the supported release.
  - `registry.json` schema_version 2 records in-repo `path`, `version`, `entry`,
    and root-relative `verify` commands; `compatibility.json` records `version`
    and `path` per bundled extension. Root tests and CI now check extension
    paths and the absence of gitlinks/.gitmodules.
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
