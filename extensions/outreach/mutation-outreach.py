#!/usr/bin/env python3
"""Mutation harness: prove the tests catch the old behaviour.

Each mutation reverts one fix in a COPY of the server; the suite must then
fail (red) on the check that covers that fix.  A mutation that leaves the
suite green means the fix is not covered by any test - which means the fix
could be undone without anybody noticing.

    python3 extensions/outreach/mutation-outreach.py

The server is in four files now - the server itself, the work order's
rules, the state between turns and the room's budget - so a mutation may
name the file it edits, and all four are copied into the temporary
directory (a mutated server that cannot load its own modules would fail
for the wrong reason).

Every mutation is labelled with what it is about: a state machine, a
lock, an idempotency rule or a safety guard.

The numbers in the names are stable labels for the rules they describe;
each mutation names the rule it checks.
"""
import io
import os
import shutil
import subprocess
import sys
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = HERE
SERVER = os.path.join(ROOT, "codync-outreach-mcp.py")
DELIVER = os.path.join(ROOT, "codync-outreach-deliver.py")
WORKORDER = os.path.join(ROOT, "codync-outreach-workorder.py")
STATE = os.path.join(ROOT, "codync-outreach-state.py")
ROOM = os.path.join(ROOT, "codync-outreach-room.py")
TESTS = os.path.join(ROOT, "tests", "test-outreach.py")
# Every file the server needs to run: the server, the delivery timer and
# the three modules it loads from its own directory.
COPIES = ["codync-outreach-mcp.py", "codync-outreach-deliver.py",
          "codync-outreach-workorder.py", "codync-outreach-state.py",
          "codync-outreach-room.py"]
NL = chr(10)
Q = chr(0x22)


def stage(tmp):
    """Copy the server and everything it needs into `tmp`."""
    for name in COPIES:
        shutil.copyfile(os.path.join(ROOT, name), os.path.join(tmp, name))
    return tmp


def run_suite(tmp):
    """The suite against the staged files.

    (the red checks, the output, the error output, whether it crashed)

    A suite that CRASHED is red too - a mutation that breaks the server
    outright is caught, not missed - but it is a different kind of red, and
    it is reported as one: a check that failed says which rule broke, a
    crash says nothing about which rule broke, only that the code no
    longer runs.  The caller prints the tail in both cases, so the crash is
    never a silent one.
    """
    proc = subprocess.run(
        [sys.executable, TESTS, os.path.join(tmp, "codync-outreach-mcp.py"),
         os.path.join(tmp, "codync-outreach-deliver.py")],
        capture_output=True, text=True, encoding="utf-8", errors="replace")
    out = proc.stdout or ""
    red = [l.strip() for l in out.splitlines()
           if l.strip().startswith("!!  ")]
    crashed = False
    if not red and proc.returncode != 0:
        crashed = True
        red = ["the suite CRASHED (exit %s)" % proc.returncode]
    return red, out, proc.stderr or "", crashed


def control():
    """The suite against an UNMODIFIED copy has to be green.

    Without this, a missing module file makes every mutation look
    "caught" - for the wrong reason.  The control is what tells green from
    red.
    """
    tmp = tempfile.mkdtemp(prefix="mut-control-")
    try:
        stage(tmp)
        red, out, err, _crashed = run_suite(tmp)
        if red:
            print("!! the control is RED: the suite fails before any mutation")
            for line in red[:8]:
                print("   %s" % line)
            for line in err.splitlines()[-14:]:
                print("   %s" % line)
            return False
        print("== control: the suite is green before any mutation")
        return True
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def mutate(name, old, new, expect_red=True, target="codync-outreach-mcp.py",
           category=""):
    """Copy the server, apply the mutation, run the suite."""
    tmp = tempfile.mkdtemp(prefix="mut-")
    try:
        stage(tmp)
        path = os.path.join(tmp, target)
        text = io.open(path, encoding="utf-8").read()
        if old not in text:
            print("!! %s: the pattern is not in %s" % (name, target))
            return False
        text = text.replace(old, new, 1)
        io.open(path, "w", encoding="utf-8", newline=NL).write(text)
        red, out, err, crashed = run_suite(tmp)
        print("== %s [%s]: %d red check(s)" % (name, category or "rule", len(red)))
        for line in red[:8]:
            print("   %s" % line)
        ok = bool(red) == expect_red
        print("   %s" % ("as expected" if ok else "NOT as expected"))
        if crashed:
            # A crash is a different kind of red: it says the code no longer
            # runs, not which rule broke.  The tail is printed so the crash
            # is never a silent one.
            print("   --- the suite CRASHED, not a check-level red ---")
            print("   --- stdout tail ---")
            for line in out.splitlines()[-14:]:
                print("   %s" % line)
            if err:
                print("   --- stderr tail ---")
                for line in err.splitlines()[-14:]:
                    print("   %s" % line)
        elif not red:
            print("   --- stdout tail ---")
            for line in out.splitlines()[-14:]:
                print("   %s" % line)
            if err:
                print("   --- stderr tail ---")
                for line in err.splitlines()[-14:]:
                    print("   %s" % line)
        return ok
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


