# Changelog

## Versioning and tags

- Only root semantic tags are released (`v0.2.0` → `v0.3.0` and so on).
- Components do not get separate git tags; component versions live in `registry.json`.

## 0.8.0 — 2026-12-31

- Hardening release merging the v0.7.1 maintenance calibration with
  `extensions/comm.manage` 0.2.0:
  - `doctor --audit-io` `main_chat_heavy_exec` `write_ops` calibration: ignore
    exact `/dev/null` redirects (`2>/dev/null`, `>/dev/null`, `&>/dev/null`) and
    `2>&1`, and classify read-only `git tag` forms (`-l`/`--list`/`-n`/`--contains`/
    `--points-at`/`--format`/`--sort`/`--verify`) as non-mutating while keeping
    real redirects and tag creation/deletion as write ops; table-driven tests
    and mutation coverage added.
  - `doctor` reports `wt.manage` external-project findings (code 1) as
    `[WARN] wt.manage` advisory without failing default exit code; new
    `--strict-wt` restores blocking FAIL behavior; `wt.manage` diagnostic/tool
    errors (code 2) remain blocking. `--strict-wt` help documents the advisory
    default.
  - Archived `extensions/outreach/ops/install-codync-outreach-mcp.sh` now
    requires exact `CODYNC_ENABLE_RETIRED_OUTREACH=1` (guard runs before arg
    parsing; refusal exits 2 with no side effects); `install-codync-diy.sh`
    injects the env var only in the explicit `--enable-retired-outreach`
    branch; legacy profile `outreach` block validation remains, stale
    `outreach-only` docstrings and USAGE examples updated.
  - `extensions/comm.manage` 0.2.0 (L6 communication interceptor): hardening
    of the zero-forwarding Claude Code `PreToolUse` guard for Codync 2.66.1
    native `mcp__chat__send_message` / `mcp__chat__add_task`:
    - Rule 3 handles are lightweight syntactic checks only (no disk existence
      check); only Rule 1 `[file-fallback]` verifies an existing regular file +
      SHA-256, and fallback paths are not restricted to the bot workspace
      (`/tmp`, `$CODYNC_HOME/shared/inbox/` valid). Rule 3 `send_message`
      structured delegation now detects quoted `task_id` keys (`"task_id":`,
      `'task_id':`, `"taskId":`, `task_id=`), parses balanced embedded JSON
      objects (string/escape-aware, recursive, decoded escaped paths), rejects
      placeholder/empty `task_id`, non-meaningful goals and missing handles,
      and fails closed on malformed JSON with a quoted `task_id`.
    - Rule 2 `thread:` targets resolve ownership read-only from
      `$CODYNC_HOME/codync.db` through `core/host.py`
      `resolve_thread_owner` (`thread_archive`, `parked_threads`, `bots`;
      group evidence authoritative), then apply the same MBE role-routing and
      cross-group rules as `bot:`/`group:`. Unresolved/ambiguous/malformed
      ownership fails closed unless the caller owns the thread or the text has
      an explicit escalation marker; known cross-group threads have no
      escalation bypass.
    - `hook run` hardening: Claude Code Hooks block only on `exit 2`;
      all `CommError` and unexpected `Exception` during `hook run` become
      sanitized single-line stderr `exit 2` with no traceback and no leaked
      exception text; subprocess probes added.
    - Rule 4 defaults now `cooldown_seconds=0.0`, `dedupe_window_seconds=60.0`,
      `rate_window_seconds=60.0`, `max_calls_per_window=12`; optional
      `team_profile.json` `comm` block (schema + `core/profile.py` allowlist/
      validation on both runtime return paths) overrides defaults and explicit
      CLI flags override the profile. Rule 4 counts calls that passed the hook,
      not confirmed host enqueue, with no host-result writeback.
    - Hook ops: `hook install` embeds `--codync-home <resolved absolute path>`
      and writes a 0600 timestamped backup via `atomic_exclusive_backup` before
      modifying existing settings (no backup when new/unchanged); new
      `hook uninstall` removes only comm.manage PreToolUse entries while
      preserving AM `am hook-dispatch`/other hooks and config (idempotent,
      backup before write); read-only `hook status` verifies installed script
      path, `--bot` profile key, loadable `--profile`/`--manifests-dir`, and
      matching `--codync-home`, reporting `problems` with exit 1 when
      missing/invalid.
    - Minimal best-effort block-count audit at
      `$CODYNC_HOME/comm.manage/audit.log` (0600 file, 0700 dir, `O_APPEND`,
      no symlink following, single JSONL line with only
      `ts`/`caller`/`rule`/`blocked`; no message text/targets/payload; failures
      never change decisions or emit tracebacks).
    - Docs/CI/tests: `comm.manage` SPEC/README v0.2.0, `comm hook` CI smoke and
      comm.manage unit + mutation jobs, wheel content check, 33 offline unit
      tests and 59/59 mutation coverage.
  - Test/mutation debt: added `MIRROR_IGNORED_FIELDS` widening mutant,
    strengthened `sync` no-write-outreach tests (fresh home and existing legacy
    policy mtime/bytes/no-bak), added wt hook preservation/idempotence mutants,
    and fixed stale fixture wording in bpc.manage tests.

## 0.7.0 — 2026-12-30

