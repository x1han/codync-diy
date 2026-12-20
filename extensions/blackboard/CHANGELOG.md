# Changelog

All notable changes to agent-blackboard are documented here.

## [v0.5.0] - 2026-12-20

### Changed

- Extracted shared `core/` primitives to repository root: `core/profile.py`
  (canonical team-profile validator), `core/storage.py` (atomic write,
  Py3.14-safe symlink-loop resolution, file locks), and `core/protocol.py`
  (exit codes, briefs, self-review marker verification). Blackboard
  `core/team_profile.py`, `core/storage.py`, `core/protocol.py`, and
  `core/brief.py` are now compatibility facades over those root modules.
- Self-review bundle validation now requires both `exit_code == 2` and a
  verified persisted `lens-self-review` marker output (path inside task dir,
  sha256 match, JSON exit_code=2 with marker defect); forged exit-2 outputs are
  rejected.
- Terminal high-speed briefs include the spec title and 8-character commit SHA
  when available, while preserving the exact legacy brief format when neither
  is provided.

### Tests

- Added coverage for title/short-SHA terminal briefs and updated mutation
  harness targets for the relocated shared modules.

## [v0.4.0] - 2026-12-19

### Added

- `core/team_bindings.py`: read-only loader for `$CODYNC_HOME/blackboard/team_bindings.json`
  (schema `codync-diy/blackboard-bindings/v1`) projected by root `codync-diy sync`;
  exposes `load_team_bindings`, `member_entry`, `members_for_blackboard_role`, and
  `lens_bindings`. Missing file returns `None`; malformed content raises
  `TeamBindingsError`. Standard library only, no cross-extension imports.
- `tests/test_team_bindings.py` covering missing/valid/malformed bindings and queries.
- `core/team_profile.py` consuming the repository-root shared
  `schemas/team-profile.schema.json` and shared examples
  (`schemas/examples/team_profile.example.json`,
  `schemas/examples/team_profile.legacy.example.json`): strict validation of the
  single `bpc.manage/v1` profile (organization/company/companies/members or
  legacy admin/lead/workers/lenses, `blackboard` block, governance admin/lead,
  workers, lenses, transport booleans must be false, globally unique
  role/member identifiers, strict JSON duplicate-key rejection), default
  profile path `~/.codync/diy/team_profile.json`, runtime normalization
  (`codync.blackboard/team-profile-runtime/v1`), identity validation, role
  lookup, and commander-first action authorization (every task-level
  `LEAD_ACTIONS` including `terminal_brief` hard-checks
  `actor_id == control["commander_id"]` when `control` is supplied; only
  admin emergency control-plane actions `force_cancel` /
  `emergency_supersede` are exempt).
- `gate_git_metadata` optional Spec boolean (default `false`): default gate
  sandbox stays `.git`-free; when true `GateRunner` initializes only a fresh
  single-commit synthetic `.git` for the full snapshot tree (including files
  matched by `.gitignore`), with no host history,
  remotes, or blackboard paths and never mounting the host repository `.git`.
- `core/task_control.py`: per-task `collab/marker.json` + `control.json` with
  hash-chained `control-history.jsonl`; lifecycle operations, commander
  handoff, supersede/cancel coordination, cancellation fence helpers,
  board/control reconciliation and terminal mirroring, POSIX process-tree
  tracking/termination with start-time/token identity checks.
- `core/lenses.py`: strict lens/defect/output/bundle validation, deterministic
  patch path derivation and boundary/frozen checks, deterministic git worktree
  patch application with commit identity and cleanup, parallel `LensRunner`
  with fresh `git archive` sandboxes, per-lens output reuse, and review bundle
  persistence. Runtime self-review guards reject lens output whose
  `session_id` equals the producer session or whose lens bot equals the
  artifact producer, and synthetic error sessions never collide with
  `producer_session_id`. Added explicit `merge_patch_back` (clean target
  worktree check, branch/commit validation, fast-forward only, idempotent
  already-merged result, never `reset --hard`) and `gc_patch_branches`;
  `core/patch_maintenance.py` exposes `merge-back` / `gc-branches` CLI.