results = []

# --- the control: the suite is green before anything is mutated ---------------
results.append(control())

# --- 15: the job id is the digest of the RAW parts, not of the cut body ---
# The old behaviour: the digest is taken over the composed text, so two
# work orders that differ only past the cut are one job.
# (The rule moved into codync-outreach-workorder.py.)
old = (
    "    parts_digest = json.dumps(" + NL +
    "        {" + Q + "goal" + Q + ": goal, " + Q + "context" + Q + ": context, "
    + Q + "acceptance" + Q + ": acceptance}," + NL +
    "        ensure_ascii=False, sort_keys=True)"
)
new = (
    "    parts_digest = json.dumps(" + NL +
    "        {" + Q + "goal" + Q + ": compose_work_order(goal, context, acceptance)}," + NL +
    "        ensure_ascii=False, sort_keys=True)"
)
results.append(mutate("15 the digest is over the raw parts", old, new,
                      target="codync-outreach-workorder.py",
                      category="state machine"))

# --- 19: the note is cut where the body is written, not before the id ---
# The old behaviour: the note is cut before the id is made, so two notes
# that differ only past the cut are one job.
old = (
    "        if len(note) > WORK_ORDER_MAX_NOTE:" + NL +
    "            note = note[:WORK_ORDER_MAX_NOTE] + \""
    + chr(0x2026) + "（过长，已截断）\"" + NL +
    "        lines += [\"\", \"补充：\", note]"
)
new = (
    "        lines += [\"\", \"补充：\", note]"
)
results.append(mutate("19 the note is cut in the body, not before the id",
                      old, new, target="codync-outreach-workorder.py",
                      category="state machine"))

# --- 13: a reply that answers no job of the caller is not the result ---
# The old behaviour: `order is None` fell through and the reply counted.
old = (
    "        if order is None:" + NL +
    "            # The reply answers no job of this caller: it is not the result" + NL +
    "            # of anything the caller dispatched, and the delivery timer" + NL +
    "            # would never bring it back either.  So it is not shown as a" + NL +
    "            # result - the caller must not read it as one." + NL +
    "            return False"
)
new = (
    "        if order is None:" + NL +
    "            return True"
)
results.append(mutate("13 a reply of no job is not the result", old, new,
                      category="state machine"))

# --- 14: one ownership rule, the timer's bound included ---
# The old behaviour: the status page takes the reply without the bound the
# delivery timer applies, so the two disagree about the same reply.
old = (
    "        for reply in job_own_replies(order, replies, bounds.get(order.get(\"id\"))):"
)
new = (
    "        for reply in job_own_replies(order, replies):"
)
results.append(mutate("14 the status uses the timer's bound", old, new,
                      category="state machine"))