- Codync 2.66.1 native collaboration adaptation and legacy outreach retirement:
  - Integrated branch `feat/mentioned-delegation-intake` (intake sync
    command/timer/latest checks and board intake wiring).
  - `extensions/outreach` is retired/archived 2026-12-30: replaced by native
    `send_message` + `rounds` + `publish_artifact`. Registry/compatibility keep
    historical metadata with `status=retired`, `retired=true`; README banner
    says do not patch/reinstall; active modules tested against `codync-host
    2.66.1` (outreach keeps historical 2.64.3 tested host).
  - Installer skips the outreach installer and Claude MCP `codync_outreach`
    registration by default and never modifies `~/.claude.json`; only
    `--enable-retired-outreach` restores the legacy path. `--skip-outreach` is
    a deprecated no-op warning; `--allow-downgrade` requires the enable flag;
    conflicting skip+enable exits 2; help/tests cover all paths.
  - Root `sync` no longer reads, backs up, or writes
    `$CODYNC_HOME/outreach/group_policy.json`: it prints
    `[skipped] outreach (retired)` and records `{"retired": true}`. `check`
    skips outreach hash/preflight and only prints the retired line.
    `doctor` replaces outreach preflight with a read-only local host check
    (`load_token` + loopback TCP connect) and reports the retired timer
    `codync-outreach-deliver.timer` as `[retired/skipped]` unless unexpectedly
    active, while keeping `intake-timer` and `intake-latest` checks. `init`
    no longer creates an outreach directory; `status` prints `outreach=retired`.
  - `doctor --audit-io` metric 6 replaces `unanswered_agent_mentions` with
    `stray_bot_mentions`: flags active non-thread group agent entries that
    mention group members unless exempted by a same-turn/author/group
    `kind='tool'` native `send_message` entry (title/tool-name/string-or-JSON
    input variants) or a valid native `data.request` envelope on the agent row
    (live 2.66.1 request-relay shape). Different turns/authors/groups do not
    exempt; malformed request data does not exempt; output remains
    privacy-safe (`ok count=0` / `WARN count=N seqs=...`). Core tests and
    mutation harness updated.
  - `bpc.manage` role templates updated for the 2.66.1 contract: removed
    `governance.mentioned_reply` and retired `message_bot`; added
    `governance.send_message`, `governance.collab`, `governance.last_tagged`
    with exact bodies; `governance.closeout` and `GOVERNANCE_SCOPES` now use
    `private chat`; kept `governance.worktree`, lens `--mode verify --ref
    <sha>`, main-chat >15s/>500-char/>1600-byte rules, and compiled budget
    warn 2000/max 3800 with all four templates <=2000 chars and bytes.
    Docs/SPEC/schema/tests updated; blackboard docs note native
    `send_message`/`add_task` contract and generic legacy bridge only.
  - `intake sync --dry-run` added: validates home/group/state/LATEST/
    bootstrap exactly like real sync and scans DB read-only, prints
    `would_archive` / `would_skip` and summary
    `scanned/would_archive/skipped/last_seq`, returns 0, creates no
    directories/locks/state/LATEST/archives and changes no modes/mtimes;
    invalid args/state/symlinks/bad JSON still fail closed.
  - Host mirror comparison ignores Codync 2.66.1 dormant-mirror lag fields
    `agentMessaging`, `cacheWarming`, `idleCompaction`, `limits` (upstream
    `follow` only syncs running rows, so dormant group mirrors can lag until
    their next turn), while other config drift still fails closed; bpc tests
    and mutation seeds cover this. CI installed-wheel smoke version assertion
    bumped to `codync-diy 0.7.0`.
  - Version bump to 0.7.0 in `pyproject.toml`, `core/projection.py`,
    `registry.json`, `compatibility.json`, docs/tests; root README updated for
    retired outreach, 2.66.1 rules, retired timer/intake checks,
    `stray_bot_mentions`, and intake dry-run.

## 0.6.6 — 2026-12-27

- Align `wt.manage` AM warning/status handling with real AM 0.6.2/v0.7
  payloads and harden verify close safety:
  - `wt open` parse attach results with a dedicated `_am_attach_check_json`
    parser: structured rc0/1 non-mount warnings (`unsupported_local`/`skipped`
    hosts and `git_hook`, top-level `warnings`, embedded doctor `exit_code=1`
    notes) are deduplicated into open JSON `warnings`; rc2, malformed/non-object
    JSON, invalid/boolean `exit_code`, host or `git_hook` mount failures, and
    embedded doctor `exit_code=2` roll back and clean created
    worktree/branch/lease. AM v0.6.2 open no longer calls an extra `doctor`;
    no-attach doctor fallback and `worktree check-close` keep strict
    `_am_check_json`.
  - `wt close` AM v0.6.2 `status` fallback uses a dedicated `_am_status_check`
    topology parser: rc0/1 accepted without downgrading process rc (rc1 + JSON
    `exit_code=0` still enforced), every worktree entry must be an object with
    non-empty string `path`, exactly one realpath match for the current
    worktree, and boolean `bare`/`prunable`/`clean`/`unlanded`; blocking flags
    exit 1 and malformed/missing topology/entries/fields exit 2.
  - Verify close now always enforces detached HEAD equal to lease `base_sha`
    before AM/no-AM eligibility checks; mismatches exit 1 with `--abort`
    guidance and `--abort` explicitly discards detached commits. AM v0.6.2
    verify remains detached-only and cannot enforce readonly; enforced readonly
    requires AM v0.7.0+.
  - Docs synced (`extensions/wt.manage/README.md`, root `README.md`,
    `compatibility.json`) for attach warnings, status topology validation,
    verify base_sha guard, and version 0.6.6.
- Tests cover structured attach warnings/rollbacks, process/JSON exit-code
  mismatches, mount failures and cleanup, status rc0/1 topology validation
  failures/blocks, and verify close guards across no-AM/AM 0.6.2/AM 0.7;
  mutation harness expanded to 18 mutants (18/18 caught).

## 0.6.5 — 2026-12-27

- Align `wt.manage` with real `AM v0.6.2` and the accepted AM v0.7.0
  contracts:
  - `wt open` probes `am attach --help`; v0.7+ calls
    `am attach --repo <dest> --mode <dev|readonly> --actor <bot> --task-id <task> --local --json`
    (mapping `verify` to `readonly`), AM v0.6.2 calls
    `am attach --repo <dest> --local --json` then `am doctor --repo <dest> --json`,
    and older AM falls back to `am doctor --repo <dest> --json`; probe/doctor/attach
    failures propagate exit 1/2 and clean up created worktree/branch/lease.
  - `wt close` uses `am worktree check-close` when supported (v0.7+), otherwise
    falls back to clean-worktree + `am status --repo <dest> --json` (nonblocking
    process exit 0) + local default-branch ancestry check for dev mode; dirty
    aborts require `--force`.
  - `wt open --mode verify --ref <sha|ref>` creates a detached worktree at the
    exact resolvable commit (`fetch=skipped_ref`) and rejects invalid refs or
    `--ref` with non-verify/base combinations.
  - `_refresh_main_safe` never merges feature branches; it only fetches and
    fast-forwards main to the remote default branch, returns
    `skipped_local_ahead` with exit 0 when local main is ahead of remote, and
    warns/skips diverged checkouts.
- Tests cover adaptive AM 0.6.2/0.7 behavior, v070 check-close exits, ref
  validation/detached verify, local-ahead/diverged refresh, dirty abort force,
  strict JSON `exit_code` validation, unexpected help probe failures, and CLI
  controlled exit 2; mutation harness has 13 mutants (13/13 caught).

