# Changelog

## Versioning and tags

- Only root semantic tags are released (`v0.2.0` → `v0.3.0` and so on).
- Components do not get separate git tags; component versions live in `registry.json`.

## Unreleased

- Implemented the `extensions/bpc.manage` compiler: stdlib-only
  `scripts/bpc_manage.py` with `validate`, `build`, `diff`, `check-live`, and
  `apply`; deterministic rendering, locked-section/override rules, variable
  whitelist fail-closed checks, 3800-character hard cap, controlled rejection
  of symlink-loop paths and non-UTF-8-encodable JSON strings, and read-only
  live drift checks. `apply` writes only through host `updateBot`, saves a
  local rollback snapshot before writing, and verifies the stored hash on
  readback.
- Added offline unittest suite and mutation harness under
  `extensions/bpc.manage/tests/`; registered `bpc.manage` in `registry.json`
  and `compatibility.json`; added a `bpc.manage` test step to the existing CI
  test job and a separate mutation job, and updated root README/tests.

## 0.2.0 — 2026-12-18

- Consolidated both components into one self-contained monorepo:
  - `extensions/outreach` now contains the outreach extension code, templates,
    installer, tools, tests, mutation harness, README, and usage guide (provenance:
    `codync-outreach` v1.0.0, commit
    `cfbd9cfb6e9d10132bbd6adfe93bf56ce335d6df`). Former root `README.md` is preserved
    as `USAGE.md`; `LICENSE`, `CHANGELOG.md`, and `HISTORY.md` are copied alongside.
  - `extensions/blackboard` now contains the blackboard component
    (`core/`, `adapters/`, `benchmarks/`, `profiles/`, `schema/`, `tests/`, `docs/`,
    `README.md`, `LICENSE`, `CHANGELOG.md`, `HISTORY.md`; provenance:
    `agent-blackboard` v0.1.0, commit
    `12df72109c788932e1dbc7d30991e3bfdeb927d4`). Its former standalone CI jobs run
    from the root workflow.
- Removed all submodules and the `.gitmodules` file; the former submodule paths
  `modules/outreach` and `modules/blackboard` are gone. The old v0.1.0 umbrella tag
  used the submodule layout and is superseded/broken; use v0.2.0.
- Rewrote `registry.json` (schema_version 2) as an in-repo extension registry using
  `path`, `version`, `entry`, `layer`, `frozen`, `tested_hosts`, and root-relative
  `verify` commands; removed `repo`, `submodule`, `pinned_tag`, and `pinned_commit`.
- Updated `compatibility.json` module entries to `version` / `path` / `requirements`
  and documented that the bundled extensions require no submodules.
- Updated `install-codync-diy.sh`: delegates to
  `extensions/outreach/ops/install-codync-outreach-mcp.sh`, prints component
  `version` / `path` in the compatibility summary, and reports a missing extension
  checkout with re-clone or `git checkout -- extensions/outreach` guidance.
- Updated root tests and CI for the monorepo: extension path and no-gitlink checks,
  full-tree text hygiene and sanitization gates, blackboard unit/mutation jobs, and
  outreach unit/installer-migration/mutation jobs.
- Rewrote README/HISTORY for the monorepo layout; retained root and component licenses.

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
