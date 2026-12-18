# Changelog

## 0.1.0 — 2026-12-18

- Initial umbrella repo: submodule `modules/outreach` pinned to
  `x1han/codync-outreach` `v1.0.0` (`cfbd9cfb6e9d10132bbd6adfe93bf56ce335d6df`)
  and submodule `modules/blackboard` pinned to `x1han/agent-blackboard` `v0.1.0`
  (`12df72109c788932e1dbc7d30991e3bfdeb927d4`).
- Added `registry.json` (schema + module registry) and `compatibility.json`
  (tested `codync-host` 2.64.3 matrix).
- Added `install-codync-diy.sh`: prints compatibility summary, delegates to the
  outreach installer, registers `codync_outreach` for Claude Code projects.
- Added `ops/register-claude-mcp.py`: stdlib-only, canonical project keys,
  backup + atomic write + idempotent rerun for `~/.claude.json`.
- Added stdlib unittest suite and GitHub Actions CI (Ubuntu, Python 3.12).
- Added MIT license, README, HISTORY, and `.gitattributes` LF policy.
