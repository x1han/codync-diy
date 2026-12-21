# codync-outreach transport rules

These are the minimal standing rules for the `codync_outreach` MCP server. They
cover only transport mechanics and guards; they do not prescribe roles,
reporting lines, or writing style. See the `codync-outreach` skill for the full
tool reference.

- **Botlist first.** Before calling `reach`, `reach_status`, or `reach_close`,
  call `list_reach_targets` and pass the target's **bot ID (UUID)** in `to`.
  Never pass a display name or short name. Per-group `groupchat-*` mirror rows
  are addressing lanes, not reachable bots, and are excluded from the botlist.

- **Results return automatically.** A job dispatched with `reach` is watched by
  the delivery timer; when the target finishes, the result is posted into the
  caller's own private chat (marked `【outreach 回流】`) and wakes the caller.
  Do not poll. Do not dispatch the same work again just because a result
  arrived.

- **Only the marker closes a job.** The target must put the exact marker
  `[OUTREACH_DONE:<shortId>]` on the last line of its result. A reply without
  it is never final, regardless of length or age. Time only sends reminders; it
  closes nothing. If the marker was forgotten, add a short follow-up with the
  marker on its last line.

- **Group return.** A job dispatched in a group records its origin group. A
  delegated result returns to the dispatcher with a closing hint; to let the
  origin group hear it, post one trigger line with
  `speak_in_group(to="<own bot name>", waitSeconds=0, message="<one trigger line>")`
  and speak in the resulting group turn. A self-dispatched job from a group
  gets one system brief line pointing at the task. A job dispatched in a
  private chat gets no group brief and no closing hint.

- **Group prefixes.** System trigger lines (briefs and closing nudges) start
  with `[outreach]`. Relayed `speak_in_group` posts start with
  `[outreach · <name>]` (or `[outreach]` when no source is known). `raw: true`
  omits the marker.

- **One live job per target.** A target accepts one live job at a time. Wait
  for the return, or use `reach_close` when the job is stuck or the marker was
  forgotten. The 4-hour lock release does not close the job.

- **No dispatch loops.** Do not dispatch to a bot already upstream of you on
  the live chain. Do not dispatch from a turn started by a system group brief.
  Self-dispatch through `reach_self` is limited to one live self-job, a
  60-second cooldown, and no nested self-dispatch turns.

- **Group room limits.** `speak_in_group` requires a named member (`to`);
  `@all` / `@everyone` are refused. The room enforces ring, breaker, sender
  rate, and low-response limits. If refused, follow the refusal text and do not
  retry immediately. Never wait on yourself (`waitSeconds` requires `to` and
  would deadlock your own group turn).

- **Identity comes from the working directory.** The `from` field is only a
  display header. If the server cannot match its working directory to a usable
  bot, `reach`, `reach_self`, and `speak_in_group` refuse to act.
