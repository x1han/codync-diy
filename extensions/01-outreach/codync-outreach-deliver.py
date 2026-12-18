#!/usr/bin/env python3
"""codync-outreach-deliver: bring a dispatched job's result back to whoever sent it.

The host sends a bot's reply to that bot's own chat, so a job dispatched from
a room would leave its result there, waiting for the caller to come and fetch
it.  This is the return leg: it watches the jobs filed by the MCP server and,
when a job's result is there, posts it into the CALLER's own chat.  That post
is a message in the caller's chat, so it wakes the caller - the caller does
not poll and does not have to be awake when the work finishes.

The state is the file of jobs, not this process: the timer runs one pass and
exits, so a restart, a crash or a reboot loses nothing.

  the job file   ~/.codync/outreach/pending/<id>.json
  the caller     the bot that filed the job (its id is in the file)
  the target     the bot that was given the work

What counts as the result: the reply that ends with the job's completion
marker, and nothing else.  Time closes nothing: an unmarked reply is
intermediate FOREVER, however long it is and however long it sits - the
old time-based fallbacks delivered a 25-character acknowledgement of an
86-minute job as its "result" and then dropped the real report behind a
second-delivery window (measured live, 2026-11-29).  What the timer does
with a long silence is TALK, not closing: one heartbeat while the
target's threads still run, one stuck alert (with the target's last
words, verbatim) when they do not, both at most once, the job left open -
a marker that arrives at any hour is still the result, and a job closed
without its marker is corrected the next time the marker shows up.

One reply answers one job: two jobs for the same target do not share a
reply, and a reply that arrived after the newer job was filed belongs to
the newer job.

The group the job was dispatched IN gets one short line back as well - but
only for a job the bot gave ITSELF: the line asks the target to say the
conclusion in the group, in its own words.  A job the bot gave to somebody
ELSE is not reported by the target: its result comes back here, to the
dispatcher, and the dispatcher closes the loop - the delivery carries the
closing hint, which names the group and says how to close it once.
One job, one voice.  A job dispatched only in a private chat gets no line -
that is the server's rule (it reads the lane out of the host's transcript),
and this timer only asks it to post the line.

And the loop the dispatcher owes the group is watched too: a DELEGATED job
whose dispatcher has not let the group hear the conclusion gets one private
reminder (fifteen minutes after the result came back) and one line in the
group itself (thirty minutes, once) - unless the dispatcher already spoke
in that group, or has work of their own in flight.

UTF-8, no BOM, LF.
"""
import importlib.util
import json
import os
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
SERVER = os.path.join(HERE, "codync-outreach-mcp.py")


def load_server():
    """The MCP server, imported: the job file, the API and the rules live there."""
    if not os.path.isfile(SERVER):
        raise SystemExit("the MCP server is not next to this script: %s" % SERVER)
    spec = importlib.util.spec_from_file_location("codync_outreach", SERVER)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def log(message):
    print("[%s] %s" % (time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), message),
          flush=True)


def delivery_text(order, text, note="", closing="", has_group=False):
    """The message the caller finds in its own chat.

    The tail is where the loop is closed.  It is chosen by WHETHER THE JOB
    HAS A GROUP - not by whether this delivery happens to carry the note:
    the second delivery of a group job (the report that follows the
    acknowledgement) carries no note, and a private-chat tail there would
    tell the dispatcher that the group does not need to hear about the job.
    That is the opposite of the truth, and the skill text says a delivery
    without the note is a private job - so the tail has to be right on its
    own.
    """
    if has_group:
        if closing:
            how = "路径见下面的回群提示；"
        else:
            how = ("回群提示只在第一次回流里给过："
                   "如果这份活还没回过群，就回一次；回过就别再回；")
        tail = (
            "（这是自动回传，不是任何人的原话。这份活源自群「%s」："
            "结果由派活的这一方回群说明一次 —— %s"
            "同一件事已经说明过就别再派一遍；别人派出的活，结果会回到派它的人那里。）"
            % (order.get("originGroupName") or "源群", how))
    else:
        tail = (
            "（这是自动回传，不是任何人的原话。这份活是在**私聊**里派的，"
            "结果只回到这个私聊：群里没有它，也不需要有它。同一件事别再派一遍。）")
    return (
        "【outreach 回流】%s 交活回执：你派的「%s」有结果了。\n"
        "（它是在自己的私聊里回的，那段私聊你看不到，下面是它给回来的内容。）\n\n"
        "%s%s\n%s%s"
        % (order.get("targetBotName") or order.get("targetBotId"),
           order.get("title") or "（没有标题）", note, text, tail, closing)
    )


