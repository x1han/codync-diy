# Changelog

All notable changes to agent-blackboard are documented here.

## [v0.2.0] - 2026-12-19

### Added

- `core/team_bindings.py`: read-only loader for `$CODYNC_HOME/blackboard/team_bindings.json`
  (schema `codync-diy/blackboard-bindings/v1`) projected by root `codync-diy sync`;
  exposes `load_team_bindings`, `member_entry`, `members_for_blackboard_role`, and
  `lens_bindings`. Missing file returns `None`; malformed content raises
  `TeamBindingsError`. Standard library only, no cross-extension imports.
- `tests/test_team_bindings.py` covering missing/valid/malformed bindings and queries.

## [v0.1.0] - 2026-12-18

### Added

- `core/schemas/state.schema.json` (1.0.0) and `core/schemas/history-event.schema.json` (1.0.0).
- Full MVP implementation: `core/errors.py`, `core/validation.py`, `core/brief.py`,
  `core/circuit_breaker.py`, `core/board.py`, `core/gate_runner.py`, `core/dispatcher.py`.
- Adapters: `adapters/base.py`, `adapters/cli_adapter.py`,
  `adapters/codync_outreach_adapter.py` (at-most-once ledger, `DeliveryUncertain`).
- Single-level parent/child tasks with immutable `parent_task_id`/`child_task_ids`,
  child ID reservation under `_create.lock`, parallel child execution, deterministic
  single-repository fan-in merge, and idempotent `CHILD_BLOCKED` propagation.
- Default board root resolution (`AGENT_BLACKBOARD_PROJECT` / derived cwd project under
  `~/.agent-blackboard/boards/`), rejecting board roots inside the task repository.
- At-most-once terminal notification with pending state surviving restarts.
- Tests (`tests/test_blackboard.py`, 36 cases), mutation suite
  (`tests/mutation-blackboard.py`, 12/12 caught), CI workflow, profile, `.gitattributes`,
  `.gitignore`.
- Dual-repo benchmark harness (`benchmarks/`) with deterministic seed repos, a Claude CLI
  worker for developer/verifier roles, parallel board arm, single-session baseline arm, and
  release-gate result JSON (`benchmarks/dual-repo-2026-12-18.json`).

### Changed

- `schema/spec.schema.json` bumped to 1.1.0 (`$id`/`schema_version`) with optional,
  mutually exclusive `parent_task_id` and `child_task_ids`.
- `core/board-state-machine-spec.md` updated to v3: `consecutive_failures` renamed to
  `failed_rounds` everywhere, parent/child rules, `CHILD_BLOCKED` event, default board root,
  isolation trust statement, retry keeps `last_verdict` pointing at the failure verdict while
  `active_artifact` clears, and multi-repo guidance (separate top-level tasks; MVP fan-in is
  single-repo shared `repo_root`/`base_commit`).

### Fixed / Hardened

- Spec restore from authoritative history snapshot on missing/tampered `spec.json`.
- Torn-tail history truncation with rebuild; middle corruption, hash mismatch, and
  `state.json` ahead of history fail closed with `IntegrityError`.
- Strict path rules (no absolute paths, drives, backslashes, `..`, `.` except cwd,
  empty segments), log path symlink-escape checks, frozen-boundary rename both-side checks.
- Gate exit normalization (0/1/2 preserved; other/timeout to BLOCK; infra errors to
  UNDECIDABLE), process-group timeout kill, append-only per-attempt logs with sha256.
- Dispatcher strips `artifact.summary` before passing the artifact to verifier adapters and
  escalates malformed/exception-raising verifier results to `BLOCKED_FOR_HUMAN` instead of
  leaving the task stuck in `VERIFYING`.
- External Spec/Artifact/Verdict timestamp regexes tightened to strict UTC
  `YYYY-MM-DDTHH:MM:SSZ`, matching runtime and state/history schemas.

## [v2.0.0] - 2026-12-18

- Initial review deliverable: 3 JSON Schemas (Spec/Artifact/Verdict) and
  `core/board-state-machine-spec.md` v2 (design only, no implementation).