## 0.6.4 — 2026-12-27

- Add the `wt.manage` extension (`codync-diy wt open|list|close|doctor|gc`)
  for POSIX/Linux Git worktree lifecycle: deterministic worktree paths, a 0600
  lease ledger (`$CODYNC_HOME/diy/worktrees.json`, schema
  `codync-diy/worktree-leases/v1`) with lock, strict profile/lease validation,
  dev/verify modes, safe close/abort/branch deletion, read-only diagnostics,
  and dry-run/apply GC. Shared `team_profile.json` adds optional
  `worktree_root`, `projects`, and bootstrap links; profiles without these
  fields remain valid. Core `doctor` integrates read-only worktree diagnostics
  when projects are configured.
- AM boundary: when the selected base contains `.am/project.json`, `wt open`
  requires real `am doctor --repo <dest> --json` to pass and fails closed if AM
  validation or hooks fail; failure paths clean up the created worktree and
  branch. `wt close` never merges feature branches into main; after a
  successful close it only fast-forwards a clean default-branch main checkout
  to `refs/remotes/<remote>/<default_branch>` when HEAD is its ancestor, and
  skips refresh for aborted, dirty, diverged, local-ahead, wrong-branch, or
  no-remote states.
- CLI/loader hardening: wt.manage module loading and `build_parser` errors are
  converted to controlled exit 2 without tracebacks; missing, empty,
  syntax-broken, or incomplete modules fail closed.
- CI adds wt.manage unit tests, mutation harness, wheel contents/CLI smoke
  assertions, and `codync-diy wt --help`.

## 0.6.3 — 2026-12-24

- Read-only `doctor --audit-io` adds a sixth WARN-only metric,
  `unanswered_agent_mentions`, covering active multi-member groups (thread
  lanes excluded). Report waves start from classic `Finished:` agent reports or
  uniquely linked thread-task reports (unique started group task title, unique
  thread `<task_brief title="...">`, unique `final=true` thread completion
  within 10 minutes); user entries or new reports reset the wave. Only agent
  replies from members named on the report's @ list within 10 minutes are
  inspected; unambiguous `@handle` targets outside the report/reply authors and
  report @ list are WARNed when the target has no group-lane or own-thread-lane
  entry in the following 10 minutes. Thanks/cc segments are skipped unless a
  narrow direct request is adjacent to the target. Output stays limited to
  `count=N seqs=...`; malformed/unknown authors are ignored.
- `doctor --audit-io` now performs one read-only `entries` load over the
  extended `[since_ms - 24h, until_ms]` range with SQL
  `WHERE created_at >= ? AND created_at <= ?` prefiltering, then slices the
  `[since_ms, until_ms]` window in memory for the five existing metrics while
  `unanswered_agent_mentions` receives the extended list. This removes the
  previous two full-table scans without changing audit outputs or writing the
  host database. No bot instructions, templates, or host APIs are changed.

## 0.6.2 — 2026-12-24

- Deterministic read-only `codync-diy intake sync [--codync-home DIR]
  [--profile FILE] [--bootstrap-last-seq N]`:
  - Resolves the default profile `blackboard.primary_group` to a unique active
    group (>=3 non-empty string members); opens `$CODYNC_HOME/codync.db`
    strictly with `mode=ro`; makes no DB writes, host API/HTTP, or chat calls;
    streams a single ordered query (`SELECT seq, kind, created_at, data FROM
    entries WHERE bot_id=? AND seq>? AND kind IN ('user','agent') ORDER BY
    seq`, no `fetchall()`).
  - Persists `$CODYNC_HOME/diy/intake-state.json` (`{"version":1,
    "group_id":"...","last_seq":N,"updated_at":"...Z"}`, atomic 0600, `diy`
    0700) only when `last_seq` changes. Missing state fails closed exit 2 with
    no writes unless `--bootstrap-last-seq N` (N >= 0) initializes the scan
    start at `N+1` and persists after the scan even with zero rows;
    `--bootstrap-last-seq` with existing state exits 2; state/group mismatch
    exits 2; corrupt/unsupported state or LATEST.json schema exits 1 before any
    archive publication.
  - Holds an exclusive single-writer lock around state read, scan, archive
    publish, LATEST update, and state update at
    `$CODYNC_HOME/diy/intake-sync.lock` (0600; POSIX `fcntl.flock`, Windows
    `msvcrt.locking` fallback/loop; busy exits 2 cleanly; released on every
    path).
  - Tracks human batches since the last completed agent (`final is True` and
    text not `(pass)`). Skips malformed/non-dict rows, non-default humans,
    `from=host`, and machine tool nonce prefixes; invalid default-human
    text/UTF-8 fails closed exit 1 without state advance. Non-final agents do
    not close/reset an open batch. Only batches with raw sum
    `len(encoded)` > 1600 UTF-8 bytes are archived (<= 1600 skipped, including
    the 1600 boundary). Single archives keep exact raw text bytes at
    `<UTC-date>-<seq>.md`; multi-entry batches keep framed records at
    `<UTC-date>-<first>-<last>.md`; files are read-only 0444 under a 0700
    inbox. Closed short batches advance the watermark to the completed agent;
    a long trailing open batch archives immediately and advances to max scanned
    seq; a short trailing open batch leaves the watermark at the last closed
    boundary so the next tick merges follow-ups; no open batch advances to max
    scanned seq.
  - Maintains `$CODYNC_HOME/shared/inbox/LATEST.json` (0600) with
    `{"version":1,"updated_at":"...Z","archives":[...]}` items carrying `seq`,
    `first_seq`, `last_seq`, `created_at` (first human UTC ISO), `bytes`,
    `sha256`, absolute `path`, and `preview` (first line of the first raw human
    text stripped, max 80 chars, never a framing comment). Dedupes by path,
    sorts by `(last_seq, first_seq, path)`, keeps the newest 50, and avoids
    rewriting `updated_at`/bytes on unchanged archive lists. Deterministic
    stdout reports per-archive `status=saved|unchanged` lines and a final
    `status=ok scanned=<n> archived=<n> skipped=<n> last_seq=<n>` summary; no
    previews/body text are printed. A later failure never advances state;
    reruns re-publish unchanged archives and merge the index.
  - Adds generic systemd templates `ops/systemd/codync-diy-intake.service`
    (oneshot, `%h/codync-diy`, no network/API) and
    `ops/systemd/codync-diy-intake.timer` (`OnBootSec=30s`,
    `OnUnitActiveSec=20s`, `AccuracySec=5s`, `WantedBy=timers.target`).
  - Version metadata bumped to 0.6.2 (root only; bpc.manage component stays
    0.6.1); tests, mutation seeds, README, and this changelog cover sync
    batching/watermark rules, LATEST merge/dedupe/sort/trim/no-op, modes,
    refusals, lock exclusivity, DB/mtime immutability, zero host API use, and
    CLI/systemd template smoke checks.