def deliver(server, order, seq, text, closing="", has_group=False):
    """Post the result into the caller's own chat: that wakes the caller."""
    message = delivery_text(order, text, "", closing, has_group)
    server.api("send", {
        "botId": order["callerBotId"],
        "text": message,
        # The same result twice is the same message: the host returns the entry
        # it already has for a repeated nonce.
        "clientNonce": "outreach-deliver-%s-%s" % (order["id"], seq),
        # Not the boss's words: it must not become one in the caller's memory.
        "pasted": [message],
    })


def notify_caller(server, order, text, nonce):
    """One message into the dispatcher's own chat: it wakes the dispatcher.

    Not the boss's words and not the target's (pasted), and the nonce is
    one per job and per kind of message, so the host keeps ONE entry for
    it even when the patrol would fire again.
    """
    caller_id = order.get("callerBotId")
    if not caller_id:
        return False
    try:
        server.api("send", {"botId": caller_id, "text": text,
                            "clientNonce": nonce, "pasted": [text]})
    except Exception:
        return False   # a nudge that cannot be sent must not kill the pass
    return True


def patrol_stale(server, order, replies, now):
    """Talk about a job that is running long.  Close nothing.

    Time no longer closes a job - the marker does.  What the timer does at
    the notify threshold is tell the dispatcher, once each:
      - a HEARTBEAT while the target's threads are still running (the work
        is simply long);
      - a STUCK ALERT when nothing is running and the target has gone
        quiet - it may have forgotten the marker, or its thread died.  The
        target's last words go out verbatim, so the dispatcher can judge,
        and the alert names the two ways out: a late marker (always
        accepted) or `reach_close`.
    An empty task list is NOT "running" (a thread list that is all finished
    or empty means the target is between turns): it belongs to the stuck
    branch, not the heartbeat.
    """
    created = order.get("createdAt") or 0
    if not created or now - created < server.STALE_NOTIFY_SECONDS * 1000:
        return
    if order.get("heartbeatAt") and order.get("stuckAlertAt"):
        return          # both said once; nothing left to say
    tasks, error = server.target_tasks(order["targetBotId"])
    if error is not None:
        return
    running = bool(tasks) and not server.tasks_are_terminal(tasks)
    elapsed_min = max(1, int((now - created) / 60000))
    short_id = order.get("shortId") or ""
    if running and not order.get("heartbeatAt"):
        text = ("⏳ 【outreach 提醒】你派的「%s」已经 %d 分钟没有收到完成标记"
                "（[OUTREACH_DONE:%s]）。"
                "对方的后台 thread 还在跑 —— 这是正常的，继续等；带标记的交卷"
                "什么时候到，什么时候回流。"
                % (order.get("title") or "那份活", elapsed_min, short_id))
        if notify_caller(server, order, text,
                         "outreach-heartbeat-%s" % order.get("id")):
            order["heartbeatAt"] = now
            server.write_order(order)
        return
    if not running and not order.get("stuckAlertAt"):
        # The report-writing grace: a thread that JUST ended usually means
        # the model is writing the final report right now.  Alerting inside
        # that window is a false alarm that begs for a reach_close - which
        # would kill the report seconds before it lands (measured live
        # 2026-11-29: alert at +31 s, report at +55 s).  Say nothing this
        # pass; a later pass can still alert, and the marker can still land.
        newest_thread = server.newest_thread_activity(order["targetBotId"])
        if newest_thread and now - newest_thread < server.STUCK_GRACE_SECONDS * 1000:
            return
        if replies:
            newest_at = replies[-1][2] or created
            silent_min = max(0, int((now - newest_at) / 60000))
            last_text = ((replies[-1][1].get("text") or "").strip())[:600]
        else:
            silent_min = elapsed_min
            last_text = "（这个私聊里还没有任何回复）"
        text = ("⚠️ 【outreach 告警】你派的「%s」已经 %d 分钟没有收到完成标记，"
                "对方现在没有在跑的后台 thread，最近一次说话是 %d 分钟前：\n\n"
                "%s\n\n它可能忘了写标记：要结果，让它补一条末行带%s的回复"
                "（多晚都算数）；不等了，就用 reach_close(to=\"%s\") 关单。"
                % (order.get("title") or "那份活", elapsed_min, silent_min,
                   last_text,
                   "[OUTREACH_DONE:%s]" % short_id,
                   order.get("targetBotName") or order.get("targetBotId") or "对方"))
        if notify_caller(server, order, text,
                         "outreach-stuck-%s" % order.get("id")):
            order["stuckAlertAt"] = now
            server.write_order(order)