# --- 16: a part cannot forge a section heading of its own ---
# The old behaviour: the parts are pasted in as they are, so a part can
# write its own heading and the target sees more than three sections.
old = (
    "        return " + chr(0x22) + chr(0x5c) + "n" + chr(0x22) + ".join(" +
    chr(0x22) + "  " + chr(0x22) + " + line for line in text.splitlines())"
)
new = (
    "        return " + chr(0x22) + chr(0x5c) + "n" + chr(0x22) + ".join(text.splitlines())"
)
results.append(mutate("16 a part cannot forge a section heading", old, new,
                      target="codync-outreach-workorder.py",
                      category="safety guard"))

# --- 17: the note has a maximum ---
# The old behaviour: the note is unbounded, so one call can put a
# megabyte into the target's chat.
old = "WORK_ORDER_MAX_NOTE = 4000"
new = "WORK_ORDER_MAX_NOTE = 100000000"
results.append(mutate("17 the note has a maximum", old, new,
                      target="codync-outreach-workorder.py",
                      category="safety guard"))

# --- 18: zero-width characters are not content ---
# The old behaviour: the length is counted over the raw text, so a goal
# made of zero-width spaces passes the ten-character gate.
old = (
    "def strip_invisible(text):" + NL
)
new = (
    "def strip_invisible(text):" + NL +
    "    return text" + NL
)
results.append(mutate("18 zero-width characters are not content", old, new,
                      target="codync-outreach-workorder.py",
                      category="safety guard"))

# --- 20: the origin of a dispatch: exactly one candidate, or none ---
# The old behaviour: the first candidate is taken, so two lanes running
# at once let a private dispatch inherit a group's origin - and the group
# would hear about work nobody dispatched there.
old = (
    "    if not matched or len(matched) != 1:" + NL +
    "        return None"
)
new = (
    "    if not matched:" + NL +
    "        return None"
)
results.append(mutate("20 the origin needs exactly one candidate", old, new,
                      category="safety guard"))

# --- 21: the brief is posted once ---
# The old behaviour: the job file's "the brief was posted" mark is not
# checked, so a second pass posts the line into the group again.
old = (
    "    if order.get(\"briefPostedAt\"):" + NL +
    "        return False           # it has been posted already" + NL
)
new = ""
results.append(mutate("21 the brief is posted once", old, new,
                      category="idempotency"))

# --- 22: the job file keeps the origin and the brief's mark ---
# The old behaviour: a writer that read the job file before the origin was
# written erases it, and the group never hears about the job.
old = (
    "    old_brief = current.get(\"briefPostedAt\") or 0" + NL +
    "    new_brief = incoming.get(\"briefPostedAt\") or 0" + NL +
    "    if old_brief and (not new_brief or old_brief < new_brief):" + NL +
    "        merged[\"briefPostedAt\"] = old_brief" + NL
)
new = ""
results.append(mutate("22 the job file keeps the origin and the brief's mark",
                      old, new, target="codync-outreach-state.py",
                      category="state machine"))

# --- 23: the brief names exactly one member ---
# The old behaviour: the line is posted without checking who it wakes, so
# a line that wakes two members (or the whole group) goes out.
old = (
    "        if woken_members(candidate, group, rows) == {target_id}:" + NL
)
new = (
    "        if True:" + NL
)
results.append(mutate("23 the brief names exactly one member", old, new,
                      category="safety guard"))

# --- 24: the background of a work order is fifteen characters ---
# The old behaviour: the background had to be forty characters, so a bot
# had to pad it - and padded text is not content.
old = "CONTEXT_MIN_CHARS = 15"
new = "CONTEXT_MIN_CHARS = 40"
results.append(mutate("24 the background is fifteen characters", old, new,
                      target="codync-outreach-workorder.py",
                      category="safety guard"))

# --- 25: a lock at the timeout boundary is still a lock ---
# The old behaviour: a lock that is only as old as the timeout is taken
# over, so "the wait timed out" turns into "the lock was stolen" - the one
# thing the timeout is there to prevent.
old = "        stale_after = max(self.timeout * 3, self.timeout + 30)"
new = "        stale_after = self.timeout"
results.append(mutate("25 a lock at the timeout boundary is still a lock",
                      old, new, target="codync-outreach-state.py",
                      category="lock"))