## 0.6.1 — 2026-12-23

- Read-only `codync-diy intake save [--group ID|NAME] [--seq N] [--out PATH]
  [--codync-home DIR] [--profile FILE]`:
  - Opens `$CODYNC_HOME/codync.db` strictly with `mode=ro`; no DB writes and
    no host API calls. Resolves the group from an explicit `--group` (unique
    non-deleted/non-malformed `kind=group` row by id or exact `config.name`,
    without a member-count restriction) or from
    `team_profile.json:blackboard.primary_group` through the shared active-group
    resolver (`_resolve_active_group_ref`, members list >= 3).
  - Default selection is the unanswered human batch: a single streaming
    `SELECT seq, kind, created_at, data FROM entries WHERE bot_id = ? ORDER BY
    seq` pass (no unbounded `fetchall()`) tracks the latest completed agent
    entry (`kind='agent'`, valid dict data, `data.get("final") is True`, and
    text not `(pass)` where `text.strip() == "(pass)"` is pass and missing or
    non-string text still counts completed), resetting candidates there and
    collecting every human `kind='user'` entry after it in `seq ASC` order (or
    from seq 0 when no completed agent exists). Default skips malformed
    non-dict rows, non-string `clientNonce`, `data.get("from") == "host"`, and
    machine nonce prefixes `outreach-brief-`, `outreach-deliver-`,
    `outreach-heartbeat-`, `outreach-stuck-`, `outreach-close-`, `reach-`, and
    `speak-`; QA-only `probe-`/`live-smoke` remain human unless marked host.
    Post-boundary human rows with non-string or non-UTF-8 text fail closed
    (exit 1); zero candidates exit 2 and create no file. The database
    connection is closed on every path.
  - Exactly one human entry preserves the single-file contract: content is
    the exact UTF-8 bytes of `data.text` (no added newline, trailing newline
    preserved), default target is
    `<realpath(CODYNC_HOME)>/shared/inbox/<created_at UTC YYYY-MM-DD>-<seq>.md`,
    and the single output line is unchanged:
    `codync-diy intake save: status=saved|unchanged path="<json abs path>"
    sha256=<file hex> seq=<seq> chars=<len(text)> bytes=<len(utf8)>`.
  - Multiple human entries are merged in `seq ASC` order with the
    length-framed record `<!-- codync-diy intake seq=<S> bytes=<B> -->\n` +
    exactly B raw UTF-8 bytes of `data.text` +
    `\n<!-- /codync-diy intake seq=<S> -->\n`, default target
    `<realpath(CODYNC_HOME)>/shared/inbox/<first created_at UTC YYYY-MM-DD>-<first_seq>-<last_seq>.md`,
    and output
    `codync-diy intake save: status=saved|unchanged path="<json abs path>"
    sha256=<file hex> seq=<first>-<last> seqs=<csv> entries=<N>
    chars=<sum raw chars> bytes=<total file bytes>`.
  - `--out PATH` applies to both single and batch (single writes exact raw
    bytes; batch writes merged content to that exact path) and never changes a
    custom `--out` parent directory mode; `--out ""` remains an explicit path
    via `is not None`. Default targets are used only when `--out` is absent:
    `<realpath(CODYNC_HOME)>/shared` and `/inbox` are lstat-checked when
    present (symlink or non-directory refused exit 2), missing directories are
    created, and POSIX tightens/forces `inbox` to `0700` while files remain
    `0444`. Publication keeps the same-directory temp file, `fsync`, exclusive
    hard-link (with `O_EXCL` fallback), read-only byte comparison/`unchanged`
    behavior, and symlink/non-regular target refusal.
  - `--seq N` remains single byte-exact export and now fails closed (exit 2)
    for `kind='user'` rows with `data.get("from") == "host"` as well as
    tool-prefix nonces; malformed data, non-string nonce/text, or non-UTF-8
    text exit 1.
- Role template updates in `bpc.manage`:
  - All four templates append `Group msg >500 chars or >1600 UTF-8 bytes: save
    to file; post <=400-char summary + absolute path + sha256.` to the
    `governance.main_chat` rule. Local overrides of that rule must include the
    exact sentence.
  - Lead adds the `lead.intake` rule: `WHEN human review >500 chars or >1600
    UTF-8 bytes -> DO first codync-diy intake save; post <=400-char summary +
    absolute path + sha256.`
  - Admin `admin.config`/`admin.change` and lead `lead.dispatch` bodies are
    compacted; compiled templates remain within 1600 chars and UTF-8 bytes with
    `budget=ok`.
- Audit metric `group_bot_msg_over_byte_limit`: the fifth `doctor --audit-io`
  metric now covers all active multi-person groups from `_audit_active_groups`
  (non-deleted/non-malformed, `kind=group`, >=3 non-empty string members)
  rather than only the primary main group, excluding thread lanes explicitly
  (`id` starting `thread-`, `groupchat-`, `thread-room-`, or non-empty config
  `threadOf`). It keeps the 1800 UTF-8 byte threshold over whole `data.text`
  (summary+path+sha included), skips `(pass)`, maps unknown/missing authors to
  `other`, aggregates roles/counts/max_bytes/seqs across groups, and stays
  privacy-safe (no names, UUIDs, text, or paths).
- Tests, mutation seeds, and documentation cover intake batch framing and
  boundary rules, host/tool-prefix exclusions, streaming selection, default
  inbox `0700`/symlink/non-directory handling, `--out` batch and custom parent
  mode preservation, explicit `--seq` host fail-closed behavior, active-group
  audit scope/thread exclusion/privacy, the new template sentence/rules, and
  the 0.6.1 version metadata.

## 0.6.0 — 2026-12-22

