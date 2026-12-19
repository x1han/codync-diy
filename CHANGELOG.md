# Changelog

## Versioning and tags

- Only root semantic tags are released (`v0.2.0` → `v0.3.0` and so on).
- Components do not get separate git tags; component versions live in `registry.json`.

## Unreleased

- Root integration (`codync-diy` executable + `ops/codync-diy.py`, version 0.3.0):
  - Added `codync-diy sync`: validates `team_profile.json` via
    `bpc.manage validate-profile`, drives `install-on-demand`, optionally `apply`,
    projects `$CODYNC_HOME/outreach/group_policy.json` (managed fields only,
    preserving unrelated fields/groups, with timestamped backup and recorded
    hashes), projects `$CODYNC_HOME/blackboard/team_bindings.json`, and records
    hashes in `$CODYNC_HOME/diy/projections.json`; supports `--dry-run`.
  - Added `codync-diy check`: chains outreach `--preflight`, `bpc.manage
    validate`/`check-live`, `validate-profile`, and profile/projection hash and
    managed-field consistency checks; exit codes 0/1/2; output redacts tokens
    and `$CODYNC_HOME`/repo-root paths (caller-supplied external absolute paths
    may still appear in error messages).
  - `sync` preflights all projection targets (path type, permissions, and
    readability of existing targets, including `diy/projections.json`) and
    backup targets (symlink backup targets are refused with exit 2) before any
    `install-on-demand` side effect, writes outreach/blackboard/state
    transactionally so failures leave no partial projections, and buffers
    per-manifest success lines until the projection transaction commits;
    `sync --dry-run` reports `would_install` from the dry-run install output;
    manifests with `on_demand` entries and no explicit install root fail
    undecidable (exit 2) in `sync`/`check` when the host database is missing or
    unreadable.
  - All sync/check paths are thin subprocess calls (no cross-extension Python
    import) and are covered by offline tests with a temp `CODYNC_HOME`, temp
    SQLite, and mock HTTP host.
- `bpc.manage` 0.2.0:
  - Added `install-on-demand` and read-only `on_demand` installation to
    `<install-root>/bpc.manage/on_demand/<id>.md` (mode 0444) with deterministic
    install-root resolution (`--install-root` > manifest
    `on_demand_install_root` > host bot `config.cwd` > `$CODYNC_HOME/bots/<id>/workspace`),
    symlink/escape/public-repo refusals, and source/target hash verification in
    compiled commands; missing/unreadable source documents exit 2 while
    non-UTF-8 source documents exit 1; compiled `on_demand` pointers now print
    real readable paths instead of dangling `local:`/`builtin:` symbolic
    pointers.
  - Added `rollback --snapshot FILE [--dry-run] [--codync-home] [--state-dir]`
    consuming `bpc.manage/rollback/v1` snapshots: validates snapshot schema,
    UTF-8 encodability, hashes, and `target`/`bot_id` consistency before any
    state directory is created, writes a new pre-restore snapshot, restores
    only via host `POST /api/updateBot`, and verifies readback hash; failures
    never partially write the description and errors carry the new snapshot
    path.
  - Added optional `validate-profile` command and compile option `--install-root`.
  - Team profile Schema upgrade (backward-compatible `bpc.manage/v1` addition):
    optional `organization`, `companies[]` (two-level org model with active
    company match), `members` with `governance_role ∈ {admin, lead, member}`
    and multi-select `capabilities` tags (`worker:*` / `lens:*`), optional
    `outreach` projection block; legacy `admin`/`workers`/`lenses` profiles
    remain valid. Manifest `role` gains `member` (may have empty `includes`,
    auto-prepends a default role template), plus optional `policy` fragment and
    `on_demand_install_root`; `on_demand` id duplicates rejected. Default budget
    `warn_chars` raised to 2600 (`max_chars` remains 3800).
  - Added locked Chinese policy fragment replacement: manifest `policy` must
    reference a locked whole fragment and replaces built-in English
    `hard-red-lines` section; added `examples/shared/policy.md`,
    `examples/on_demand/deep-review.md`, and
    `examples/team_profile.legacy.example.json`; updated schemas, templates,
    examples, README, and SPEC.
  - Documented host-dependency conditions consistently across
    `compatibility.json`, root `README.md`, `extensions/bpc.manage/README.md`,
    and `SPEC.md`: `validate-profile` and `diff --left/--right` are always
    host-independent; `validate`/`build`/`install-on-demand`/`diff --against`
    are host-independent only without `on_demand` entries or with an explicit
    install root; `check-live`/`diff --live`/`apply`/`rollback` always require
    the host runtime. Clarified that rollback `target`/`bot_id` cross-check
    exact-id matching covers any bot record (including deleted, malformed,
    group, or hidden rows), while name matching considers active bots only.
  - Expanded offline unit tests (77 bpc.manage cases plus root sync/check
    cases) and mutation harness seeds (39/39 caught) for on_demand
    install/security and source error classification, rollback
    validation/cross-check, schema upgrade, policy replacement, budget
    defaults, sync projection/backup/readability preflight and transaction,
    and dry-run would_install reporting.
- `blackboard` 0.2.0:
  - Added read-only `core/team_bindings.py` loader for
    `$CODYNC_HOME/blackboard/team_bindings.json` (schema
    `codync-diy/blackboard-bindings/v1`) and `tests/test_team_bindings.py`;
    existing blackboard APIs and files are unchanged.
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