# --- 26: the origin is WRITTEN DOWN, not just found --------------------------
# The old behaviour: the detector finds the group, but the job file does not
# carry it.  Every check on the detector still passes, and the feature is
# dead: the group never hears about the work.
old = (
    "            \"originGroupId\": origin[\"id\"] if origin else \"\"," + NL
)
new = (
    "            \"originGroupId\": \"\"," + NL
)
results.append(mutate("26 the origin is written into the job file",
                      old, new, category="state machine"))

# --- 27: the same post is logged once ----------------------------------------
# The old behaviour: a crash between the post going out and the job file
# being written sends it again, and the room's log counts it twice - so the
# brief cap fires at half the rate.
old = (
    "        nonce = post.get(\"nonce\")" + NL +
    "        if nonce and any(entry.get(\"nonce\") == nonce for entry in posts):" + NL +
    "            return False" + NL
)
new = (
    "        nonce = post.get(\"nonce\")" + NL +
    "        if False:" + NL +
    "            return False" + NL
)
results.append(mutate("27 the same post is logged once", old, new,
                      target="codync-outreach-room.py",
                      category="idempotency"))

# --- 28: the task box is a LIST -----------------------------------------------
# The old behaviour: the kv row was read as a dict with a "tasks" key, but
# the live row IS the list - so the task was never found, and the brief
# named the job's title instead of the task.  The unit test had been
# written to the same wrong shape, so the suite was green.
old = (
    "    if isinstance(payload, dict):" + NL +
    "        payload = payload.get(\"tasks\") or []" + NL +
    "    if not isinstance(payload, list):" + NL +
    "        return []" + NL +
    "    return [task for task in payload if isinstance(task, dict)]"
)
new = (
    "    if not isinstance(payload, dict):" + NL +
    "        return []" + NL +
    "    return [task for task in (payload.get(\"tasks\") or [])" + NL +
    "            if isinstance(task, dict)]"
)
results.append(mutate("28 the task box is a list", old, new,
                      category="safety guard"))

# --- 29: a padded work order is not a work order ---------------------------
# The old behaviour: the length is counted over the raw text, so the
# punctuation and the placeholder words counted towards the minimum - and
# "同上" four times was a goal.
old = (
    "    body = work_order_body(text)" + NL +
    "    return len(\"\".join(ch for ch in body if ch.isalnum()))"
)
new = (
    "    return len(\"\".join(strip_invisible(text).split()))"
)
results.append(mutate("29 a padded work order is refused", old, new,
                      target="codync-outreach-workorder.py",
                      category="safety guard"))

# --- 30: the origin row has to be young ------------------------------------
# The old behaviour: every running row counts, however old it is - so the
# row a call that died left behind can stand in for this call, and a
# private dispatch inherits the dead call's group.
old = (
    "ORIGIN_MAX_AGE_MS = 60_000"
)
new = (
    "ORIGIN_MAX_AGE_MS = 600000000"
)
results.append(mutate("30 the origin row has to be young", old, new,
                      category="safety guard"))

# --- 31: the title has to carry THIS server's name --------------------------
# The old behaviour: the title is matched by suffix alone, so a tool of
# another server that happens to end in `reach` is taken for this one.
old = (
    "    if ORIGIN_NAMESPACE not in title:" + NL +
    "        return False" + NL
)
new = ""
results.append(mutate("31 the title carries this server's name", old, new,
                      category="safety guard"))

# --- 32: a refused brief is counted ----------------------------------------
# The old behaviour: the brief that could not name exactly one member was
# dropped without a word - and a feature that never fires looks exactly
# like a feature that never fires.
old = (
    "            count_room_event(group_id, \"refusedHandle\")" + NL
)
new = (
    "            pass" + NL
)
results.append(mutate("32 a refused brief is counted", old, new,
                      category="safety guard"))

# --- 33: only a self-dispatch briefs the group -------------------------------
# The old behaviour: every group job got a brief, so a delegate briefed the
# room over the dispatcher's head - measured live on job 76fde39a: three
# posts in the group and two voices for one job.
old = (
    "    if not order.get(" + Q + "selfDispatch" + Q + "):" + NL
)
new = (
    "    if False:" + NL
)
results.append(mutate("33 only a self-dispatch briefs the group", old, new,
                      category="safety guard"))

