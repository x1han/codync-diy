# Optional team-rules template (reference only, not installed)

This file is an example of team-specific roles, collaboration flow, and writing
style that a deployment MAY add on top of `codync-outreach`. It is not part of
the default installer output and the MCP server does not require any of it.
Replace names, roles, and preferences with your own.

## Optional team roles (example)

- **Coordinator**: decides what work should be done, dispatches work orders,
  and chooses whether the origin group needs a result summary.
- **Reviewer**: checks proposed conclusions and boundaries before work starts.
- **Implementer**: executes the work order in a background thread and returns
  a result with the required completion marker.
- **Operator**: maintains policy files (`group_policy.json`), credentials, and
  the delivery timer.

These roles are a convention only. The transport layer treats every bot as a
bot; any bot may call `reach`, `reach_self`, `speak_in_group`, or the status
tools subject to policy and guards.

## Optional collaboration flow (example)

1. A coordinator receives a request in a group and identifies what needs to be
   done.
2. If the request needs an implementation, the coordinator dispatches a work
   order to an implementer with `reach` or `reach_self`. The work order content
   should state the desired outcome, constraints, and what completion means
   (structured fields may be used, or a single `body`).
3. Once the result returns, the coordinator may choose one person to post one
   concise update in the origin group. Use the transport closing mechanism for
   that group.
4. Do not dispatch the same work again merely because a result arrived. Keep
   the completion marker on the last line of the result.

## Optional writing style (example)

The transport layer does not impose a writing style. If your team wants one,
document it here or in your own instructions. One common style:

- **Audience determines length.** Short for a group room; detailed for a bot
  work order whose recipient cannot see the group.
- **Group updates**: start with the conclusion, then the one decision or ask,
  then only the evidence or risk needed to support it. Prefer a few direct
  sentences; leave derivations, long lists, code, and file paths in the private
  chat. Avoid pasting a full report into a group.
- **Work orders**: write enough context for the recipient bot to act without
  seeing the group. State the goal, constraints, and acceptance criteria.
- **Formal write-ups**: if your team requires a fixed report format, define it
  in your own instructions; it is not a transport requirement.
- **Files**: if the host offers a file-sending tool available only in the bot's
  own private chat, send the file there and keep the group message to a short
  notice rather than a list of paths.
- **Mentions**: do not use `@all` / `@everyone` / `@所有人` in a group; name
  one member when you need a response.
