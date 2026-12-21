---
name: codync-outreach
description: 'Transport layer for reaching other Codync bots and group rooms. Lane A: post a work order into another bot private chat (reach / reach_self / reach_status / reach_close) and get the result back automatically. Lane B: post a trigger line into a group and wake one member (speak_in_group). list_reach_targets lists the available bots and groups.'
metadata:
    namespace: system
---
# codync-outreach: transport usage

This machine has the `codync_outreach` MCP server. It only handles transport:
delivering work to another bot's own chat, returning the result, and posting a
trigger line into a group. It does not define a team workflow, roles, or a
writing style.

Call tools through the generic MCP bridge:

```
call_mcp_tool(ServerName="codync_outreach", ToolName="<tool>", Arguments={...})
```

The schemas are in this file; reading `mcp/codync_outreach/*.json` first is
unnecessary.

## Tools

The server exposes six tools: five core transport tools (`reach`, `reach_self`,
`reach_status`, `reach_close`, `speak_in_group`) plus the `list_reach_targets`
discovery helper.

| Tool | Arguments | Where the message lands | Where the result comes from |
|---|---|---|---|
| `reach` | `{to, title, body?, goal?, context?, acceptance?, from?, note?}` | target bot's own private chat | automatic return to your private chat |
| `reach_self` | `{title, body?, goal?, context?, acceptance?, note?}` | your own private chat | automatic return to your own private chat |
| `reach_status` | `{to, since?, waitSeconds?, from?}` | reads the target's private chat | returns the target's newest reply and task state |
| `reach_close` | `{to, id?, note?}` | closes a job you dispatched | releases the one-live-job lock |
| `speak_in_group` | `{message, to, group?, from?, waitSeconds?, raw?, cooldownSeconds?}` | group room | the woken member answers in the room |
| `list_reach_targets` | `{}` | — | lists bots and groups |

`from` is only a display name in the header. Identity is determined by the
server's working directory; a `from` value does not authenticate a caller.

**Botlist first:** before every `reach`, `reach_status`, or `reach_close` call,
call `list_reach_targets` and copy the target's **bot ID (UUID)** into `to`.
Do not pass display names or short names; per-group `groupchat-*` mirror lanes
are not listed and are not reachable bots.

## Lane A: work orders

### `reach(to, title, body?, ...)`

Posts a work order into `to`'s private chat. Returns the delivered seq.

- `to`: target **bot ID (UUID)** from `list_reach_targets` (do not pass a display name).
- `title`: short title.
- `body`: default work-order content. Non-empty free text is accepted; the
  transport does not require a fixed three-part shape.
- `goal`, `context`, `acceptance`: legacy / strict-mode structured fields.
  Default mode also accepts them as written for compatibility. When the
  policy sets `strict_workorder: true`, all three are required and the older
  minimum-length / placeholder / duplicate checks apply.
- `note`: optional extra instructions.

A target accepts one live job at a time. A second dispatch while a job is
still pending is refused; wait for the return or use `reach_close` when the
job is stuck.

### `reach_self(title, body?, ...)`

Posts a work order into your own private chat. Its guards:

- one live self-dispatch at a time;
- at least 60 seconds between self-dispatches;
- a turn started by a self-dispatch (`【自派】`) cannot self-dispatch again;
- a dispatch started by a system group brief is refused.

The result returns to your own private chat.

### Completion marker

Every dispatched work order carries a `JOB_ID: <shortId>` line (8 hex chars).
The target's result is accepted only when its last line contains the exact
marker:

```
[OUTREACH_DONE:1a2b3c4d]
```

- The marker must be on the last line, unchanged. A fence or light decoration
  around that line is tolerated; extra text after it is not.
- A reply without the marker is never final, regardless of length or age.
  Time alone closes nothing.
- A late marked reply still counts. If the marker was forgotten, add a short
  follow-up reply whose last line carries it.
- Results return automatically into the caller's own private chat and wake the
  caller. `reach_status` can fetch a result directly; fetching it disables the
  pending automatic return for your own job.

### `reach_status(to, since?, waitSeconds?, from?)`