# --- 34: a brief does not reset the human's clock ---------------------------
# The old behaviour: the brief was counted as an answer, so it reset the
# "nobody answers" clock - the bots could keep a silent room open for
# ever, one question at a time.
old = (
    "    answered_at = max([post[" + Q + "at" + Q + "] for post in posts" + NL +
    "                       if not post[" + Q + "id" + Q + "] and not post[" + Q + "name" + Q + "]] or [0])"
)
new = (
    "    answered_at = max([post[" + Q + "at" + Q + "] for post in posts" + NL +
    "                       if (not post[" + Q + "id" + Q + "] and not post[" + Q + "name" + Q + "]) or is_brief(post)] or [0])"
)
results.append(mutate("34 a brief does not reset the human's clock", old, new,
                      target="codync-outreach-room.py",
                      category="safety guard"))

# --- 35: the human is found by the nonce, not by `pasted` -------------------
# The old behaviour: `pasted` decided who spoke - but upstream `pasted`
# holds the runs of a message the human did not type, so the boss's own
# pasted messages were filed as bot posts.
old = (
    "        if not is_tool_post(nonce):" + NL
)
new = (
    "        if not entry.get(" + Q + "pasted" + Q + "):" + NL
)
results.append(mutate("35 the human is found by the nonce", old, new,
                      target="codync-outreach-room.py",
                      category="safety guard"))

# --- 36: the brief quota counts since the human's last message ---------------
# The old behaviour: the cap counted the briefs of one window, so the
# briefs of a quiet room added up behind the boss's back.
old = (
    "        briefs = state.get(" + Q + "briefsSinceHuman" + Q + ") or 0"
)
new = (
    "        briefs = len([post for post in posts if is_brief(post)])"
)
results.append(mutate("36 the quota counts since the human spoke", old, new,
                      target="codync-outreach-room.py",
                      category="state machine"))

# --- 37: the response a brief started may not dispatch ----------------------
# The old behaviour: nothing stopped a dispatch made in the response a
# brief started - the loop was brief -> answer -> work -> brief.
old = (
    "    if not brief_started_this_turn(bot_id, turn, seq):" + NL +
    "        return"
)
new = (
    "    if True:" + NL +
    "        return"
)
results.append(mutate("37 the brief's turn cannot dispatch", old, new,
                      category="safety guard"))

# --- 38: the trigger is found by turn, not by seq ---------------------------
# The old behaviour: the trigger was "the newest user entry before this
# row" - but a brief that lands in the middle of a running response is
# newer by seq and starts no response, so the boss's own order would be
# refused.
old = (
    "            " + Q + "where bot_id=? and kind='user' and turn is not null and turn < ? " + Q + NL +
    "            " + Q + "order by turn desc, seq desc limit 5" + Q +
    ", (bot_id, int(turn))))"
)
new = (
    "            " + Q + "where bot_id=? and kind='user' and turn is not null and seq < ? " + Q + NL +
    "            " + Q + "order by seq desc limit 5" + Q +
    ", (bot_id, int(seq or 0))))"
)
results.append(mutate("38 the trigger is found by turn", old, new,
                      category="safety guard"))

# --- 39: a group does not reach outside itself ------------------------------
# The old behaviour: a dispatch made in a group could reach anybody, so
# the group was no boundary at all.
old = (
    "        refuse_cross_group_reach(origin, target, policy)" + NL
)
new = (
    "        pass" + NL
)
results.append(mutate("39 a group does not reach outside itself", old, new,
                      category="safety guard"))

# --- 40: the quota counts the briefs that went out -------------------------
# The old behaviour: the slot was not counted, so the room's count never
# grew and the cap never fired.
old = (
    "        room[" + Q + "briefsSinceHuman" + Q + "] = count + 1"
)
new = (
    "        room[" + Q + "briefsSinceHuman" + Q + "] = count"
)
results.append(mutate("40 the quota counts the briefs that went out", old, new,
                      target="codync-outreach-room.py",
                      category="state machine"))