def dispatcher_busy(server, order, orders, delivered_at):
    """Whether the dispatcher has work of their own in flight.

    A second hop means the loop is being worked, not forgotten: a
    downstream dispatch filed after this job's result came back (its own
    work order is the claim on the result), or the dispatcher's own
    background threads still running - the second hop of a verification is
    usually an `add_task`, which no job file records, so the thread list is
    the only witness it has.  When it cannot be told, the dispatcher counts
    as busy: a reminder that never fires is quieter than one that nags.
    """
    caller_id = order.get("callerBotId")
    if not caller_id:
        return True
    for other in orders:
        if not isinstance(other, dict) or other is order:
            continue
        if other.get("callerBotId") == caller_id \
                and (other.get("createdAt") or 0) >= delivered_at:
            return True
    try:
        tasks, error = server.target_tasks(caller_id)
    except Exception:
        return True
    if error is None and tasks and not server.tasks_are_terminal(tasks):
        return True
    return False


def close_check(server, order, orders, now):
    """The awaiting-close check for one DELEGATED job with a source group."""
    if not isinstance(order, dict):
        return
    if order.get("selfDispatch"):
        return          # a self-dispatch briefs the group by itself
    if order.get("state") != "delivered" or not order.get("deliveredAt"):
        return
    if not order.get("originGroupId") or not order.get("shortId"):
        return          # a private job stays private
    if order.get("closeRemindedAt") and order.get("closeEscalatedAt"):
        return          # both said once
    delivered_at = order.get("deliveredAt") or 0
    if now - delivered_at > server.AWAITING_CLOSE_ESCALATE_SECONDS * 2 * 1000:
        return          # an old loop: nagging it now would be noise
    elapsed = now - delivered_at
    if elapsed < server.AWAITING_CLOSE_REMIND_SECONDS * 1000:
        return
    # The speech window starts at the job's CREATION, not at the delivery:
    # a dispatcher who spoke about the job while it ran (and a job whose
    # delivery was healed long after the dispatcher had already reported)
    # has been heard - they are not the silent loop this patrol looks for.
    if server.dispatcher_spoke_in_group(order, order.get("createdAt") or 0):
        return
    if dispatcher_busy(server, order, orders, delivered_at):
        return
    elapsed_min = max(1, int(elapsed / 60000))
    if not order.get("closeRemindedAt"):
        text = ("[outreach] 你派的「%s」结果已经回到你的私聊 %d 分钟，"
                "源群「%s」还没有收到回群说明。"
                "如需让该群收到结果，可用 speak_in_group(to=你自己的名字, waitSeconds=0, "
                "message=一行触发语)，然后在群聊回合里用自己的话说明结果"
                "（细节可留在私聊）。"
                % (order.get("title") or "那份活", elapsed_min,
                   order.get("originGroupName") or "源群"))
        if notify_caller(server, order, text,
                         "outreach-close-%s" % order.get("id")):
            order["closeRemindedAt"] = now
            server.write_order(order)
        return
    if elapsed >= server.AWAITING_CLOSE_ESCALATE_SECONDS * 1000 \
            and not order.get("closeEscalatedAt"):
        if server.escalate_close(order):
            order["closeEscalatedAt"] = now
            server.write_order(order)
            log("the loop for 「%s」(%s) is still open after %d min - the "
                "group was told" % (order.get("title"), order.get("id"),
                                    elapsed_min))
        else:
            # Marked attempted anyway: a budget that refuses once will
            # refuse every pass, and a retry every 20 s is its own flood.
            order["closeEscalatedAt"] = now
            server.write_order(order)
            log("the loop for 「%s」(%s) is still open after %d min - the "
                "escalation could not post (the room's budget refused)"
                % (order.get("title"), order.get("id"), elapsed_min))