- Governance mode and channel/command boundary:
  - Shared `core/profile.py` adds `GOVERNANCE_MODES = ("mbe_with_lead",
    "single_admin")` and `governance_mode(profile)`. Raw profiles derive the
    mode from the legacy `lead` slot or `members[*].governance_role == "lead"`
    (deduping the legacy `lead` key and rejecting multiple or conflicting leads
    with `ProfileValidationError`). Runtime profiles derive it from
    `governance.lead` presence rather than trusting the stored mode field; the
    runtime profile validation path adds `governance.mode`, and non-blackboard
    partial validation returns `governance: {mode: ...}` without requiring a
    blackboard block. The existing runtime spoof-return path is unchanged.
  - `bpc.manage` imports the shared helper, extends its variable whitelist with
    `governance.mode` and the four role scope variables, and injects
    `{{governance.mode}}`, `{{governance.admin_scope}}`,
    `{{governance.lead_scope}}`, `{{governance.worker_scope}}`, and
    `{{governance.lens_scope}}`.
  - All four public role templates add the mode-aware governance rule with
    stable ids `admin.governance` / `lead.governance` / `worker.governance` /
    `lens.governance`, plus the shared channel and calibrated command boundary
    rules: `WHEN closing a group-origin task -> DO post final receipt/closeout
    publicly in the origin group; NEVER close solely via private message_bot.`
    (`governance.closeout`) and `WHEN running heavy builds/tests or writing
    production code -> DO use background add_task; NEVER mutate code or run
    long commands (>15s) in main group chat. Short read-only facts (e.g. git
    status, ls) are allowed.` (`governance.main_chat`). Compiled role templates
    with one `org-index` pointer remain within 1600 characters.
  - `schemas/team-profile.schema.json` documents lead-derived governance mode
    without adding required fields or private identifiers.
- Read-only `codync-diy doctor --audit-io [--hours N]`:
  - New doctor-only flags `--audit-io` and `--hours` (default 24, valid 1..720;
    invalid values exit 2). Audit mode skips preflight, host HTTP, sync,
    rollback, and timer checks, and performs zero DB writes or message sends.
  - Shared `core/host.py` adds `load_all_bot_rows` and
    `load_window_entries(db_path, since_ms, until_ms)` opened with `connect_ro`
    (`mode=ro`), tolerating malformed JSON data and numeric-string/float
    timestamps while enforcing the time window in Python and closing
    connections on every path.
  - Audit reports `admin_hot_path_ratio` (WARN when admin share >30%, admin
    mention share >30%, or admin messages > lead messages; skipped for
    `single_admin`), `private_admin_receipts` (private `message_bot` receipts
    addressed to admin, WARN when count >0), `main_chat_heavy_exec` (main-group
    execute counts per admin/lead/lens, WARN above 5 for any role or any
    heuristically detected write operation), and
    `group_task_truncated_without_artifact` (truncated `Finished:` summaries
    without a path-like artifact). Output is privacy-safe (role labels, counts,
    ratios, seqs only). Missing/ambiguous prerequisites are `[UNDECIDABLE]`
    exit 2; warnings exit 0; FAIL exits 1. Documentation notes that the
    write-operation and elapsed-time checks are command heuristics, not real
    timing measurement.
- Sanitization and verification:
  - New stdlib `tools/sanitization.py` exposes the repository scan logic and
    CLI; its base64-encoded forbidden pattern extends the existing tokens with
    the two new internal-name patterns while not matching `x1han`. CI now runs
    `python3 tools/sanitization.py .` and wheels include the tool.
  - Root and bpc.manage tests cover governance mode derivation, template
    compilation under both modes, audit metrics/exit codes/read-only behavior,
    prerequisite ambiguity, privacy, and sanitization clean/decoy scans.
    Mutation suites add governance mode/scope, audit threshold/detection, and
    sanitization scanner mutants.
- Root and `bpc.manage` versions bumped to 0.6.0; blackboard 0.5.0 and
  outreach 1.0.0 unchanged.

## 0.5.5 — 2026-12-21