- `core/collaboration.py`: `HighSpeedRunner` / `run_high_speed_task` with
  commander enforcement, developer feedback from prior bundles, gate/review
  cycling, direct-patch artifact revision, phase-based crash recovery,
  single-pass lens execution per artifact, and at-most-once terminal brief
  delivery. `DONE` results carry `final_artifact`
  (`artifact_id`/`commit_sha`/`branch`/`repo_root`); auto merge-back is opt-in
  via `auto_merge_back=True` + `merge_back_target` and no longer resets or
  cleans any worktree implicitly.
- `AuthorizationError` in `core/errors.py`; optional `actor_id` propagation
  through Board mutations and `GateRunner`.
- `ARTIFACT_REVISED` history event and `history-event.schema.json` 1.1.0;
  `Board.revise_artifact` in `VERIFYING`, cancellation fence checks on Board
  mutations, and fail-closed control authorization for controlled tasks.
- `format_brief(..., max_chars=...)` support for profile-configured terminal
  brief limits up to 150 code points (default output unchanged).
- CLI adapter `lens_cmd`, `process_tracker`, subprocess token environment,
  timeout process-tree cleanup, and durable outbox/command notification dedupe.
- Collaboration test suite (`tests/test_collaboration.py`) and additional
  mutation cases.

### Changed

- `core/board-state-machine-spec.md` documents the generalized collaboration
  layer, collaboration files, revised artifact transition, and recovery rules.
- Existing legacy tasks without collaboration marker/control keep their
  previous behavior; controlled tasks fail closed on missing or corrupt
  control state.

### Fixed

- Collab marker/control `task_id` must match the task directory; cross-task
  copies fail closed instead of authorizing dispatch.
- Control updates persist `control.json` before appending `control-history.jsonl`;
  crash gaps/fences reconcile in load/get without bricking recoverable tasks.
- Supersede retries initialize/link the new task control idempotently, parent
  reconciliation requires explicit authorization on controlled tasks, and
  `create_task` checks parent cancellation fences.
- Team-profile schema/runtime validation rejects dot segments, path escapes,
  and identifier whitespace/control characters; lens review status prioritizes
  exit2 over exit1; process-tree termination verifies pgrp/start-time before
  `killpg`.
- CLI `notify_cmd` is tracked/tokenized and records the ledger only after
  success; Board commit failures roll back task files; lens patch paths/branches
  fail closed on invalid UTF-8/branch names; quiet mode still delivers the
  terminal brief.
- Multi-task lock ordering is a global parent-first lexicographic topological
  order, preventing concurrent supersede deadlocks; commander authorization is
  uniform: when a control document is supplied every task-level lead action
  (including `terminal_brief`) requires the actor to equal the current
  `commander_id`, closing both stale-lead double command after handoff and the
  admin `terminal_brief` bypass before any handoff. Only admin emergency
  control-plane actions (`force_cancel` / `emergency_supersede`) are exempt.
- Controlled-task board read methods and `load_control_optional` are pure (no
  control/history writes, no process kills); legacy tasks without control keep
  their previous compatibility behavior. Explicit control get/mutations
  reconcile history, fences, and tracked processes. Terminal `mark_notified`
  falls back to the current commander when `terminal_commander_id` is null.
- Quiet mode (`boss_active=false` / `quiet_when_human_away=true`) suppresses
  process/progress messages but still delivers exactly one terminal brief for
  `DONE` / `BLOCKED_FOR_HUMAN` within the configured <=150-char limit.
- Review bundles validate task-directory/round identity, profile lens ids/modes,
  artifact/commit/snapshot identity, and `phase.bundle_path` candidates load
  exactly the verified file; revised artifact re-gates require a passing bundle.
- Supersede rejects conflicting CANCELLED fences, orphan control history fails
  closed, lens identifiers reject whitespace/control characters, and a public
  admin-authorized idempotent `cancel_task` API now coordinates fence,
  termination, control status, and history.
- Rework feedback validates the previous round bundle against its artifact
  (artifact id, commit sha, snapshot sha), and phase bundle loading requires a
  matching `bundle_sha256` binding.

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