# --- 41: a brief that did not go out gives its slot back -------------------
# The old behaviour: a refused brief still counted against the room, so a
# room ran out of briefs without ever having had them.
old = (
    "        room[" + Q + "briefsSinceHuman" + Q + "] = max(0, count - 1)"
)
new = (
    "        room[" + Q + "briefsSinceHuman" + Q + "] = count"
)
results.append(mutate("41 a brief that did not go out gives its slot back",
                      old, new, target="codync-outreach-room.py",
                      category="state machine"))

# --- 42: an upgrade does not hand the room a fresh quota -------------------
# The old behaviour: the count started at zero, so the briefs that already
# went out in that room were free.
old = (
    "                count = max(int(seed or 0), 0)"
)
new = (
    "                count = 0"
)
results.append(mutate("42 the quota is seeded from the transcript", old, new,
                      target="codync-outreach-room.py",
                      category="state machine"))

# --- 43: the delegated delivery carries the closing note --------------------
# The old behaviour: the result came back into the dispatcher's chat and
# the dispatcher was left to decide whether to close the loop in the
# group.  Measured live: the result sat in the private chat and the group
# never heard about the job - zero voices instead of one.
old = (
    "    group = job_group(order)"
)
new = (
    "    group = None"
)
results.append(mutate("43 the delegated delivery carries the closing note",
                      old, new, category="safety guard"))

# --- 44: the delivery does not leave the closing to the dispatcher ----------
# The old behaviour: the tail left the choice of whether to return to the
# group to the dispatcher - and that is exactly what kept the result
# sitting in its chat unanswered.
old = (
    "回群说明一次"
)
new = (
    "回群与否由你自己决定"
)
results.append(mutate("44 the delivery names the closing instead of asking",
                      old, new, target="codync-outreach-deliver.py",
                      category="safety guard"))

# --- 45: the recovery refuses to guess between two lanes --------------------
# The old behaviour: the recovery took the first group it found, so a job
# dispatched while two lanes were running at once (the dispatch's own
# answer was "private") could be reported into a group it was never
# dispatched in.
old = (
    "    if len(lanes) != 1:"
)
new = (
    "    if not lanes:"
)
results.append(mutate("45 the recovery refuses to guess between two lanes",
                      old, new, category="safety guard"))

# --- 46: the tail follows the job, not the note -----------------------------
# The old behaviour: the tail was chosen by whether THIS delivery carried
# the note.  The second delivery of a group job carries no note - and a
# private-chat tail there tells the dispatcher that the group does not
# need to hear about the job, which is the opposite of the truth.
old = (
    "    if has_group:"
)
new = (
    "    if closing:"
)
results.append(mutate("46 the delivery tail follows the job, not the note",
                      old, new, target="codync-outreach-deliver.py",
                      category="safety guard"))

# ============================ round 5 ============================
# The expert panel's ruling: time closes nothing, only the marker does.
# Each mutation below re-introduces one of the old behaviours and must
# turn at least one check red.

# --- 47: the marker is the only closer (ignored) -----------------------------
# The old behaviour: a marker in a reply did not make the reply final, so
# the job stayed open forever - the late marker never landed.
old = (
    NL + "    return has_marker(body, short_id)"
)
new = (
    NL + "    return False"
)
results.append(mutate("47 the marker alone closes a job (ignored)",
                      old, new, category="state machine"))

# --- 48: the marker is the only closer (always closes) -----------------------
# The opposite drift: every reply from a target closes the job, which is
# the 25-character-acknowledgement incident all over again.
old = (
    NL + "    return has_marker(body, short_id)"
)
new = (
    NL + "    return True"
)
results.append(mutate("48 the marker alone closes a job (always closes)",
                      old, new, category="state machine"))

# --- 49: the timer skips a closed job ----------------------------------------
# The old behaviour: only expired orders were skipped, so a job the
# dispatcher closed by hand kept being patrolled and could be re-delivered.
old = (
    '    if order.get("state") in ("expired", "aborted"):'
)
new = (
    '    if order.get("state") == "expired":'
)
results.append(mutate("49 the timer skips a closed job",
                      old, new, target="codync-outreach-deliver.py",
                      category="state machine"))