- `bpc.manage` compiler 0.5.0:
  - Multi-company manifest contract: `manifest.company` may be the active
    `team_profile.company.id` or any id declared in `team_profile.companies[]`;
    the selected entry drives `{{company.id}}` / `{{company.name}}` while
    `organization.*` still comes from `team_profile.organization` (falling back
    to the active company). Unknown companies and role-entry company mismatches
    fail closed exit 1.
  - Reserved-section `rule_id` markers: bullet lines in `core-reflexes` /
    `hard-prohibitions` may end with `<!-- bpc.manage:rule id=<slug> -->`
    (`^[a-z][a-z0-9._-]{1,63}$`). Markers are stripped from compiled output;
    placement outside reserved sections, malformed/unsupported markers, and
    duplicate ids in one contribution exit 1. Identical normalized bodies
    dedupe by id. `core-reflexes` differing bodies are allowed only for
    builtin+local regardless of include order (local wins); two builtin or two
    local differing bodies conflict exit 1. Locked `hard-prohibitions` allow
    only identical normalized bodies and reject any differing replacement exit
    1. Merge happens before duplicate-line detection and output contains no
    markers or duplicate rule ids. Legacy unmarked fragments are unchanged.
  - Public templates now carry stable rule ids (`prohibition.*`, `admin.*`,
    `lead.*`, `worker.*`, `lens.*`) and all four role templates use the real
    condition wording `WHEN routine task -> DO {{interaction.mode}}; mix
    {{interaction.mix}}; WHEN scope ambiguous -> DO collaboration.`
  - `--strict-layers` is now tri-state for `validate`, `build`,
    `install-on-demand`, `diff` (compile modes), `check-live`, `apply`, and
    `repair-mirrors`: default `None` auto-enables strict scanning whenever the
    compile plan has reserved-section contributions, with mutually exclusive
    `--strict-layers` / `--no-strict-layers` to force true/false. Legacy
    fragment-only compiles remain off by default.
  - Strict heading contract: base H1s `Identity`, `Core Reflexes (WHEN -> DO)`,
    `Hard Prohibitions (NEVER)` required in order with non-empty bodies;
    `On-Demand Pointers` required when resident pointers exist, optional
    otherwise; no extra H1.
  - Expanded strict path scanning: substrings `/home/`, `/Users/`, `/root/`,
    `/opt/`, `/srv/`; boundary-aware Windows drive `C:\`/`C:/` (no `http://`
    false positive); UNC `\\server\share` and URL-safe `//server/share`;
    tilde path shapes `~/`, `~\`, `~user/` without matching `~1000`.
  - Orphan validation covers every non-resident `on_demand` entry (not only
    `local:orgs/`): its installed path must appear as a boundary-delimited path
    token in compiled text or any resident `on_demand` source, otherwise exit 1
    naming the entry and path.
- New `repair-mirrors` subcommand (dry-run default, `--apply`, `--state-dir`):
  compiles with the same options as `apply`/`check-live`, resolves the main bot
  excluding group mirror rows from candidates, requires the main live
  description to equal compiled output (else exit 1 telling to run
  apply/rollback first), inspects active group mirrors for the same bot, fails
  closed exit 1 on non-description drift, reports already-clean exit 0, and in
  apply mode writes a `bpc.manage/rollback/v1` snapshot per description-drifted
  mirror before sending `updateBot` per mirror, reads back each mirror, verifies
  the main record is untouched, and rechecks active mirrors. HTTP failures exit
  2 and post-write mismatch exit 1 with snapshot paths. Apply post-write mirror
  drift errors now say the main record was already written, mirror-only drift
  remains, and suggest repair-mirrors or rollback. Rollback accepts mirror
  snapshots (`resolve_live_bot_by_id` allows realistic `groupchat-*` agent
  mirror rows with `threadOf` to the main bot while still rejecting real group
  and hidden rows).
- `install-on-demand` registry and `--prune`:
  - Optional `--state-dir`; registry enabled by explicit `--state-dir`, else
    `<codync-home>/bpc.manage/state` only when `--codync-home` was passed or
    `CODYNC_HOME` is non-empty; otherwise disabled (legacy offline behavior, no
    real `~/.codync` writes). `--prune` without a resolvable state dir exits 2.
  - Registry file `<state-dir>/on_demand-registry.json` with schema
    `bpc.manage/on_demand-registry/v1`, structure
    `roots[<resolved install_root>][<deploy.target>] = {last_manifest_id,
    targets: {<entry_id>: {path, sha256}}}`, state dir 0700/file 0600,
    outside-repo and symlink/regular-file safety. Corrupt/malformed registries
    fail closed before install/prune/overwrite.
  - Order is read/validate registry -> install/verify all current entries ->
    prune (only with `--prune`) -> write registry; install/verify failure skips
    prune and registry write. Adoption records only current verified targets;
    pre-registry unowned files are preserved (`skipped_unowned`, manual
    one-time cleanup documented). Prune candidates are recorded orphans for the
    same root+target, unshared by other target buckets at that root, inside
    exact `<install_root>/bpc.manage/on_demand` with no symlink/escape on any
    component, regular files whose current SHA-256 equals the recorded value;
    modified files are preserved (`skipped_modified`). Dry-run writes/deletes
    nothing. Zero-entry plans still prune with `--prune`. Old target buckets
    are retained and documented for manual cleanup.
- Schema/docs/SPEC/README wording updated for multi-company selection, rule_id
  contracts, tri-state strict defaults, heading/path/orphan validation,
  `repair-mirrors`, and registry/prune semantics. CI wheel smoke version updated
  to 0.5.5; mutation tests extended for new safety paths.
- Root version 0.5.5; `bpc.manage` 0.5.0; blackboard 0.5.0 and outreach
  1.0.0 unchanged.

## 0.5.4 — 2026-12-21

- `bpc.manage` 3-layer + WHEN->DO/NEVER redesign (compiler 0.4.0):
  - Public 4-section role templates (`admin`, `lead`, `lens`, `worker`) now
    declare only three reserved sections (`identity`, `core-reflexes`,
    `hard-prohibitions`) with fixed headings; legacy sections
    `identity-anchor`, `hard-red-lines`, and `format-and-aesthetic-ruler` are
    removed. Templates are dense (~1000 chars compiled with one `org-index`
    pointer), generic, and free of private names/paths/retired tool ids.
  - Compiler merges reserved sections globally in canonical order
    (`# Identity`, `# Core Reflexes (WHEN -> DO)`, `# Hard Prohibitions
    (NEVER)`), enforces single locked `identity` contributor, allows
    cross-fragment merge for `core-reflexes`/`hard-prohibitions`, rejects
    overrides targeting reserved sections or templates, rejects `policy`
    combined with reserved sections, rejects compiler-owned
    `on-demand-pointers` fragments, and renders legacy non-reserved fragments
    after reserved sections.
  - Generated `# On-Demand Pointers` section only includes resident
    `on_demand` entries; new optional `on_demand[].resident` (default true)
    lets Layer3 docs be installed/verified while omitted from compiled
    pointers. Non-resident `local:orgs/*` entries are checked against the
    resident `org-index` source path list.
  - Compiler always detects duplicate normalized rule lines (list markers,
    whitespace, case, trailing punctuation) across sections and generated
    pointers, ignoring headings and fenced code blocks.
  - New global `--strict-layers` compile option scans resident included
    fragments, legacy policy, and resident on_demand metadata for dynamic
    org/company/member/manifest/Layer3-stem terms plus fixed private path
    prefixes and retired tool ids, and requires exact 4 H1 headings with
    non-empty bodies.
  - Default `warn_chars` lowered to 1600 (max stays 3800); schema/example/
    SPEC/README updated, including the legacy-only `policy` note.
- Root version 0.5.4; `bpc.manage` 0.4.0; blackboard 0.5.0 and outreach
  1.0.0 unchanged.

## 0.5.3 — 2026-12-21

- `codync-diy collab run`: adds a per-repo non-blocking lock at
  `<git-common-dir>/codync-collab.lock` (resolved with
  `git rev-parse --git-common-dir`, shared across linked worktrees) acquired
  before dirty/HEAD/branch/spec/profile checks; a busy lock fails with
  `PRECHECK_FAILED` exit 2 without creating a task or invoking workers, and
  is held through run, merge-back, restore, and report write, releasing on
  all error paths.
- `MERGE_FAILED` cleanup: target-branch checkout failures and
  `merge_patch_back` errors now also call `_restore_target_clean` and append
  any restore error, leaving the target branch/worktree clean while
  preserving committed audit branches.