def awaiting_close_pass(server, orders, now):
    """The pass that watches the loop a dispatcher owes the group."""
    for order in orders:
        try:
            close_check(server, order, orders, now)
        except Exception as error:   # one bad job must not stop the others
            log("the awaiting-close check failed: %s: %s"
                % (order.get("id"), error))


def handle(server, order, now, consumed, bound=None):
    """One job: deliver its result if there is one.

    `consumed` maps a target to the seqs already delivered to somebody else,
    so one reply cannot satisfy two jobs of the same target.  `bound` is the
    (seq, at) of the NEXT job for the same target: a reply that arrived after
    that job was filed belongs to the newer job, not to this one.
    """
    if order.get("state") in ("expired", "aborted"):
        return False
    created = order.get("createdAt") or 0
    if order.get("state") == "pending" and now - created > server.ORDER_TTL * 1000:
        # Only a job that was never brought back expires.  A delivered job is
        # already done: calling it expired would be a lie, and it would hide
        # the delivery that actually happened.
        order["state"] = "expired"
        order["expiredAt"] = now
        server.write_order(order)
        log("expired: 「%s」(%s) - nobody fetched it" % (
            order.get("title"), order.get("targetBotName")))
        return False

    replies = server.target_replies(order["targetBotId"], order.get("sinceSeq") or 0)
    # The job's own replies: the ones that landed after the work order went
    # out, and not the ones that landed after the NEXT job for the same
    # target was filed (unless they carry this job's marker - the marker is
    # the exact assignment and it wins).  The server owns that rule, so the
    # timer and `reach_status` agree.
    replies = server.job_own_replies(order, replies, bound)
    # The stale patrol runs BEFORE the early returns: a job whose target has
    # gone completely silent (no replies at all) is the most stuck one, and
    # it is exactly the case the early return below used to hide.
    if order.get("state") == "pending":
        patrol_stale(server, order, replies, now)
    if not replies:
        return False
    tasks, error = server.target_tasks(order["targetBotId"])
    if error is not None:
        return False

    used = consumed.setdefault(order["targetBotId"], set())
    delivered_seq = order.get("deliveredSeq") or 0
    for seq, data, at in reversed(replies):
        if seq <= delivered_seq:
            break  # already delivered
        if seq in used:
            continue  # another job for this target already took this reply
        text = (data.get("text") or "").strip()
        # The same reply ages the server uses, so that the timer and
        # `reach_status` never disagree about the same reply.  Time closes
        # nothing: only the job's marker makes a reply final.
        flags = server.reply_flags(created, at)
        if not server.reply_is_final(text, tasks, short_id=order.get("shortId") or "",
                                     delivered=bool(order.get("deliveredSeq")),
                                     **flags):
            continue  # an unmarked reply is intermediate, whatever its age
        if order.get("deliveredText") == text:
            continue  # the same words again: nothing new to wake the caller for
        # The closing hint for a job that came from a group: the downstream
        # does not post into the group, so the dispatcher has to be told
        # which group to close the loop in.  It is computed ONCE here: the
        # recovery it may need reads the transcript.
        #
        # Two different questions, two different answers:
        #   `has_group` - does this job have a group at all?  The tail of
        #     the message depends on it, on EVERY delivery.
        #   `closing`   - the hint itself, on the first delivery only.
        group, reason = server.origin_group_of_job(order)
        has_group = bool(group)
        closing = server.dri_closing_note(order, group)
        if not order.get("selfDispatch") and reason in ("ambiguous",
                                                        "unreadable"):
            # The origin could not be told, and it was not simply a private
            # job: the group may be waiting and nobody would hear about it.
            # A silent gap is worse than a noisy log line.
            log("no group to close the loop in: %s (%s -> %s) - the origin "
                "could not be told: %s" % (
                    order.get("id"),
                    order.get("callerBotName") or order.get("callerBotId"),
                    order.get("targetBotName") or order.get("targetBotId"),
                    reason))
        if not order.get("selfDispatch"):
            deliver(server, order, seq, text, closing, has_group)
        # A self-dispatch delivers into the chat the result is ALREADY in:
        # the target is the caller, and its own chat holds the report.  A
        # copy would wake the bot for nothing - so the job is just closed.
        used.add(seq)
        order["state"] = "delivered"
        order["deliveredSeq"] = seq
        order["deliveredLen"] = len(text)
        order["deliveredText"] = text
        order["deliveredAt"] = now
        order["deliveries"] = (order.get("deliveries") or 0) + 1
        # The group the job was dispatched IN gets one short line back: the
        # line asks the target to say the conclusion in its own words.  A
        # job dispatched only in a private chat gets none.
        #
        # It happens BEFORE the job file is written, so that the brief's
        # "posted" mark lands in the same write as the delivery.  And it
        # has its own try/except: a brief that fails (the host is down, the
        # group was deleted) must not stop the delivery bookkeeping - an
        # exception that escaped here would leave the job unmarked and the
        # next pass would deliver it a second time.
        try:
            server.maybe_brief(order, now)
        except Exception as error:
            log("the group brief failed: 「%s」(%s): %s" % (
                order.get("title"), order.get("id"), error))
        server.write_order(order)
        log("delivered: 「%s」(%s) -> %s (seq=%s, %d chars)%s" % (
            order.get("title"), order.get("targetBotName"),
            order.get("callerBotName"), seq, len(text),
            "  [self-dispatch: the result was already in the bot's own chat]"
            if order.get("selfDispatch") else ""))
        return True
    return False