# --- 50: the heartbeat fires once --------------------------------------------
# The old behaviour: every pass sent another heartbeat, and a long job
# meant a heartbeat every three seconds in the caller's private chat.
old = (
    '    if running and not order.get("heartbeatAt"):'
)
new = (
    "    if running:"
)
results.append(mutate("50 the heartbeat fires once",
                      old, new, target="codync-outreach-deliver.py",
                      category="state machine"))

# --- 51: the stuck alert fires once ------------------------------------------
# The old behaviour: every pass re-alerted on the same silence.
old = (
    '    if not running and not order.get("stuckAlertAt"):'
)
new = (
    "    if not running:"
)
results.append(mutate("51 the stuck alert fires once",
                      old, new, target="codync-outreach-deliver.py",
                      category="state machine"))

# --- 52: the close reminder fires once ---------------------------------------
# The old behaviour: the reminder re-fired on every pass.
old = (
    '    if not order.get("closeRemindedAt"):'
)
new = (
    "    if False:"
)
results.append(mutate("52 the close reminder fires once",
                      old, new, target="codync-outreach-deliver.py",
                      category="state machine"))

# --- 53: the close escalation fires once -------------------------------------
# The old behaviour: the group nudge re-fired on every pass.
old = (
    '            and not order.get("closeEscalatedAt"):'
)
new = (
    "            and False:"
)
results.append(mutate("53 the close escalation fires once",
                      old, new, target="codync-outreach-deliver.py",
                      category="state machine"))

# --- 54: a refused brief tells the caller ------------------------------------
# The old behaviour: the budget's refusal was swallowed and a delivered
# job whose brief never posted looked exactly like one that did.
old = (
    "        # The room's budget refused the brief.  The caller is told - a" + NL +
    "        # swallowed brief must not look like a posted one." + NL +
    "        notify_brief_blocked(order, group, why)"
)
new = (
    "        pass  # the refusal is swallowed again"
)
results.append(mutate("54 a refused brief tells the caller",
                      old, new, category="safety guard"))

# --- 55: the whole lane is read ----------------------------------------------
# The old behaviour: the reply read went through the history API's 60-line
# window, so a marker older than 60 lines was invisible to the timer.
old = (
    "    replies = _db_replies(target_id, since)"
)
new = (
    "    replies = None"
)
results.append(mutate("55 the whole lane is read",
                      old, new, category="state machine"))

# --- 56: a late marker lands -------------------------------------------------
# The old behaviour: identical text was never delivered twice, so a
# late marker appended to already-delivered text could not come through.
old = (
    '    if order.get("deliveredText") == text:'
)
new = (
    "    if True:"
)
results.append(mutate("56 a late marker lands",
                      old, new, target="codync-outreach-deliver.py",
                      category="safety guard"))

# --- 57: the work order names the job in the task ----------------------------
# The panel's option-(a)-lite: the [JOB:<id>] tag in the task title makes
# a running thread identifiable; drop it and observability is gone.
old = (
    "把 [JOB:%s] 写在任务标题的最前面"
)
new = (
    "任务标题随意起"
)
results.append(mutate("57 the work order names the job in the task",
                      old, new, target="codync-outreach-workorder.py",
                      category="state machine"))

# --- 58: the lock release stays at four hours --------------------------------
# The one-job lock releases on age, but nothing closes: shrink the window
# and the release starts racing real long jobs.
old = (
    "JOB_STALE_SECONDS = 4 * 60 * 60"
)
new = (
    "JOB_STALE_SECONDS = 30 * 60"
)
results.append(mutate("58 the lock release stays at four hours",
                      old, new, category="state machine"))

# --- 59: the order lives a day -----------------------------------------------
# The chase/prune TTL: a marker up to a day late must still land, so a
# one-day order must not shrink to four hours.
old = (
    "ORDER_TTL = 24 * 60 * 60"
)
new = (
    "ORDER_TTL = 4 * 60 * 60"
)
results.append(mutate("59 the order lives a day",
                      old, new, category="state machine"))