- Q1 `DIRECT_PATCH` contract: `DIRECT_PATCH` `allowed_patch_globs` are
  restricted to the low-risk allowlist `README.md` / `docs/**` in the shared
  root profile validator, blackboard `validate_role_lens`, and the JSON
  schema. `LensRunner` includes the union of all DIRECT_PATCH lenses'
  allowed globs in every lens payload/`lens.json`/`state.lens` under
  `direct_patch_globs`; the VERDICT_ONLY prompt states those paths are owned
  by parallel DIRECT_PATCH lenses and are not verdict-blocking defects by
  themselves (advisory suppression only). Backend applies direct patches only
  after all lenses pass; the same-round mechanical re-gate is terminal and
  there is no second VERDICT_ONLY round on the patched final, so a model may
  still block or an empty patch may leave a docs defect.
- Q5 env filtering and trust boundary: `benchmarks/claude_worker.py`
  `claude_child_env()` switched to a strict allowlist (runtime basics,
  locale/XDG/`CLAUDE_*`/`ANTHROPIC_*` namespaces, proxy/CA vars, Windows
  essentials) that strips nested Claude session markers and unrelated
  secrets such as `AWS_*`, `GITHUB_TOKEN`, `GH_TOKEN`, `OPENAI_API_KEY`.
  Docs record that the external `claude` process gets the allowlisted env,
  while the trusted `claude_worker.py` spawned by `CLIAdapter` still inherits
  the runner env plus `BENCH_*`/`CODYNC_HOME`; `--permission-mode
  bypassPermissions` is only for trusted internal spec/bot inputs, not OS or
  container isolation, and is forbidden for untrusted external
  repos/inputs.
- Tests: collab runner lock conflict, concurrent subprocess serialization,
  linked-worktree lock path, and both `MERGE_FAILED` restore paths;
  DIRECT_PATCH allowlist rejection, lens payload union, and prompt wording;
  strict child-env allowlist coverage.
- Root version 0.5.3; modules unchanged (blackboard 0.5.0, bpc.manage 0.3.0,
  outreach 1.0.0).

## 0.5.2 — 2026-12-20

- Blackboard P1-B retry feedback: round-2 developer prompts carry structured
  feedback (previous artifact commit, review bundle/verdict, defects, and
  bounded failed-check log tails) and continue incrementally from the previous
  artifact commit instead of the spec base.
- Default lens worker: `benchmarks/claude_worker.py` now implements
  `lens_prompt`/`handle_lens` for VERDICT_ONLY lenses with an explicit
  no-full-rerun rule (the mechanical gate already ran the full acceptance
  suite on the exact commit; lenses use targeted lightweight commands and
  diff/semantics/boundary review), CLI-metadata session IDs, strict exit-code
  validation, bounded defect normalization/fallbacks, and empty `patch_diff`.
  `board_arm.py` and `medium_board_arm.py` wire `lens_cmd=worker`.
- Developer retry prompt path wording now labels bundle/feedback/log paths as
  task-dir-relative (not repo-cwd paths; key contents and log tails are
  inlined) so developer sessions do not try to open them from the repo root.
- Tests: `test_claude_worker.py` covers the lens prompt, pass/block/undecidable
  normalization, invalid exit codes, DIRECT_PATCH rejection, `is_error`,
  missing CLI session IDs, role-id mismatch, the CLIAdapter lens payload path
  validated by `validate_lens_output`, and the path-wording assertions.
- Root version 0.5.2; modules unchanged (blackboard 0.5.0, bpc.manage 0.3.0,
  outreach 1.0.0).

## 0.5.1 — 2026-12-20

- Packaging: `pip install .` is self-contained. `extensions/` and `schemas/`
  are packaged as package data (without `__pycache__`/bytecode); projection
  asset resolution uses `importlib.resources` (checkout, installed package,
  and archive imports) instead of checkout-only paths. CI adds an
  `install-smoke` job that builds a wheel, asserts required files, installs it
  outside the checkout, and smokes the installed CLI/template resolution.
- Sync robustness: non-dry-run `sync` holds a per-`CODYNC_HOME` exclusive lock
  on the resolved home (timeout -> controlled exit 2); dry-run takes no lock
  and writes nothing. Outreach, blackboard, and state bytes/hashes are
  pre-rendered, backups use the shared atomic exclusive helper, outputs are
  written atomically, and `diy/projections.json` is committed last.
  Interrupted runs rerun deterministically with backup metadata reflecting the
  successful run.
- Shared core: `core/storage.py` adds `atomic_exclusive_backup` shared by
  projection backups and `ops/register-claude-mcp.py`; `core/host.py` adds
  `lookup_bot_cwd` and `check_db_schema` moved out of `core/projection.py`.
- Blackboard contract: `sync` and `check` accept `--require-blackboard`;
  profiles containing a `blackboard` block always run full validation, while
  profiles without one skip blackboard projection with
  `[skipped] blackboard (not configured)` and record
  `"blackboard": {"skipped": true}`. `check`, `doctor`, and `status` handle
  both skipped and v0.5.0 configured state shapes.
- Lens schema: full lens output/defect schema validation lives in root
  `core/protocol.py` and is reused by blackboard `lenses`; self-review exit-2
  verification requires the full schema plus the `lens-self-review` marker.
  Added `tests/mutation-core.py` (15 high-risk mutants) and the
  `mutation-core` CI job.
- Root version 0.5.1; modules unchanged (blackboard 0.5.0, bpc.manage 0.3.0,
  outreach 1.0.0).

## 0.5.0 — 2026-12-20

- Integrated shared `core/` extraction (no rewrite; zero behavior regression for
  outreach, blackboard gate/control flows, and bpc.manage):
  - `core/profile.py`: single canonical team-profile validator shared by
    `blackboard`, `bpc.manage`, and root `codync-diy`; supports
    `require_blackboard=True` (blackboard runtime) and `False`
    (bpc/outreach-only profiles) while still fully validating a present
    `blackboard` block, including surrogate rejection.
  - `core/storage.py`: shared atomic write, `os.path.realpath(strict=True)`
    path resolver (controlled symlink-loop failure on Python 3.14),
    containment check, and bounded `flock`/`msvcrt` file lock.
  - `core/host.py`: shared read-only host home/port/token/DB/API access and
    active group mirror validation (`deleted=0` mirror rows checked against the
    main bot record, ignoring host-side mirror fields).
  - `core/protocol.py`: exit-code 0/1/2 helpers, backwards-compatible brief
    formatter with optional spec title + short commit SHA, and verification of
    the synthetic `lens-self-review` exit-2 marker (marker + persisted output
    sha256 must match).
  - `core/projection.py`, `tools/cli.py`, `pyproject.toml`: unified CLI
    (`init`, `doctor`, `sync`, `check`, `status`, `run`, `rollback`, `gc`);
    `ops/codync-diy.py` remains a compatibility wrapper. `doctor` reports new
    manifests not yet in `projections.json` as `[untracked]` instead of drift;
    recorded manifest byte changes remain `[FAIL]`.