Reads the target's newest reply, task state, and delivery state for a job you
dispatched. `to` is the target's **bot ID (UUID)** from `list_reach_targets`. `since` limits replies to those after a seq. `waitSeconds`
(0-300) waits for work to finish and for a final marked reply to land; it does
not stop early on an acknowledgement.

### `reach_close(to, id?, note?)`

`to` is the target's **bot ID (UUID)** from `list_reach_targets`. Explicitly
closes a job you dispatched (`state=aborted`) when the target is stuck or
forgot the marker. It releases the one-live-job lock and stops
automatic returns and stale alerts. The job record is kept. Only the caller
who dispatched the job can close it. `id` accepts a job id or short id; when
omitted it closes the single live job.

### Return-to-group mechanics

A job dispatched in a group records that group's origin. A delegated result
returns to the dispatcher's private chat with a closing hint: to let the
origin group hear the result, the dispatcher posts one trigger line with
`speak_in_group(to="<own bot name>", waitSeconds=0, message="<one trigger line>")`
and then speaks in the resulting group turn. One job produces one group
return. A self-dispatched job from a group produces one system brief line
pointing at the task; it asks the target to state the result in the group.

A job dispatched in a private chat gets no group brief and no group closing
hint. The wording of the system brief, closing hint, and closing nudge is
configurable in `group_policy.json` (`brief_template`,
`closing_hint_template`, `closing_nudge_template`).

### Group prefixes

- System trigger lines (briefs and closing nudges) start with `[outreach]`.
- Relayed posts posted by `speak_in_group` start with `[outreach · <name>]`
  (or `[outreach]` when no source name is known). With `raw: true`, the marker
  is omitted.

## Lane B: group room

### `speak_in_group(message, to, group?, ...)`

Posts a trigger line into a group room and wakes exactly one member (`to`).
The woken member answers in the room in its own turn.

- `message`: text to post (max 4000 chars; keep it short and put details in
  the private chat).
- `to`: required member name. Naming nobody is refused because the host would
  wake every member. `@all` / `@everyone` are refused too.
- `group`: group name or id; optional when the bot has only one group.
- `waitSeconds` (0-300): wait for the woken member's reply; requires `to`.
  Do not wait on yourself: your current turn blocks your group turn and would
  deadlock. Use `waitSeconds: 0` when you want your own group turn to run
  after this turn ends.
- `raw`: omit the `[outreach · <name>]` marker and bypass the cooldown check.
- `cooldownSeconds` (0-600, default 60): per-sender delivery cooldown.

Do not call `speak_in_group` from inside a group turn when you can address the
member directly in that turn.

## Transfer guards

- **Identity**: the server identifies the bot by its working directory. If the
  directory does not match a usable bot, `reach`, `reach_self`, and
  `speak_in_group` refuse to act.
- **One live job per target**: two live jobs for one target would make their
  results indistinguishable. The lock releases after 4 hours even if the job
  remains open; only the marker closes a job.
- **Dispatch chain**: dispatching to a bot that is already upstream of you on
  the live chain is refused to prevent cycles. Dispatching to yourself uses
  `reach_self`.
- **Brief-triggered dispatch**: a turn started by a system group brief may not
  dispatch or self-dispatch; answer in the group instead.
- **Cross-group boundary**: a dispatch made in a group may reach only members
  of that group unless policy allows otherwise.
- **Room budget**: `speak_in_group` enforces a ring guard, a circuit breaker
  (3 minutes), a per-sender rate limit (10 posts per minute), and a
  low-response guard (4 bot posts in 10 minutes). When refused, follow the
  refusal message and do not retry immediately.
- **Deduplication**: identical dispatches and identical room posts are
  idempotent by content digest/nonce.

## Scope and policy

This skill only documents transport mechanics and guards. It intentionally
omits role assignments, reporting hierarchy, and writing style. If a
deployment wants those, put them in its own instructions or templates. The
server itself accepts `group_policy.json` overrides for
`strict_workorder`, `brief_template`, `closing_hint_template`, and
`closing_nudge_template`; see the repository README for schema details.