# --- 60: the speech check fails open -----------------------------------------
# The old behaviour: an unreadable transcript was read as "the dispatcher
# did not speak", and the patrol nagged someone who had already reported.
old = (
    "    except sqlite3.Error:" + NL +
    "        return True"
)
new = (
    "    except sqlite3.Error:" + NL +
    "        return False"
)
results.append(mutate("60 the speech check fails open",
                      old, new, category="safety guard"))

# ============================ round 5.5 ============================
# The live acceptance found the false stuck alert and the boss ordered the
# [outreach] prefixes.  Each mutation re-introduces one old behaviour and
# must turn at least one check red.

# --- 61: the report-writing grace before the stuck alert --------------------
# The old behaviour: a thread that JUST ended alerted immediately - the
# live acceptance measured alert at +31 s, report at +55 s.
old = (
    "        if newest_thread and now - newest_thread < server.STUCK_GRACE_SECONDS * 1000:" + NL +
    "            return"
)
new = (
    "        if False:" + NL +
    "            return"
)
results.append(mutate("61 the report-writing grace before the stuck alert",
                      old, new, target="codync-outreach-deliver.py",
                      category="state machine"))

# --- 62: the thread lanes are read ------------------------------------------
# The old behaviour: the grace had no witness - every target looked like it
# had never run a thread, so the alert fired inside the report window.
old = (
    "            if config.get(" + Q + "threadOf" + Q + ") == target_id:" + NL +
    "                lanes.append(bot_id)"
)
new = (
    "            if False:" + NL +
    "                lanes.append(bot_id)"
)
results.append(mutate("62 the thread lanes are read",
                      old, new, category="state machine"))

# --- 63: the new relay marker is attributed ---------------------------------
# The old behaviour: [outreach · <name>] lines were nobody's posts - the
# flood guard and the loop guard both count by sender.
old = (
    "        return rest[len(" + Q + "·" + Q + "):].strip() or None"
)
new = (
    "        return None"
)
results.append(mutate("63 the new relay marker is attributed",
                      old, new, target="codync-outreach-room.py",
                      category="safety guard"))

# --- 64: the legacy relay marker is still attributed ------------------------
# The old behaviour: dropping the 【<who> 转达】 parse erased the sender of
# every historical row - the transcript history stops attributing.
old = (
    "    if not who.endswith(RELAY_SUFFIX):" + NL +
    "        return None"
)
new = (
    "    if True:" + NL +
    "        return None"
)
results.append(mutate("64 the legacy relay marker is still attributed",
                      old, new, target="codync-outreach-room.py",
                      category="safety guard"))

# --- 65: the system brief carries the [outreach] prefix ---------------------
# The old behaviour: the trigger line looked like the boss's own message.
old = (
    "    " + Q + "[outreach] @{handle} 后台任务（{name}）已完成，" + Q
)
new = (
    "    " + Q + "@{handle} 后台任务（{name}）已完成，" + Q
)
results.append(mutate("65 the system brief carries the [outreach] prefix",
                      old, new, target="codync-outreach-workorder.py",
                      category="safety guard"))


# --- 66: per-group mirror lanes are not reachable bots ----------------------
# The old behaviour: roster() included every groupchat-* mirror row, so every
# display name matched the canonical bot plus its per-group mirrors.
old = (
    "            if mirror_lane(bot_id, config):" + NL +
    "                continue  # a per-group mirror lane, not a canonical bot"
)
new = (
    "            if False:" + NL +
    "                continue  # a per-group mirror lane, not a canonical bot"
)
results.append(mutate("66 mirror lanes are not bots",
                      old, new, category="safety guard"))

# --- 67: preflight ignores mirror lanes -------------------------------------
old = (
    "                if mirror_lane(row_id, parsed):" + NL +
    "                    continue"
)
new = (
    "                if False:" + NL +
    "                    continue"
)
results.append(mutate("67 preflight ignores mirror lanes",
                      old, new, category="safety guard"))

print()
if all(results):
    print("every mutation was caught")
else:
    print("a mutation was NOT caught")
sys.exit(0 if all(results) else 1)