def main():
    server = load_server()
    now = server.now_ms()
    try:
        orders = server.read_orders()
    except Exception as error:
        log("the job files are unreadable: %s" % error)
        return 1
    # Oldest first: the older job has the first claim on the replies that
    # came in while it was the live one.
    orders.sort(key=lambda order: order.get("createdAt") or 0)
    # The boundaries live in the server: `reach_status` uses the same ones,
    # so the timer and the status never disagree about the same reply.
    bounds = server.job_bounds(orders)
    consumed = {}
    delivered = 0
    for order in orders:
        try:
            if handle(server, order, now, consumed, bounds.get(order.get("id"))):
                delivered += 1
        except Exception as error:  # one bad job must not stop the others
            log("failed: 「%s」(%s): %s" % (
                order.get("title"), order.get("id"), error))
    # Prune AFTER the pass: pruning first deletes a job's file, and handle()
    # then writes it again while logging "expired: nobody fetched it".
    server.prune_orders(orders, now)
    # The loop a dispatcher owes the group is watched after the deliveries:
    # a delivery may have armed it (a delegated job that just came back),
    # and the nudge must see the state THIS pass wrote.
    awaiting_close_pass(server, orders, now)
    if delivered:
        log("%d job(s) brought back" % delivered)
    return 0


if __name__ == "__main__":
    sys.exit(main())