- `blackboard` 0.5.0:
  - `core/team_profile.py`, `core/storage.py`, `core/protocol.py`, and
    `core/brief.py` become compatibility facades over repository-root
    `core/profile.py`, `core/storage.py`, and `core/protocol.py`.
  - Review bundle validation for a self-review bot now requires both
    `exit_code == 2` and the verified synthetic `lens-self-review` marker
    output; forged exit-2 outputs are rejected.
  - Terminal high-speed briefs include the spec title and short commit SHA.
- `bpc.manage` 0.3.0:
  - Uses shared root `core/profile.py`, `core/storage.py`, and `core/host.py`;
    removed duplicate profile/validation/host helpers.
  - `check-live` and `apply` validate all active (`deleted=0`) group mirror
    rows against the main bot record by default; preflight drift blocks apply
    before any `updateBot` request, post-write drift fails with the rollback
    snapshot path, and success output reports `mirrors=N`.
  - Path resolution and atomic writes use the shared Python 3.14-safe
    implementations.
- `ops/register-claude-mcp.py`: same-second-safe atomic backups (exclusive
  link/create; never overwrites an existing `.bak.<timestamp>` backup).
- Tests/docs: root suite covers shared core modules, protocol marker/brief,
  Python 3.14 symlink-loop resolution, doctor untracked-vs-drift, lifecycle CLI
  verbs, backup collision safety, and active group mirror checks; mutation
  harnesses updated for relocated shared modules; `pyproject.toml` declares
  `codync-diy` 0.5.0 with `codync-diy = tools.cli:main`.

## 0.4.0 — 2026-12-20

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
    and host absolute paths.
  - All sync/check paths are thin subprocess calls (no cross-extension Python
    import) and are covered by offline tests with a temp `CODYNC_HOME`, temp
    SQLite, and mock HTTP host.
- `bpc.manage` 0.2.0:
  - Added `install-on-demand` and read-only `on_demand` installation to
    `<install-root>/bpc.manage/on_demand/<id>.md` (mode 0444) with deterministic
    install-root resolution (`--install-root` > manifest
    `on_demand_install_root` > host bot `config.cwd` > `$CODYNC_HOME/bots/<id>/workspace`),
    symlink/escape/public-repo refusals, and source/target hash verification in
    compiled commands; compiled `on_demand` pointers now print real readable
    paths instead of dangling `local:`/`builtin:` symbolic pointers.
  - Added `rollback --snapshot FILE [--dry-run] [--codync-home] [--state-dir]`
    consuming `bpc.manage/rollback/v1` snapshots: validates snapshot schema and
    hashes, writes a new pre-restore snapshot, restores only via host
    `POST /api/updateBot`, and verifies readback hash; failures never partially
    write the description and errors carry the new snapshot path.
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
    `schemas/examples/team_profile.legacy.example.json`; updated schemas, templates,
    examples, README, and SPEC.
  - Expanded offline unit tests (72 cases) and mutation harness seeds (30/30
    caught) for on_demand install/security, rollback, schema upgrade, policy
    replacement, and budget defaults.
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

- Bumped the bundled `blackboard` component to v0.4.0 with the generalized
  collaboration layer:
  - One shared Team Profile Schema at repository root
    `schemas/team-profile.schema.json` (`bpc.manage/v1`) and shared examples
    under `schemas/examples/`; consumed by `bpc.manage`, `blackboard` (its
    optional `blackboard` block), and root `codync-diy sync/check`. No
    duplicate second profile Schema exists in any extension directory.
  - Strict team-profile validation, runtime normalization, globally unique
    role/member identifiers (a physical bot may hold multiple roles such as
    worker + lens), and commander-first authorization: whenever `control` is
    supplied, every task-level lead action including `terminal_brief`
    hard-checks `actor_id == control["commander_id"]`; only admin emergency
    control-plane actions (`force_cancel` / `emergency_supersede`) are exempt.
  - Per-task collaboration control (`control.json` + hash-chained
    `control-history.jsonl`), commander handoff, supersede/cancel fence,
    process-tree tracking/cleanup, and board/control terminal-state mirroring.
  - Lens review bundles, deterministic review sandboxes and direct-patch
    worktree application with boundary/frozen checks, runtime self-review
    guards (`lens session_id != producer_session_id`, lens bot != artifact
    producer), explicit `merge_patch_back` (clean worktree check + ff-only, no
    implicit `reset --hard`/`clean`) and `gc_patch_branches` with
    `core/patch_maintenance.py` CLI, plus `ARTIFACT_REVISED` history events and
    `history-event.schema.json` 1.1.0.
  - Optional Spec `gate_git_metadata` (default `false`): default gate sandbox
    has no `.git`; when true only a fresh single-commit synthetic `.git` over
    the snapshot tree is created (no host history, remotes, or blackboard
    paths; host `.git` is never mounted).
  - `HighSpeedRunner` with developer feedback, phase-based crash recovery,
    at-most-once terminal notification using profile brief limits, quiet
    `boss_active` behavior (still exactly one terminal brief on
    `DONE`/`BLOCKED_FOR_HUMAN`), `DONE` `final_artifact` refs, and opt-in
    `auto_merge_back` + `merge_back_target`; CLI adapter lens role, process
    tracker, and durable notification dedupe.
- Updated blackboard README/CHANGELOG/spec (including controlled-task read
  purity while legacy no-control parent tasks keep compatibility),
  compatibility requirements, and root tests for the new version.
  `extensions/outreach` and `codync-host` were not changed.

## 0.3.0 — 2026-12-19

- Renamed extension directories to remove numeric prefixes:
  `extensions/01-outreach` → `extensions/outreach` and
  `extensions/02-blackboard` → `extensions/blackboard`.
- Updated paths in `registry.json`, `compatibility.json`, README, installer,
  CI workflow, and tests to match the new directory names.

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
