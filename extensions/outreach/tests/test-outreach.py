#!/usr/bin/env python3
"""The outreach tool's own tests.

The rules are tested against the server file itself, with the host faked
out: a test that runs against a copy of the rules proves nothing about the
rules.

    python3 tests/test-outreach.py [server.py] [deliver.py]

Exit code 0: every check passed.

What is here:

  1. the pure rules, checked one by one (the room budget, what counts as a
     result, which replies belong to which job, one live job per target,
     the job-file merge);
  2. the completion marker (the result protocol): the marker a reply
     carries decides which job it answers;
  3. three mock-host cases: the dispatch race, a long acknowledgement
     followed by a short marked conclusion, and two out-of-order jobs with
     different markers.

UTF-8, no BOM, LF.
"""
import atexit
import importlib.util
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time

HERE = os.path.dirname(os.path.abspath(__file__))
DEFAULT_SERVER = os.path.join(os.path.dirname(HERE), "codync-outreach-mcp.py")

FAILURES = []


def expect(name, got, want):
    """One check: print it, and remember it when it fails."""
    ok = got == want
    print("  %s %s" % ("ok  " if ok else "!!  ", name))
    if not ok:
        FAILURES.append(name)
        print("      wanted %r, got %r" % (want, got))
    return ok


def load(path, name):
    """Import a python file by path."""
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


# --- the fake host ------------------------------------------------------------


class FakeHost:
    """The host, faked out.

    The server's calls are answered here, and the answers are recorded, so a
    test can see what would have been posted and to whom.
    """

    def __init__(self, module, bots):
        self.module = module
        self.bots = bots
        self.sends = []
        self.replies = []
        self.tasks = []
        # The task list of one bot: the host answers `chatCall` with the
        # tasks of the bot that was asked.
        self.tasks_by_bot = {}
        self.calls = []
        self.seq = 1000
        self.delay = 0.0
        module.api = self.api
        module.roster = self.roster
        module.resolve_bot = self.resolve_bot
        # The transcript database belongs to the host too.  Left alone, the
        # server would read the machine's REAL codync.db (the tests ran on a
        # box that has one) and take its empty answer for the truth - the
        # fake replies below would never be seen.  A path that cannot exist
        # sends every read to the history-API fallback, which is what the
        # answers above feed.
        module.DB_PATH = os.path.join(tempfile.gettempdir(),
                                      "no-such-transcript-%d.db" % os.getpid())

    def api(self, method, body, timeout=30):
        self.calls.append((method, timeout))
        if method == "send":
            if self.delay:
                time.sleep(self.delay)
            self.seq += 1
            self.sends.append(body)
            return {"entry": {"seq": self.seq}}
        if method == "history":
            return {"entries": list(self.replies)}
        if method == "chatCall":
            bot_id = body.get("botId") or ""
            return {"tasks": list(self.tasks_by_bot.get(bot_id, self.tasks))}
        return {}

    def roster(self):
        return dict(self.bots)

    def resolve_bot(self, name):
        wanted = (name or "").strip().lower()
        for bot in self.bots.values():
            if bot["kind"] == "group" or bot["deleted"] or bot["hidden"]:
                continue
            if wanted == bot["id"].lower() or wanted in self.module.handles(bot["name"]):
                return bot
        raise self.module.ToolError("no such bot: %s" % name)


def bot_row(bot_id, name, cwd, hidden=False, deleted=False, threadOf=None):
    """One bot in the fake roster (`threadOf` marks a background thread's lane)."""
    return {
        "id": bot_id,
        "name": name,
        "kind": "agent",
        "backend": "claude-code",
        "cwd": cwd,
        "hidden": hidden,
        "deleted": deleted,
        "groups": [],
        "threadOf": threadOf,
    }


def fresh_state(module):
    """Point the module's state at a directory of its own."""
    root = tempfile.mkdtemp(prefix="outreach-test-")
    # The directory goes away with the process: the suite runs on the VPS on
    # every install, and a leftover directory per check is litter nobody
    # asked for.
    atexit.register(shutil.rmtree, root, True)
    module.STATE_DIR = root
    module.PENDING_DIR = os.path.join(root, "pending")
    module.BUDGET_PATH = os.path.join(root, "budget.json")
    os.makedirs(module.PENDING_DIR, exist_ok=True)
    return root


def write_policy(module, payload):
    """Write the per-group policy file into the current state dir."""
    path = module.policy_path()
    parent = os.path.dirname(path)
    if parent and not os.path.isdir(parent):
        os.makedirs(parent, exist_ok=True)
    with open(path, "w", encoding="utf-8", newline="\n") as handle:
        json.dump(payload, handle, ensure_ascii=False)
    return path


# --- the helpers the new checks need --------------------------------------------


BOT_ID = "1d40b156"

# A work order that passes the rules: three parts, each long enough, and not
# the same text twice.  The rules are about the length of a part, so a
# "probe" or a "写三行结论" is not a work order any more.
GOAL = "把 outreach 的派活参数改成结构化三段并补上对应的测试"
CONTEXT = ("对方看不到群聊，所以背景和完成标准只能从调用者这里来；"
           "旧的 brief 是一段自由文本，缺了背景对方就得回头问一遍，"
           "这一轮把它固定成 goal / context / acceptance 三段。")
ACCEPTANCE = ("reach 和 reach_self 都接受三段参数，缺一段、太薄、"
              "或者写占位词都拒绝派活，并且补齐对应的测试用例。")


def work_order(index=0, goal=GOAL, context=CONTEXT, acceptance=ACCEPTANCE):
    """A work order for the tests: three parts, all of them long enough."""
    return {"goal": goal, "context": context, "acceptance": acceptance}


def write_transcript(rows, bot_id=BOT_ID):
    """A temp database with the `entries` table the guard reads.

    The rows are the ones of the real self-dispatch run of 2026-11-26:
    (seq, kind, turn, data).
    """
    root = tempfile.mkdtemp(prefix="outreach-transcript-")
    path = os.path.join(root, "codync.db")
    db = sqlite3.connect(path)
    try:
        db.execute("create table entries(seq integer primary key, bot_id text, "
                   "kind text, turn integer, data text)")
        for seq, kind, turn, data in rows:
            db.execute("insert into entries(seq, bot_id, kind, turn, data) "
                       "values (?,?,?,?,?)",
                       (seq, bot_id, kind, turn, json.dumps(data, ensure_ascii=False)))
        db.commit()
    finally:
        db.close()
    return path, root


def hold_lock(lock_path):
    """Hold a lock the way this platform's lock path holds it.

    Linux: a real flock.  Everywhere else: the lock file with this
    process's pid in it, which is what the portable lock path writes.
    The handle has to stay open for the lock to be held.
    """
    try:
        import fcntl
    except ImportError:
        fcntl = None
    handle = open(lock_path, "a+")
    if fcntl is not None:
        fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    else:
        handle.seek(0)
        handle.truncate()
        handle.write(str(os.getpid()))
        handle.flush()
    return handle


def lock_path_of(module, name):
    """The lock file of one state file."""
    return os.path.join(module.PENDING_DIR, name + ".lock")


# --- 1. the pure rules --------------------------------------------------------


def test_pure_rules(module):
    """The rules that need no host at all."""
    now = 1_000_000

    def state(posts, tripped=None):
        return {"posts": posts, "trippedAt": tripped}

    def post(bot_id, name, at, text="x"):
        return {"id": bot_id, "name": name, "text": text, "at": at}

    def attempt(bot_id, name, text="d", at=None):
        return {"id": bot_id, "name": name, "text": text, "now": at or now}

    def human(at):
        return post("", "", at)

    checks = [
        ("a normal post is allowed",
         module.decide_room_post(state([post("botA", "A", now - 1000)]),
                                 attempt("botD", "D"))[0], True),
        ("a loop is refused",
         module.decide_room_post(state([post("botA", "A", now - 3000),
                                        post("botB", "B", now - 2000),
                                        post("botC", "C", now - 1000)]),
                                 attempt("botA", "A"))[1], "ring"),
        ("a loop needs three different bots",
         module.decide_room_post(state([post("botA", "A", now - 3000),
                                        post("botB", "B", now - 2000),
                                        post("botB", "B", now - 1000)]),
                                 attempt("botA", "A"))[0], True),
        ("a tripped room refuses everything",
         module.decide_room_post(state([], now - 1000), attempt("botX", "X"))[1], "breaker"),
        ("a flood is refused",
         module.decide_room_post(state([post("botA", "A", now - 100 * i) for i in range(10)]),
                                 attempt("botA", "A"))[1], "sender-rate"),
        ("a room nobody answers is refused",
         module.decide_room_post(state([post("bot%d" % i, "B%d" % i, now - 1000 * (i + 1))
                                        for i in range(4)]),
                                 attempt("botD", "D"))[1], "escalate"),
        ("the human's own message opens the room again",
         module.decide_room_post(state([post("botA", "A", now - 5000), human(now - 10)]),
                                 attempt("botD", "D"))[0], True),
        ("an acknowledgement is not the result",
         module.reply_is_final("收到", []), False),
        ("a long reply without a shortId is never the result",
         module.reply_is_final("结论：可以落地。" * 12, []), False),
        ("a short reply is not the result on the grace alone",
         module.reply_is_final("收到", [], grace_over=True), False),
        ("a running thread holds a short reply back",
         module.reply_is_final("收到", [{"status": "running"}]), False),
        ("a long reply without a shortId does not come back while a thread runs",
         module.reply_is_final("结论：可以落地。" * 12, [{"status": "running"}]), False),
        ("a job past the lock-release limit still needs its marker",
         module.reply_is_final("收到", [{"status": "running"}], stale_over=True), False),
        ("an acknowledgement with grace and stale is still not the result",
         module.reply_is_final("收到", [], grace_over=True, stale_over=True), False),
        ("a job is answered only by the replies that came after it",
         [reply[0] for reply in module.job_replies(
             {"sinceSeq": 500, "sinceAt": 0},
             [(100, {"text": "old"}, 1), (600, {"text": "new"}, 2)])], [600]),
        ("a reply from before the dispatch is not this job's answer",
         [reply[0] for reply in module.job_replies(
             {"sinceSeq": 50, "sinceAt": 900},
             [(100, {"text": "before"}, 100), (600, {"text": "after"}, 1000)])], [600]),
        ("a raw post is attributed by the tool's own log",
         module.merge_posts(
             [{"id": "", "name": "（没有标记的投递）", "text": "raw", "at": 10, "nonce": "n1"}],
             [{"id": "botA", "name": "A", "text": "raw", "at": 10, "nonce": "n1"}])[0]["id"], "botA"),
        ("a tagged post is counted once, not twice",
         len(module.merge_posts(
             [{"id": "botA", "name": "A", "text": "x", "at": 10, "nonce": "n1"}],
             [{"id": "botA", "name": "A", "text": "x", "at": 10, "nonce": "n1"}])), 1),
        ("a post without a nonce is counted once, not twice",
         len(module.merge_posts(
             [{"id": "", "name": "（没有标记的投递）", "text": "x", "at": 11000}],
             [{"id": "botA", "name": "A", "text": "x", "at": 10000, "nonce": "n1"}])), 1),
        ("a name is not an everyone-mention",
         bool(module.EVERYONE_MENTION.search("@Allan 请看")), False),
        ("an address is not an everyone-mention",
         bool(module.EVERYONE_MENTION.search("写给 user@all.com")), False),
        ("@all is an everyone-mention",
         bool(module.EVERYONE_MENTION.search("@all 大家好")), True),
        ("@ 所有人 is an everyone-mention",
         bool(module.EVERYONE_MENTION.search("@ 所有人 看看")), True),
        # One live job per target: two jobs for the same bot at the same time
        # cannot be told apart afterwards, so the second one is refused.
        ("a live job for the same target blocks a second one",
         (module.blocking_job("T", [{"targetBotId": "T", "state": "pending",
                                     "createdAt": now - 1000}], now) or {}).get("targetBotId"), "T"),
        ("a delivered job does not block",
         module.blocking_job("T", [{"targetBotId": "T", "state": "delivered",
                                     "createdAt": now - 1000}], now), None),
        ("a job for another target does not block",
         module.blocking_job("T", [{"targetBotId": "U", "state": "pending",
                                     "createdAt": now - 1000}], now), None),
        ("a job that waited longer than the stale limit does not block",
         module.blocking_job("T", [{"targetBotId": "T", "state": "pending",
                                     "createdAt": now - (module.JOB_STALE_SECONDS + 60) * 1000}],
                             now), None),
        # Two writers, one job file: the further along one wins, so a delivered
        # job never goes back to pending.
        ("a delivered job is not written back to pending",
         module.merge_orders({"id": "j", "state": "delivered", "deliveredSeq": 100,
                               "deliveredText": "r", "deliveries": 1},
                              {"id": "j", "state": "pending", "deliveredSeq": None,
                               "deliveries": 0})["state"], "delivered"),
        ("the newer delivery wins",
         module.merge_orders({"id": "j", "state": "delivered", "deliveredSeq": 120,
                               "deliveredText": "later", "deliveries": 2},
                              {"id": "j", "state": "delivered", "deliveredSeq": 100,
                               "deliveredText": "earlier", "deliveries": 1})["deliveredText"],
         "later"),
        ("the delivery count is the highest one",
         module.merge_orders({"id": "j", "state": "delivered", "deliveredSeq": 100,
                               "deliveries": 1},
                              {"id": "j", "state": "pending", "deliveries": 0})["deliveries"], 1),
        # A closed job keeps its close record when a stale writer writes
        # back: an aborted without who/when/why is an audit hole.
        ("an aborted job keeps its close record through a stale write",
         module.merge_orders({"id": "j", "state": "aborted", "abortedAt": 5,
                               "abortNote": "对方挂了", "heartbeatAt": 3},
                              {"id": "j", "state": "pending", "deliveries": 0})["abortNote"],
         "对方挂了"),
        ("an aborted job keeps its patrol timestamps",
         module.merge_orders({"id": "j", "state": "aborted", "abortedAt": 5,
                               "abortNote": "n", "heartbeatAt": 3},
                              {"id": "j", "state": "pending"})["heartbeatAt"], 3),
        # The same seq from two writers: the one that carries the text wins,
        # or the delivery record would be a seq with nothing attached.
        ("a delivery record keeps its text when the other writer has none",
         module.merge_orders({"id": "j", "state": "delivered", "deliveredSeq": 100,
                               "deliveredText": "the result", "deliveries": 1},
                              {"id": "j", "state": "delivered", "deliveredSeq": 100,
                               "deliveredText": None, "deliveries": 1})["deliveredText"],
         "the result"),
    ]
    for name, got, want in checks:
        expect(name, got, want)

    # The [outreach] markers (round 5.5): a group line says who speaks, and
    # a boss can tell at a glance which lines the tool posted.
    expect("the new relay marker names its sender",
           module.relay_sender("[outreach · Bob] 结论是三行"), "Bob")
    expect("a bare [outreach] is the system's line, not a sender",
           module.relay_sender("[outreach] @Alice 后台任务（x）已完成"), None)
    expect("the legacy marker still names its sender",
           module.relay_sender("【Bob 转达】结论是三行"), "Bob")
    expect("no marker is no sender",
           module.relay_sender("@Alice 请确认一下"), None)
    expect("a lookalike prefix is not a relay",
           module.relay_sender("[outreachx] hello"), None)
    brief = module.workorder.compose_brief_line("Alice", "abcd1234")
    expect("the brief line carries the [outreach] system prefix",
           brief.startswith("[outreach] @Alice 后台任务（abcd1234）已完成"), True)
    expect("the brief ask is not the rigid template",
           "拍板的点" in brief, False)
    expect("the brief keeps the no-second-dispatch rule",
           "别再派一遍活" in brief, True)
    expect("the brief fits the budget", len(brief) <= module.BRIEF_MAX_CHARS, True)
    long_brief = module.workorder.compose_brief_line("Bob", "", title="很长" * 60)
    expect("a long title is cut to the budget",
           len(long_brief), module.BRIEF_MAX_CHARS)
    expect("the cut brief still ends with the instruction",
           long_brief.endswith("别再派一遍活。"), True)


# --- 2. the completion marker -------------------------------------------------


def test_marker(module):
    """The result protocol: the marker decides which job a reply answers."""
    short = "1a2b3c4d"
    marker = "[OUTREACH_DONE:%s]" % short
    other = "[OUTREACH_DONE:9f8e7d6c]"

    expect("the marker is the job's own",
           module.job_marker(short), marker)
    expect("a reply ending with the marker carries it",
           module.has_marker("结论：做完了。\n" + marker, short), True)
    expect("a reply without the marker does not carry it",
           module.has_marker("结论：做完了。", short), False)
    expect("another job's marker is not this job's marker",
           module.has_marker("结论：做完了。\n" + other, short), False)
    expect("the marker has to be at the end",
           module.has_marker(marker + "\n还没写完", short), False)
    expect("the marker a reply claims is read out of it",
           module.reply_marker("做完了 " + other), "9f8e7d6c")
    expect("a reply without a marker claims nothing",
           module.reply_marker("做完了"), "")

    # The marked reply is the result, whatever its length and whatever the
    # target's thread list says.
    expect("a marked reply is the result even while a thread runs",
           module.reply_is_final("好\n" + marker, [{"status": "running"}], short_id=short), True)
    expect("a marked reply is the result even when it is one word",
           module.reply_is_final(marker, [], short_id=short), True)
    expect("a marked reply is the result no matter how old the job is",
           module.reply_is_final(marker, [], stale_over=True, short_id=short), True)
    # An unmarked reply is intermediate FOREVER: time closes nothing.  (The
    # old rules delivered an unmarked reply once the job had "waited long
    # enough", and that is how a 25-character acknowledgement became the
    # recorded result of an 86-minute job.)
    expect("a long unmarked reply is only intermediate",
           module.reply_is_final("做完了。" * 40, [], short_id=short), False)
    expect("a long unmarked reply does not come back when the job timed out",
           module.reply_is_final("做完了。" * 40, [], stale_over=True, short_id=short), False)
    expect("even a bare ack stays intermediate when the job timed out",
           module.reply_is_final("收到", [{"status": "running"}],
                                 stale_over=True, short_id=short), False)
    expect("a long unmarked reply does not come back on the grace alone",
           module.reply_is_final("做完了。" * 40, [], grace_over=True, short_id=short), False)
    expect("a running thread holds an unmarked reply back",
           module.reply_is_final("做完了。" * 40, [{"status": "running"}],
                                 grace_over=True, short_id=short), False)
    # Another job's marked reply is not this job's - and never will be.
    expect("another job's marked reply is not this job's result",
           module.reply_is_final("别人的活\n" + other, [], stale_over=True, short_id=short), False)
    # A job that already has its result does not take an unmarked reply that
    # shows up later: that one belongs to the work order running now.
    expect("a delivered job does not take an unmarked reply",
           module.reply_is_final("别的活的结果", [], grace_over=True, short_id=short,
                                 delivered=True), False)
    expect("a delivered job still takes a marked second report",
           module.reply_is_final("补充\n" + marker, [], short_id=short, delivered=True), True)
    # A job without a shortId has no marker it could carry: never final.
    expect("a job without a shortId does not use the length rule",
           module.reply_is_final("结论：可以落地。" * 12, []), False)
    expect("a job without a shortId is never final, even when old",
           module.reply_is_final("收到", [], grace_over=True, stale_over=True), False)


# --- 3. the mock-host cases ---------------------------------------------------


def test_dispatch_race(module):
    """Two agents dispatch to the same target at the same time.

    Only one work order may go out: two jobs for one target cannot be told
    apart afterwards.  The check and the send have to be under one lock, or
    both agents read "no live job" and both send.
    """
    fresh_state(module)
    bots = {
        "caller": bot_row("caller", "Bob - CEO", os.getcwd()),
        "target": bot_row("target", "Alice - CTO", "/tmp/somewhere-else"),
    }
    host = FakeHost(module, bots)
    host.delay = 0.2  # the window where both agents would see an empty board

    results = []

    def dispatch(index):
        try:
            module.tool_reach({"to": "Alice", "title": "同一份活",
                                "goal": "%s 第 %d 份" % (GOAL, index),
                                "context": CONTEXT,
                                "acceptance": ACCEPTANCE})
            results.append("sent")
        except module.ToolError as error:
            results.append("refused")

    threads = [threading.Thread(target=dispatch, args=(index,))
               for index in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    expect("the race sends one work order, not two", len(host.sends), 1)
    orders = module.read_orders()
    expect("the race files one job, not two", len(orders), 1)
    expect("the race refuses the second dispatch", results.count("refused"), 1)
    short_ids = [order.get("shortId") or "" for order in orders]
    expect("every dispatched job has a non-empty 8-hex shortId",
           bool(short_ids) and all(
               len(short_id) == 8
               and all(char in "0123456789abcdef" for char in short_id)
               for short_id in short_ids), True)


def test_ack_then_marked_result(module, deliver):
    """A long acknowledgement, then a short marked conclusion.

    The length rule used to make the long acknowledgement the result.  With
    the marker, the marked conclusion is the result - and the delivery
    brings that one back.
    """
    fresh_state(module)
    bots = {
        "caller": bot_row("caller", "Bob - CEO", os.getcwd()),
        "target": bot_row("target", "Alice - CTO", "/tmp/somewhere-else"),
    }
    host = FakeHost(module, bots)
    module.tool_reach({"to": "Alice", "title": "写个结论",
                        "goal": GOAL, "context": CONTEXT, "acceptance": ACCEPTANCE})
    order = module.read_orders()[0]
    short = order["shortId"]

    ack = "收到，我先看一下，这件事我会在自己的线程里跑完再把结论发回来。" * 2
    conclusion = "已落地。\n[OUTREACH_DONE:%s]" % short
    since = order["sinceAt"]
    host.replies = [
        {"kind": "agent", "seq": order["sinceSeq"] + 1, "createdAt": since + 1,
         "data": {"text": ack}},
        {"kind": "agent", "seq": order["sinceSeq"] + 2, "createdAt": since + 2,
         "data": {"text": conclusion}},
    ]
    host.tasks = []

    expect("the acknowledgement is not the result",
           module.reply_is_final(ack, [], short_id=short), False)
    expect("the marked conclusion is the result",
           module.reply_is_final(conclusion, [], short_id=short), True)

    delivered = deliver.handle(module, order, module.now_ms(), {}, None)
    expect("the marked conclusion is delivered", delivered, True)
    expect("one message goes back to the caller", len(host.sends), 2)
    back = host.sends[-1]["text"]
    expect("the delivery carries the marked conclusion", short in back, True)
    expect("the delivery does not lead with the acknowledgement",
           back.startswith("【outreach 回流】"), True)


def test_two_jobs_two_markers(module, deliver):
    """Two jobs for one target, out of order, with different markers.

    The older job's answer must not be taken by the newer one, and the newer
    job's answer must not be taken by the older one.  The marker is what
    tells them apart.
    """
    fresh_state(module)
    bots = {
        "caller": bot_row("caller", "Bob - CEO", os.getcwd()),
        "target": bot_row("target", "Alice - CTO", "/tmp/somewhere-else"),
    }
    host = FakeHost(module, bots)

    now = module.now_ms()
    older = {
        "id": "job-a", "nonce": "n-a", "shortId": "aaaa1111",
        "callerBotId": "caller", "callerBotName": "Bob - CEO",
        "targetBotId": "target", "targetBotName": "Alice - CTO",
        "title": "旧的活", "sinceSeq": 100, "sinceAt": now, "createdAt": now,
        "state": "pending", "deliveredSeq": None, "deliveries": 0,
    }
    newer = {
        "id": "job-b", "nonce": "n-b", "shortId": "bbbb2222",
        "callerBotId": "caller", "callerBotName": "Bob - CEO",
        "targetBotId": "target", "targetBotName": "Alice - CTO",
        "title": "新的活", "sinceSeq": 200, "sinceAt": now + 1000, "createdAt": now + 1000,
        "state": "pending", "deliveredSeq": None, "deliveries": 0,
    }
    module.write_order(older)
    module.write_order(newer)

    # The newer job answers first, the older one later.
    host.replies = [
        {"kind": "agent", "seq": 250, "createdAt": now + 1500,
         "data": {"text": "新的活做完了。\n[OUTREACH_DONE:bbbb2222]"}},
        {"kind": "agent", "seq": 300, "createdAt": now + 2000,
         "data": {"text": "旧的活做完了。\n[OUTREACH_DONE:aaaa1111]"}},
    ]
    host.tasks = []

    orders = [older, newer]
    bounds = module.job_bounds(orders)
    consumed = {}
    deliver.handle(module, older, module.now_ms(), consumed, bounds.get("job-a"))
    deliver.handle(module, newer, module.now_ms(), consumed, bounds.get("job-b"))

    texts = [send["text"] for send in host.sends]
    old_back = [text for text in texts if "aaaa1111" in text]
    new_back = [text for text in texts if "bbbb2222" in text]
    expect("the older job gets its own marked answer", len(old_back), 1)
    expect("the newer job gets its own marked answer", len(new_back), 1)
    expect("neither job takes the other's answer",
           any("bbbb2222" in text for text in old_back), False)


def test_reach_self(module):
    """The self-dispatch: into the caller's own chat, with its three guards."""
    fresh_state(module)
    bots = {
        "caller": bot_row("caller", "Bob - CEO", os.getcwd()),
        "target": bot_row("target", "Alice - CTO", "/tmp/somewhere-else"),
    }
    host = FakeHost(module, bots)

    module.tool_reach_self({"title": "自派一份活",
                             "goal": "算出 1..10 的和并写下来",
                             "context": "这只是自检用的活，目的是看私聊里的后台 thread 能不能起来，"
                                        "所以不需要接外部的东西，也不会碰任何文件。",
                             "acceptance": "把那个数写在回复里，并按交活格式写完成标记，别忘了写。"})
    expect("the self-dispatch goes into the caller's own chat",
           host.sends[-1]["botId"], "caller")
    expect("the work order is tagged as a self-dispatch",
           host.sends[-1]["text"].startswith("【自派】"), True)
    expect("the work order carries the completion marker",
           "[OUTREACH_DONE:" in host.sends[-1]["text"], True)
    expect("the self-dispatch is filed as one job", len(module.read_orders()), 1)
    expect("the job is marked as a self-dispatch",
           module.read_orders()[0].get("selfDispatch"), True)

    # A second one right away: one live job per target, and the cooldown.
    refused = False
    try:
        module.tool_reach_self({"title": "再来一份",
                                 "goal": "算出 1..20 的和并写下来",
                                 "context": "第二份自检用的活：同样只是看看私聊里的后台 thread "
                                            "能不能起来，不接外部的东西，也不碰文件。",
                                 "acceptance": "把那个数写在回复里，并按交活格式写完成标记，别忘了写。"})
    except module.ToolError:
        refused = True
    expect("a second self-dispatch is refused", refused, True)
    expect("the second self-dispatch did not go out", len(host.sends), 1)

    # The turn that a self-dispatch started may not dispatch itself again.
    # The guard that decides this is driven in test_self_dispatch_guard,
    # against a real transcript; here the job of that turn has been
    # delivered, so the guard does not hold it any more and the next
    # self-dispatch goes out.
    order = module.read_orders()[0]
    order["state"] = "delivered"
    order["createdAt"] = module.now_ms() - 10 * 60 * 1000
    module.write_order(order)
    refused = False
    try:
        module.tool_reach_self({"title": "第三份",
                                 "goal": "算出 1..30 的和并写下来",
                                 "context": "第三份自检用的活：上一份已经交完了，这次再起一个后台 "
                                            "thread 看看，不接外部的东西，也不碰文件。",
                                 "acceptance": "把那个数写在回复里，并按交活格式写完成标记，别忘了写。"})
    except module.ToolError:
        refused = True
    expect("a delivered self-dispatch does not hold the turn guard",
           refused, False)
    expect("the third self-dispatch went out", len(host.sends), 2)


def test_self_dispatch_delivery(module, deliver):
    """A self-dispatch closes its job without posting a copy.

    The target IS the caller: its own chat already holds the report, so a
    copy would only wake the bot for nothing.
    """
    fresh_state(module)
    bots = {
        "caller": bot_row("caller", "Alice - CTO", os.getcwd()),
    }
    host = FakeHost(module, bots)
    now = module.now_ms()
    order = {
        "id": "job-self", "nonce": "n-self", "shortId": "cccc3333",
        "callerBotId": "caller", "callerBotName": "Alice - CTO",
        "targetBotId": "caller", "targetBotName": "Alice - CTO",
        "title": "自派", "sinceSeq": 100, "sinceAt": now, "createdAt": now,
        "state": "pending", "deliveredSeq": None, "deliveries": 0,
        "selfDispatch": True,
    }
    module.write_order(order)
    host.replies = [
        {"kind": "agent", "seq": 150, "createdAt": now + 100,
         "data": {"text": "做完了。\n[OUTREACH_DONE:cccc3333]"}},
    ]
    host.tasks = []

    delivered = deliver.handle(module, order, module.now_ms(), {}, None)
    expect("the self-dispatch job is closed", delivered, True)
    expect("no copy is posted into the bot's own chat", len(host.sends), 0)
    expect("the job is marked delivered",
           module.read_orders()[0].get("state"), "delivered")


# --- 4. the fallback and the stale limit ---------------------------------------


def test_fallback_rules(module):
    """What the reply ages mean now.

    With the marker protocol in play, the marker is the ONLY thing that
    closes a job: neither the reply's age nor the job's age delivers
    anything.  The reply ages still exist - the grace holds an
    acknowledgement back in the protocol-less legacy branch, and the
    lock-release limit lets a stuck job let go of the one-job lock - but
    they CLOSE nothing.  Time only talks (the stale patrol), and the
    patrol's thresholds are measured in minutes.
    """
    long_reply = "做完了。" * 40
    ack = "收到"

    # The lock-release limit is now four hours, and it releases a lock; it
    # does not deliver anything.
    expect("the lock-release limit is four hours",
           module.JOB_STALE_SECONDS, 4 * 60 * 60)
    expect("the chase TTL is a day (a late marker must still land)",
           module.ORDER_TTL, 24 * 60 * 60)
    expect("the notify threshold is half an hour",
           module.STALE_NOTIFY_SECONDS, 30 * 60)
    expect("a long unmarked reply without a shortId is never final",
           module.reply_is_final(long_reply, []), False)
    expect("an ack is not final on the grace alone",
           module.reply_is_final(ack, [], grace_over=True), False)
    expect("an ack is not final when the job goes stale",
           module.reply_is_final(ack, [{"status": "running"}], stale_over=True), False)
    expect("an ack is not final on grace and stale together",
           module.reply_is_final(ack, [], grace_over=True, stale_over=True), False)

    # The timers, and the ones both the timer and `reach_status` use.
    now = module.now_ms()
    created = now - 10 * 60 * 1000
    flags = module.reply_flags(created, now - 6 * 60 * 1000)
    expect("the grace is the reply's own age", flags["grace_over"], True)
    expect("a ten minute old job is not stale", flags["stale_over"], False)
    expect("a reply that just arrived is not over the grace",
           module.reply_flags(created, now)["grace_over"], False)
    expect("a job past the lock-release limit is stale",
           module.reply_flags(now - (module.JOB_STALE_SECONDS + 60) * 1000,
                              now)["stale_over"], True)
    # A reply that belongs to no job at all: it is not stale, or every
    # reply would be the result of every job.
    expect("a reply without a job is not stale",
           module.reply_flags(0, now)["stale_over"], False)


def test_marker_parser(module):
    """One parser for the marker: the last line, without its decoration."""
    short = "1a2b3c4d"
    other = "9f8e7d6c"
    marker = "[OUTREACH_DONE:%s]" % short
    other_marker = "[OUTREACH_DONE:%s]" % other

    expect("a marker in backticks is the marker",
           module.has_marker("结论\n`%s`" % marker, short), True)
    expect("a marker in asterisks is the marker",
           module.has_marker("结论\n**%s**" % marker, short), True)
    expect("a marker followed by a full stop is the marker",
           module.has_marker("结论\n%s。" % marker, short), True)
    expect("a marker before a closing fence is the marker",
           module.has_marker("结论\n%s\n```" % marker, short), True)
    expect("a marker on an earlier line is not the marker",
           module.has_marker("%s\n还没写完" % marker, short), False)
    expect("a marker quoted in the body claims nothing",
           module.reply_marker("上一份活是 %s\n这一份还没做完" % other_marker), "")
    expect("a wrapped marker is claimed",
           module.reply_marker("做完了 `%s`" % other_marker), other)
    expect("a marker in the body does not take the marker away",
           module.reply_marker("上一份活是 %s\n结论：%s" % (other_marker, marker)), short)
    # The point of the shared parser: a reply that talks about an older
    # job's marker does not close this job.  (There is no fallback any
    # more - only the marker closes - so the parser decides everything.)
    expect("a quoted marker does not close this job",
           module.reply_is_final(
               "上一份活是 %s\n这一份的结论：%s" % (other_marker, "结论。" * 40),
               [], short_id=short), False)
    expect("a quoted marker is not this job's result",
           module.reply_is_final("别人的活\n%s" % other_marker, [],
                                 stale_over=True, short_id=short), False)


# --- 5. the self-dispatch guard ------------------------------------------------


def test_self_dispatch_guard(module):
    """Guard three: the turn a self-dispatch started.

    The guard holds while that turn has not answered, and it lets go as
    soon as the answer lands - otherwise every later self-dispatch is
    refused for good.  The transcript is the real one: the 【自派】 work
    order is a user entry in the bot's own chat, the answer of the turn it
    started is an agent entry with final=true, and the host's notices are
    agent entries with final=false.
    """
    work_order = {"text": "【自派】这是 Alice - CTO 在群里给自己派的一份活…",
                  "status": "sent"}
    answer = {"text": "已派后台 thread 执行「自派试跑：算 1..20 的和」…", "final": True}
    notice = {"text": "Task dispatched to background thread (`b937d5fa…`)", "final": False}
    rows_during = [(22621, "user", 116, work_order),
                    (22631, "tool", 116, {"name": "chat_add_task"})]
    rows_notice = rows_during + [(22634, "agent", 116, notice)]
    rows_after = rows_during + [(22633, "agent", 116, answer),
                                 (22634, "agent", 116, notice)]

    def job(state="pending", created_at=None, self_dispatch=True):
        now = module.now_ms()
        return {
            "id": "job-guard", "nonce": "n-guard", "shortId": "abcd1234",
            "callerBotId": BOT_ID, "callerBotName": "Alice - CTO",
            "targetBotId": BOT_ID, "targetBotName": "Alice - CTO",
            "title": "自派试跑", "sinceSeq": 22621, "sinceAt": now,
            "createdAt": now if created_at is None else created_at,
            "state": state, "deliveredSeq": None, "deliveries": 0,
            "selfDispatch": self_dispatch,
        }

    real_db = module.DB_PATH
    roots = []

    def with_transcript(rows):
        path, root = write_transcript(rows)
        roots.append(root)
        module.DB_PATH = path

    try:
        with_transcript(rows_during)
        expect("the guard fires while the turn has not answered",
               module.in_self_dispatch_turn(BOT_ID, [job()]), True)

        with_transcript(rows_notice)
        expect("a host notice does not release the guard",
               module.in_self_dispatch_turn(BOT_ID, [job()]), True)

        with_transcript(rows_after)
        expect("the guard is released when the turn has answered",
               module.in_self_dispatch_turn(BOT_ID, [job()]), False)

        # The scope is the TURN, not "some answer after the work order": an
        # unrelated turn answering must not release the guard while the
        # 【自派】 turn is still running - that is the loop.
        rows_other_turn = rows_during + [(22640, "agent", 117, answer)]
        with_transcript(rows_other_turn)
        expect("another turn's answer does not release the guard",
               module.in_self_dispatch_turn(BOT_ID, [job()]), True)

        with_transcript(rows_during)
        expect("a delivered job does not hold the guard",
               module.in_self_dispatch_turn(BOT_ID, [job(state="delivered")]), False)
        expect("an expired job does not hold the guard",
               module.in_self_dispatch_turn(BOT_ID, [job(state="expired")]), False)
        expect("a job older than the stale limit does not hold the guard",
               module.in_self_dispatch_turn(BOT_ID, [job(
                   created_at=module.now_ms()
                   - (module.JOB_STALE_SECONDS + 60) * 1000)]), False)
        expect("a job that is not a self-dispatch does not hold the guard",
               module.in_self_dispatch_turn(BOT_ID, [job(self_dispatch=False)]), False)

        # No transcript: the guard must not fire.  A bot must not be locked
        # out of its own work by a file it cannot read.
        module.DB_PATH = os.path.join(tempfile.gettempdir(), "outreach-no-such-db.db")
        expect("a missing transcript does not fire the guard",
               module.in_self_dispatch_turn(BOT_ID, [job()]), False)

        # A NEWER 【自派】 work order: that one is the turn the guard is
        # about, so the older job must not hold it.
        rows_newer = rows_during + [(22640, "user", 117, work_order)]
        with_transcript(rows_newer)
        expect("a newer work order releases the guard",
               module.in_self_dispatch_turn(BOT_ID, [job()]), False)
    finally:
        module.DB_PATH = real_db
        for root in roots:
            shutil.rmtree(root, ignore_errors=True)


# --- 6. the locks --------------------------------------------------------------


def test_lock_timeout(module):
    """A lock that is held must not be waited for for ever."""
    fresh_state(module)
    path = os.path.join(module.PENDING_DIR, "target-T")
    handle = hold_lock(path + ".lock")
    try:
        raised = False
        try:
            # The lock is taken when the block is entered.
            with module.file_lock(path, timeout=0.2):
                pass
        except module.ToolError:
            raised = True
        expect("a held lock is not taken after the timeout", raised, True)
    finally:
        handle.close()
        try:
            os.remove(path + ".lock")
        except OSError:
            pass

    # The lock the dispatch holds has to outlast the send it holds.
    expect("the target lock waits longer than the send",
           module.TARGET_LOCK_TIMEOUT > module.SEND_TIMEOUT, True)
    expect("the send and the job file lock fit inside the target lock",
           module.SEND_TIMEOUT + 30 < module.TARGET_LOCK_TIMEOUT, True)

    bots = {
        "caller": bot_row("caller", "Bob - CEO", os.getcwd()),
        "target": bot_row("target", "Alice - CTO", "/tmp/somewhere-else"),
    }
    host = FakeHost(module, bots)
    module.tool_reach({"to": "Alice", "title": "写个结论",
                        "goal": GOAL, "context": CONTEXT, "acceptance": ACCEPTANCE})
    sends = [call for call in host.calls if call[0] == "send"]
    expect("the send uses the short timeout", sends and sends[0][1], module.SEND_TIMEOUT)


def test_prune_keeps_a_held_lock(module):
    """The prune must not unlink a lock that is held right now."""
    fresh_state(module)
    lock_path = os.path.join(module.PENDING_DIR, "target-T.lock")
    handle = hold_lock(lock_path)
    try:
        module.prune_target_locks([])  # no live job for T
        expect("a held lock is not unlinked", os.path.exists(lock_path), True)
    finally:
        handle.close()
        try:
            os.remove(lock_path)
        except OSError:
            pass

    # A lock that is free is pruned as before.
    free_path = os.path.join(module.PENDING_DIR, "target-U.lock")
    with open(free_path, "w") as handle:
        handle.write("999999" if os.name == "nt" else "")
    module.prune_target_locks([])
    expect("a free lock is pruned", os.path.exists(free_path), False)


# --- 7. the second round of fixes -----------------------------------------------


def test_second_round_fixes(module):
    """The five defects the verifier found after the first round."""
    fresh_state(module)

    # (1) The portable lock file: a lock that is only as old as the timeout
    #     is still a lock somebody may be holding.  It must not be taken over
    #     at the timeout boundary - the timeout has to raise, not steal.
    lock = module._LockFile(os.path.join(module.PENDING_DIR, "job-x"), timeout=1.0)
    path = lock.path
    with open(path, "w") as handle:
        handle.write("999999" if os.name == "nt" else "")
    stale = os.path.getmtime(path)
    os.utime(path, (stale - 1.5, stale - 1.5))  # older than the timeout
    expect("a lock at the timeout boundary is not stale", lock._stale(), False)
    os.utime(path, (stale - 120, stale - 120))  # older than three timeouts
    expect("a lock nobody holds any more is stale", lock._stale(), True)
    try:
        os.remove(path)
    except OSError:
        pass

    # (2) A job whose work order has already gone out must be filed even if
    #     the job file's lock cannot be taken: a job that is not filed is a
    #     result that never comes back.
    order_path = os.path.join(module.PENDING_DIR, "job-late.json")
    handle = hold_lock(order_path + ".lock")
    # The wait for the lock is shortened, so the test does not sit there
    # for the whole timeout.
    real_lock = module.file_lock
    module.file_lock = lambda path, timeout=30.0: real_lock(path, timeout=0.2)
    try:
        order = {"id": "job-late", "nonce": "n-late", "shortId": "abcd1234",
                 "callerBotId": "caller", "callerBotName": "Bob",
                 "targetBotId": "target", "targetBotName": "Alice",
                 "title": "活", "sinceSeq": 42, "sinceAt": 1,
                 "createdAt": 1, "state": "pending", "deliveredSeq": None,
                 "deliveries": 0, "selfDispatch": False}
        filed = False
        try:
            module.file_order_after_send(order)
            filed = os.path.isfile(order_path)
        except Exception:
            filed = False
        expect("a job is filed even when its lock is held", filed, True)
    finally:
        module.file_lock = real_lock
        handle.close()
        try:
            os.remove(order_path + ".lock")
        except OSError:
            pass
        try:
            os.remove(order_path)
        except OSError:
            pass

    # (3) The lock file that is removed while it is held is not removed, and
    #     the removal happens while the lock is held.
    lock_path = os.path.join(module.PENDING_DIR, "target-R.lock")
    handle = hold_lock(lock_path)
    try:
        module.remove_lock_if_free(lock_path)
        expect("a held lock file is not removed", os.path.exists(lock_path), True)
    finally:
        handle.close()
        try:
            os.remove(lock_path)
        except OSError:
            pass
    free_path = os.path.join(module.PENDING_DIR, "target-S.lock")
    with open(free_path, "w") as handle:
        handle.write("999999" if os.name == "nt" else "")
    module.remove_lock_if_free(free_path)
    expect("a free lock file is removed", os.path.exists(free_path), False)


def test_status_does_not_call_a_delivered_reply_the_result(module):
    """`reach_status` must not show what the delivery timer refuses to send.

    A job that is already delivered does not take another unmarked reply.
    The timer knows that; the status must know it too, or the caller is
    shown a reply as "the result" that will never be delivered.
    """
    fresh_state(module)
    bots = {
        "caller": bot_row("caller", "Bob - CEO", os.getcwd()),
        "target": bot_row("target", "Alice - CTO", "/tmp/somewhere-else"),
    }
    host = FakeHost(module, bots)
    now = module.now_ms()
    old = now - 6 * 60 * 1000
    host.replies = [{"kind": "agent", "seq": 150, "createdAt": old,
                     "data": {"text": "结论。" * 60}}]
    host.tasks = []
    module.write_order({
        "id": "job-done", "nonce": "n-done", "shortId": "abcd1234",
        "callerBotId": "caller", "callerBotName": "Bob - CEO",
        "targetBotId": "target", "targetBotName": "Alice - CTO",
        "title": "已经回传过的活", "sinceSeq": 50, "sinceAt": old,
        "createdAt": old, "state": "delivered", "deliveredSeq": 100,
        "deliveries": 1, "selfDispatch": False,
    })
    out = module.tool_reach_status({"to": "Alice"})
    expect("a delivered job does not show an unmarked reply as the result",
           "不会被回流" in out, True)


# --- 8. the third round of fixes ------------------------------------------------


def test_status_does_not_call_a_foreign_reply_the_result(module):
    """A reply that answers no job of the caller is not the caller's result.

    The reply is long and old, so the fallback timers would call it the
    result of SOMEBODY's job - but the caller dispatched nothing that this
    reply answers (its only job was filed after the reply), and the
    delivery timer would never bring it back either.  So the status must
    not call it a result, and it must say so.
    """
    fresh_state(module)
    bots = {
        "caller": bot_row("caller", "Bob - CEO", os.getcwd()),
        "target": bot_row("target", "Alice - CTO", "/tmp/somewhere-else"),
    }
    host = FakeHost(module, bots)
    now = module.now_ms()
    old = now - 6 * 60 * 1000
    host.replies = [{"kind": "agent", "seq": 150, "createdAt": old,
                     "data": {"text": "结论。" * 60}}]
    host.tasks = []
    # The caller's only job for this target was filed AFTER the reply: the
    # reply answers no job of the caller.
    module.write_order({
        "id": "job-new", "nonce": "n-new", "shortId": "abcd1234",
        "callerBotId": "caller", "callerBotName": "Bob - CEO",
        "targetBotId": "target", "targetBotName": "Alice - CTO",
        "title": "后来的活", "sinceSeq": 200, "sinceAt": now,
        "createdAt": now, "state": "pending", "deliveredSeq": None,
        "deliveries": 0, "selfDispatch": False,
    })
    out = module.tool_reach_status({"to": "Alice"})
    expect("a reply that answers no job of the caller keeps the warning",
           "（注意：" in out, True)
    expect("a foreign reply is not called an acknowledgement of the caller's job",
           "还只是回执" in out, False)
    expect("a foreign reply is named as one",
           "不属于你派的任何一份活" in out, True)
    orders = module.read_orders()
    expect("no job of the caller is marked delivered",
           [order.get("state") for order in orders], ["pending"])
    expect("no job of the caller has a delivery",
           [order.get("deliveredSeq") for order in orders], [None])


def test_status_does_not_call_another_callers_reply_the_result(module):
    """A reply that carries ANOTHER caller's marker is not this caller's result.

    The marker is the exact assignment - but it is the assignment of the
    job of the bot that filed it.  This caller filed nothing, so the reply
    is not its result, and the delivery timer will never bring it back to
    it either.
    """
    fresh_state(module)
    bots = {
        "caller": bot_row("caller", "Bob - CEO", os.getcwd()),
        "target": bot_row("target", "Alice - CTO", "/tmp/somewhere-else"),
    }
    host = FakeHost(module, bots)
    now = module.now_ms()
    host.replies = [{"kind": "agent", "seq": 150, "createdAt": now,
                     "data": {"text": "结论。\n[OUTREACH_DONE:aaaa1111]"}}]
    host.tasks = []
    # The job belongs to another bot.
    module.write_order({
        "id": "job-other", "nonce": "n-other", "shortId": "aaaa1111",
        "callerBotId": "other", "callerBotName": " somebody else",
        "targetBotId": "target", "targetBotName": "Alice - CTO",
        "title": "别人的活", "sinceSeq": 100, "sinceAt": now,
        "createdAt": now, "state": "pending", "deliveredSeq": None,
        "deliveries": 0, "selfDispatch": False,
    })
    out = module.tool_reach_status({"to": "Alice"})
    expect("another caller's marked reply keeps the warning",
           "（注意：" in out, True)
    expect("another caller's marked reply is not this caller's result",
           "不属于你派的任何一份活" in out, True)
    orders = module.read_orders()
    expect("another caller's job is not taken off the timer",
           [order.get("state") for order in orders], ["pending"])


def test_two_jobs_do_not_share_one_reply(module):
    """Two jobs of one caller, one reply: the reply answers only one of them.

    The older job may not take the reply that came after the newer job was
    filed - that one answers the newer job.  The delivery timer has that
    rule; `reach_status` has to have the same one, or it takes a job off
    the timer that the timer would still be delivering.
    """
    fresh_state(module)
    bots = {
        "caller": bot_row("caller", "Bob - CEO", os.getcwd()),
        "target": bot_row("target", "Alice - CTO", "/tmp/somewhere-else"),
    }
    host = FakeHost(module, bots)
    now = module.now_ms()
    old = now - 6 * 60 * 1000
    older = {
        "id": "job-old", "nonce": "n-old", "shortId": "aaaa1111",
        "callerBotId": "caller", "callerBotName": "Bob - CEO",
        "targetBotId": "target", "targetBotName": "Alice - CTO",
        "title": "旧的活", "sinceSeq": 100, "sinceAt": old, "createdAt": old,
        "state": "pending", "deliveredSeq": None, "deliveries": 0,
    }
    newer = {
        "id": "job-new", "nonce": "n-new", "shortId": "bbbb2222",
        "callerBotId": "caller", "callerBotName": "Bob - CEO",
        "targetBotId": "target", "targetBotName": "Alice - CTO",
        "title": "新的活", "sinceSeq": 200, "sinceAt": old + 1000,
        "createdAt": old + 1000, "state": "pending", "deliveredSeq": None,
        "deliveries": 0,
    }
    module.write_order(older)
    module.write_order(newer)
    # One reply, carrying the NEWER job's marker: the marker is the exact
    # assignment, so it answers the newer job and nobody else - the older
    # job, live when the reply came, may not take it either.
    host.replies = [{"kind": "agent", "seq": 250, "createdAt": old + 1500,
                     "data": {"text": "新的活做完了。\n[OUTREACH_DONE:bbbb2222]"}}]
    host.tasks = []

    module.tool_reach_status({"to": "Alice"})
    orders = {order["id"]: order for order in module.read_orders()}
    expect("the older job does not take the reply of the newer one",
           orders["job-old"].get("state"), "pending")
    expect("the older job has no delivery",
           orders["job-old"].get("deliveredSeq"), None)
    expect("the newer job takes the reply",
           orders["job-new"].get("state"), "delivered")
    expect("the newer job's delivery is that reply",
           orders["job-new"].get("deliveredSeq"), 250)


def test_the_marker_gives_the_reply_to_the_older_job(module):
    """The marker wins over the newer job.

    The reply carries the OLDER job's marker, so it is the older job's
    result even though it came after the newer job was filed: the marker
    is the exact assignment.  And the newer job may not take the same
    reply - one reply answers one job.
    """
    fresh_state(module)
    bots = {
        "caller": bot_row("caller", "Bob - CEO", os.getcwd()),
        "target": bot_row("target", "Alice - CTO", "/tmp/somewhere-else"),
    }
    host = FakeHost(module, bots)
    now = module.now_ms()
    old = now - 6 * 60 * 1000
    older = {
        "id": "job-old", "nonce": "n-old", "shortId": "aaaa1111",
        "callerBotId": "caller", "callerBotName": "Bob - CEO",
        "targetBotId": "target", "targetBotName": "Alice - CTO",
        "title": "旧的活", "sinceSeq": 100, "sinceAt": old, "createdAt": old,
        "state": "pending", "deliveredSeq": None, "deliveries": 0,
    }
    newer = {
        "id": "job-new", "nonce": "n-new", "shortId": "bbbb2222",
        "callerBotId": "caller", "callerBotName": "Bob - CEO",
        "targetBotId": "target", "targetBotName": "Alice - CTO",
        "title": "新的活", "sinceSeq": 200, "sinceAt": old + 1000,
        "createdAt": old + 1000, "state": "pending", "deliveredSeq": None,
        "deliveries": 0,
    }
    module.write_order(older)
    module.write_order(newer)
    host.replies = [{"kind": "agent", "seq": 250, "createdAt": old + 1500,
                     "data": {"text": "结论。\n[OUTREACH_DONE:aaaa1111]"}}]
    host.tasks = []

    module.tool_reach_status({"to": "Alice"})
    orders = {order["id"]: order for order in module.read_orders()}
    expect("the marker gives the reply to the older job",
           orders["job-old"].get("state"), "delivered")
    expect("the older job's delivery is that reply",
           orders["job-old"].get("deliveredSeq"), 250)
    expect("the newer job does not take the same reply",
           orders["job-new"].get("state"), "pending")
    expect("the newer job has no delivery",
           orders["job-new"].get("deliveredSeq"), None)


def test_one_reply_answers_one_job(module):
    """A reply may not answer two jobs of the same target.

    The upper bound keeps the two apart when the jobs have a seq.  When the
    newer job has no seq of its own, both jobs can see the same reply - and
    the one that was already taken is not taken again.
    """
    fresh_state(module)
    bots = {
        "caller": bot_row("caller", "Bob - CEO", os.getcwd()),
        "target": bot_row("target", "Alice - CTO", "/tmp/somewhere-else"),
    }
    host = FakeHost(module, bots)
    now = module.now_ms()
    old = now - 10 * 60 * 1000
    older = {
        "id": "job-old", "nonce": "n-old", "shortId": "aaaa1111",
        "callerBotId": "caller", "callerBotName": "Bob - CEO",
        "targetBotId": "target", "targetBotName": "Alice - CTO",
        "title": "旧的活", "sinceSeq": 100, "sinceAt": old, "createdAt": old,
        "state": "pending", "deliveredSeq": None, "deliveries": 0,
    }
    newer = {
        "id": "job-new", "nonce": "n-new", "shortId": "bbbb2222",
        "callerBotId": "caller", "callerBotName": "Bob - CEO",
        "targetBotId": "target", "targetBotName": "Alice - CTO",
        "title": "新的活", "sinceSeq": 0, "sinceAt": now - 6 * 60 * 1000,
        "createdAt": now - 6 * 60 * 1000,
        "state": "pending", "deliveredSeq": None, "deliveries": 0,
    }
    module.write_order(older)
    module.write_order(newer)
    # One reply, carrying the OLDER job's marker, without a timestamp: both
    # jobs can see it, and the one that was already taken is not taken
    # again.
    host.replies = [{"kind": "agent", "seq": 250, "createdAt": 0,
                     "data": {"text": "旧的活做完了。\n[OUTREACH_DONE:aaaa1111]"}}]
    host.tasks = []

    module.tool_reach_status({"to": "Alice"})
    orders = {order["id"]: order for order in module.read_orders()}
    expect("the older job takes the reply",
           orders["job-old"].get("state"), "delivered")
    expect("the older job's delivery is that reply",
           orders["job-old"].get("deliveredSeq"), 250)
    expect("the same reply does not answer the newer job too",
           orders["job-new"].get("state"), "pending")
    expect("the newer job has no delivery",
           orders["job-new"].get("deliveredSeq"), None)


def test_the_job_is_filed_when_its_lock_is_held(module):
    """A job whose work order has gone out is filed even when its lock is held.

    The work order has already reached the target: a job that is not filed
    is a result that never comes back.  So the dispatch has to file the job
    even when the job file's lock cannot be taken.
    """
    fresh_state(module)
    bots = {
        "caller": bot_row("caller", "Bob - CEO", os.getcwd()),
        "target": bot_row("target", "Alice - CTO", "/tmp/somewhere-else"),
    }
    host = FakeHost(module, bots)
    module.tool_reach({"to": "Alice", "title": "写个结论",
                        "goal": GOAL, "context": CONTEXT, "acceptance": ACCEPTANCE})
    job_id = module.read_orders()[0]["id"]
    # The job file goes (the same work order is dispatched again below),
    # but its lock is held by somebody else.
    try:
        os.remove(module.order_path(job_id))
    except OSError:
        pass
    lock_path = module.order_path(job_id) + ".lock"
    handle = hold_lock(lock_path)
    real_lock = module.file_lock
    # The wait for the lock is shortened, so the test does not sit there
    # for the whole timeout.
    module.file_lock = lambda path, timeout=30.0: real_lock(path, timeout=0.2)
    try:
        module.tool_reach({"to": "Alice", "title": "写个结论",
                        "goal": GOAL, "context": CONTEXT, "acceptance": ACCEPTANCE})
    finally:
        module.file_lock = real_lock
        handle.close()
        try:
            os.remove(lock_path)
        except OSError:
            pass
    orders = module.read_orders()
    expect("the job is filed even when its lock is held", len(orders), 1)
    expect("the job is pending", orders and orders[0].get("state"), "pending")
    expect("the work order went out", len(host.sends), 2)
    expect("the work order went to the target",
           host.sends[-1].get("botId"), "target")


def test_the_target_lock_outlasts_the_send(module):
    """The lock that guards the dispatch has to outlast the send it holds."""
    fresh_state(module)
    expect("the target lock waits longer than the send",
           module.TARGET_LOCK_TIMEOUT > module.SEND_TIMEOUT, True)
    # The dispatch takes the lock with the timeout it needs.
    seen = {}
    real_lock = module.file_lock

    def spy(path, timeout=30.0):
        seen["path"] = path
        seen["timeout"] = timeout
        return real_lock(path, timeout)

    module.file_lock = spy
    try:
        with module.target_lock("T"):
            pass
    finally:
        module.file_lock = real_lock
    expect("the target lock uses the dispatch timeout",
           seen.get("timeout"), module.TARGET_LOCK_TIMEOUT)
    expect("the target lock is per target",
           os.path.basename(seen.get("path") or ""), "target-T")

    # A lock that is held is not waited for for ever: it fails when the
    # timeout is up instead of waiting for good.
    path = os.path.join(module.PENDING_DIR, "target-U")
    handle = hold_lock(path + ".lock")
    started = time.time()
    try:
        raised = False
        try:
            with module.file_lock(path, timeout=0.2):
                pass
        except module.ToolError:
            raised = True
        expect("a held lock fails when the timeout is up", raised, True)
        expect("the wait ends at the timeout",
               (time.time() - started) < 5.0, True)
    finally:
        handle.close()
        try:
            os.remove(path + ".lock")
        except OSError:
            pass


def test_the_prune_keeps_a_job_whose_lock_is_held(module):
    """A job that is done and old enough goes - unless its lock is held."""
    fresh_state(module)
    now = module.now_ms()
    old = now - (module.ORDER_TTL + 60) * 1000

    def job(job_id):
        return {
            "id": job_id, "nonce": "n-" + job_id, "shortId": "abcd1234",
            "callerBotId": "caller", "callerBotName": "Bob",
            "targetBotId": "target", "targetBotName": "Alice",
            "title": job_id, "sinceSeq": 10, "sinceAt": old, "createdAt": old,
            "state": "delivered", "deliveredSeq": 20, "deliveries": 1,
        }

    # The lock is held: neither the job file nor the lock goes.
    held = job("job-held")
    held_path = module.order_path(held["id"])
    module.write_order(held)
    held_lock = held_path + ".lock"
    handle = hold_lock(held_lock)
    try:
        module.prune_orders([held], now)
        expect("a job whose lock is held is kept", os.path.exists(held_path), True)
        expect("the lock of a held job is kept", os.path.exists(held_lock), True)
    finally:
        handle.close()
        try:
            os.remove(held_lock)
        except OSError:
            pass

    # The lock is free: the job and its lock go together.
    free = job("job-free")
    free_path = module.order_path(free["id"])
    module.write_order(free)
    free_lock = free_path + ".lock"
    with open(free_lock, "w") as lock_file:
        lock_file.write("999999" if os.name == "nt" else "")
    module.prune_orders([free], now)
    expect("a job whose lock is free is pruned", os.path.exists(free_path), False)
    expect("the lock of a pruned job goes with it", os.path.exists(free_lock), False)


def test_the_reply_flags_guards(module):
    """The timers that need a timestamp do not fire without one."""
    now = module.now_ms()
    expect("a job that was never filed is not stale",
           module.reply_flags(0, now)["stale_over"], False)
    expect("a reply without a timestamp is not over the grace",
           module.reply_flags(now, 0)["grace_over"], False)


def test_the_lock_file_that_is_replaced_is_a_new_lock(module):
    """A lock file that is removed and re-created is a NEW lock."""
    fresh_state(module)
    path = os.path.join(module.PENDING_DIR, "target-I.lock")
    handle = open(path, "a+")
    try:
        expect("the lock file that is held is the one at the path",
               module.lock_path_is_current(handle, path), True)
        removed = True
        try:
            os.remove(path)
        except OSError:
            removed = False  # Windows: an open file cannot be removed
        if removed:
            with open(path, "w") as fresh:
                fresh.write("x")
            expect("a re-created lock file is a new lock",
                   module.lock_path_is_current(handle, path), False)
        else:
            # This platform will not remove a file that is open, so the same
            # property is checked with a second file: a handle to one inode
            # is not the file at another path.
            other = os.path.join(module.PENDING_DIR, "target-J.lock")
            with open(other, "w") as fresh:
                fresh.write("x")
            expect("a handle to another file is not the file at the path",
                   module.lock_path_is_current(handle, other), False)
    finally:
        handle.close()
        for path_to_go in (path, os.path.join(module.PENDING_DIR, "target-J.lock")):
            try:
                os.remove(path_to_go)
            except OSError:
                pass


def test_a_job_without_a_marker_does_not_borrow_one(module):
    """A job without a shortId is never final and does not borrow a marker.

    Every job has a shortId; a job without one carries no marker it could
    answer with, and another job's marker is somebody else's exact
    assignment.  A long unmarked reply therefore leaves both jobs pending.
    """
    fresh_state(module)
    bots = {
        "caller": bot_row("caller", "Bob - CEO", os.getcwd()),
        "target": bot_row("target", "Alice - CTO", "/tmp/somewhere-else"),
    }
    host = FakeHost(module, bots)
    now = module.now_ms()
    modern = {
        "id": "job-modern", "nonce": "n-modern", "shortId": "aaaa1111",
        "callerBotId": "caller", "callerBotName": "Bob - CEO",
        "targetBotId": "target", "targetBotName": "Alice - CTO",
        "title": "有协议的活", "sinceSeq": 100, "sinceAt": now,
        "createdAt": now, "state": "pending", "deliveredSeq": None,
        "deliveries": 0,
    }
    legacy = {
        "id": "job-legacy", "nonce": "n-legacy",
        "callerBotId": "caller", "callerBotName": "Bob - CEO",
        "targetBotId": "target", "targetBotName": "Alice - CTO",
        "title": "协议之前的活", "sinceSeq": 200, "sinceAt": now,
        "createdAt": now + 1, "state": "pending", "deliveredSeq": None,
        "deliveries": 0,
    }
    module.write_order(modern)
    module.write_order(legacy)
    host.replies = [{"kind": "agent", "seq": 250, "createdAt": now + 1000,
                     "data": {"text": "结论。" * 60}}]
    host.tasks = []

    out = module.tool_reach_status({"to": "Alice"})
    expect("a long unmarked reply is not shown as the result",
           "不会被回流" in out, True)
    orders = {order["id"]: order for order in module.read_orders()}
    expect("the job without a shortId stays pending",
           orders["job-legacy"].get("state"), "pending")
    expect("the job with a different marker stays pending",
           orders["job-modern"].get("state"), "pending")


def test_the_self_dispatch_turn_guard_comes_first(module):
    """The 【自派】 turn guard says WHY, before the "one live job" guard.

    Both guards apply at the same time: the bot has a live self-dispatch
    AND this turn is the one that self-dispatch started.  The message has
    to be the one that says it is a loop - a bot that reads "wait and
    retry" is exactly the loop the guard is there to stop.
    """
    fresh_state(module)
    bots = {
        "caller": bot_row("caller", "Alice - CTO", os.getcwd()),
    }
    host = FakeHost(module, bots)
    now = module.now_ms()
    work_order = {"text": "【自派】这是 Alice - CTO 在群里给自己派的一份活…",
                  "status": "sent"}
    path, root = write_transcript([(22621, "user", 116, work_order)],
                                  bot_id="caller")
    real_db = module.DB_PATH
    module.DB_PATH = path
    try:
        module.write_order({
            "id": "job-guard", "nonce": "n-guard", "shortId": "abcd1234",
            "callerBotId": "caller", "callerBotName": "Alice - CTO",
            "targetBotId": "caller", "targetBotName": "Alice - CTO",
            "title": "自派", "sinceSeq": 22621, "sinceAt": now,
            "createdAt": now, "state": "pending", "deliveredSeq": None,
            "deliveries": 0, "selfDispatch": True,
        })
        refused = False
        message = ""
        try:
            module.tool_reach_self({"title": "再来一份",
                                     "goal": "算出 1..20 的和并写下来",
                                     "context": "第二份自检用的活：同样只是看看私聊里的后台 thread "
                                                "能不能起来，不接外部的东西，也不碰文件。",
                                     "acceptance": "把那个数写在回复里，并按交活格式写完成标记，别忘了写。"})
        except module.ToolError as error:
            refused = True
            message = str(error)
        expect("the self-dispatch is refused", refused, True)
        expect("the 【自派】 turn guard is the one that says why",
               "这一轮就是【自派】turn" in message, True)
        expect("the one-live-job guard does not get in the way",
               "你手上还有一份自派的活没交完" in message, False)
        expect("nothing went out", len(host.sends), 0)
    finally:
        module.DB_PATH = real_db
        shutil.rmtree(root, ignore_errors=True)


def test_the_reply_belongs_to_the_same_job_in_both_places(module):
    """`reach_status` and the delivery timer must pick the same job.

    The timer gives a reply that came after the newer job was filed to the
    newer job.  The status must do the same, or it shows one job's reply
    under another job and takes the wrong job off the timer.
    """
    fresh_state(module)
    bots = {
        "caller": bot_row("caller", "Bob - CEO", os.getcwd()),
        "target": bot_row("target", "Alice - CTO", "/tmp/somewhere-else"),
    }
    host = FakeHost(module, bots)
    now = module.now_ms()
    older = {
        "id": "job-old", "nonce": "n-old", "shortId": "aaaa1111",
        "callerBotId": "caller", "callerBotName": "Bob - CEO",
        "targetBotId": "target", "targetBotName": "Alice - CTO",
        "title": "旧的活", "sinceSeq": 100, "sinceAt": now, "createdAt": now,
        "state": "pending", "deliveredSeq": None, "deliveries": 0,
    }
    newer = {
        "id": "job-new", "nonce": "n-new", "shortId": "bbbb2222",
        "callerBotId": "caller", "callerBotName": "Bob - CEO",
        "targetBotId": "target", "targetBotName": "Alice - CTO",
        "title": "新的活", "sinceSeq": 200, "sinceAt": now + 1000,
        "createdAt": now + 1000, "state": "pending", "deliveredSeq": None,
        "deliveries": 0,
    }
    module.write_order(older)
    module.write_order(newer)
    replies = [(250, {"text": "结论。" * 60}, now + 1500)]
    bounds = module.job_bounds(module.read_orders())

    owner = module.own_replies_by_job("target", "caller", replies).get(250)
    expect("the status gives the reply to the newer job",
           (owner or (None, None))[0].get("id") if owner else None, "job-new")
    expect("the timer does not give that reply to the older job",
           [reply[0] for reply in
            module.job_own_replies(older, replies, bounds.get("job-old"))], [])
    expect("the timer gives that reply to the newer job",
           [reply[0] for reply in
            module.job_own_replies(newer, replies, bounds.get("job-new"))], [250])


def test_status_does_not_take_another_callers_newer_job(module):
    """A reply that answers somebody else's newer job is not this caller's.

    The delivery timer gives that reply to the other caller's job: it
    landed after that job was filed.  The status must not show it as this
    caller's result either - otherwise the caller reports somebody else's
    work as its own.
    """
    fresh_state(module)
    bots = {
        "caller": bot_row("caller", "Bob - CEO", os.getcwd()),
        "other": bot_row("other", "Carol - CPO", "/tmp/somewhere-else"),
        "target": bot_row("target", "Alice - CTO", "/tmp/somewhere-else-2"),
    }
    host = FakeHost(module, bots)
    now = module.now_ms()
    host.replies = [{"kind": "agent", "seq": 250, "createdAt": now,
                     "data": {"text": "结论。" * 60}}]
    host.tasks = []
    module.write_order({
        "id": "job-mine", "nonce": "n-mine", "shortId": "aaaa1111",
        "callerBotId": "caller", "callerBotName": "Bob - CEO",
        "targetBotId": "target", "targetBotName": "Alice - CTO",
        "title": "我的活", "sinceSeq": 100, "sinceAt": now, "createdAt": now,
        "state": "pending", "deliveredSeq": None, "deliveries": 0,
    })
    module.write_order({
        "id": "job-theirs", "nonce": "n-theirs", "shortId": "bbbb2222",
        "callerBotId": "other", "callerBotName": "Carol - CPO",
        "targetBotId": "target", "targetBotName": "Alice - CTO",
        "title": "别人的活", "sinceSeq": 200, "sinceAt": now + 1000,
        "createdAt": now + 1000, "state": "pending", "deliveredSeq": None,
        "deliveries": 0,
    })
    out = module.tool_reach_status({"to": "Alice"})
    expect("a reply that answers another caller's job is not my result",
           "不属于你派的任何一份活" in out, True)
    jobs = {order["id"]: order for order in module.read_orders()}
    expect("the other caller's job is left alone",
           jobs["job-theirs"].get("state"), "pending")
    expect("my job is not closed with the other caller's reply",
           jobs["job-mine"].get("deliveredSeq"), None)


def test_status_takes_the_result_and_not_the_acknowledgement(module):
    """One "收到" on top of the report must not hide the report.

    The delivery timer walks the replies newest first and takes the first
    one that IS a result.  The status must do the same, or the two answer
    differently about the same transcript - and the caller would keep
    waiting for a result that has already come back.
    """
    fresh_state(module)
    bots = {
        "caller": bot_row("caller", "Bob - CEO", os.getcwd()),
        "target": bot_row("target", "Alice - CTO", "/tmp/somewhere-else"),
    }
    host = FakeHost(module, bots)
    now = module.now_ms()
    old = now - 6 * 60 * 1000
    host.replies = [
        {"kind": "agent", "seq": 250, "createdAt": old,
         "data": {"text": "结论做完了。\n[OUTREACH_DONE:aaaa1111]"}},
        {"kind": "agent", "seq": 260, "createdAt": now,
         "data": {"text": "收到"}},
    ]
    host.tasks = []
    module.write_order({
        "id": "job-1", "nonce": "n-1", "shortId": "aaaa1111",
        "callerBotId": "caller", "callerBotName": "Bob - CEO",
        "targetBotId": "target", "targetBotName": "Alice - CTO",
        "title": "一份活", "sinceSeq": 100, "sinceAt": old, "createdAt": old,
        "state": "pending", "deliveredSeq": None, "deliveries": 0,
    })
    module.tool_reach_status({"to": "Alice"})
    jobs = {order["id"]: order for order in module.read_orders()}
    expect("the status takes the result, not the acknowledgement",
           jobs["job-1"].get("deliveredSeq"), 250)


def test_two_work_orders_that_render_alike_are_two_jobs(module):
    """The job id is the digest of the three PARTS.

    The rendered text is not one-to-one - a part may hold a section heading
    of its own, and two parts that differ only after the truncation point
    render the same.  If the digest were taken from the rendered text, two
    different work orders would get the same id and the second one would
    be swallowed as "already dispatched" - its work would never be done.
    """
    goal = "把网关的 502 查清楚并修掉它"
    context = ("昨晚 nginx 重启之后 origin 一直返回 521，"
               "已经确认是 DNS 解析的问题，冻结区不许动 nginx 的配置。")
    acceptance = "改完要有一条 curl 200 的证据，并说明为什么这次不会再复发。"
    # Two work orders whose parts differ only past the truncation point:
    # they render the same, but they are two different jobs.
    common = "甲" * (module.WORK_ORDER_MAX_FIELD + 100)
    long_a = common + "乙"
    long_b = common + "丙"
    first = module.work_order_id("target", "Bob", "T", long_a, context, acceptance)
    second = module.work_order_id("target", "Bob", "T", long_b, context, acceptance)
    expect("the two work orders are two jobs", first == second, False)
    # They render the same - the cut is in the body, not in the id:
    # a job id is what tells two dispatches apart, and the id is taken
    # from the parts as they are.
    expect("the two work orders render the same",
           module.compose_work_order(long_a, context, acceptance),
           module.compose_work_order(long_b, context, acceptance))
    expect("the rendered work order is cut",
           len(module.compose_work_order(long_a, context, acceptance))
           < len(long_a) + len(context) + len(acceptance), True)
    # And the cut is not in the validator either: what the validator
    # hands back is the whole part, so the id covers the whole part.
    validated = module.validate_work_order(
        {"goal": long_a,
         "context": context,
         "acceptance": acceptance},"reach")
    expect("the validator does not cut the goal",
           validated["goal"], long_a)
    validated_b = module.validate_work_order(
        {"goal": long_b,
         "context": context,
         "acceptance": acceptance},"reach")
    expect("the two validated work orders are two jobs",
           module.work_order_id("target", "Bob", "T",
                                validated["goal"],
                                validated["context"],
                                validated["acceptance"]) ==
           module.work_order_id("target", "Bob", "T",
                                validated_b["goal"],
                                validated_b["context"],
                                validated_b["acceptance"]), False)
    expect("the same work order is one job",
           module.work_order_id("target", "Bob", "T", goal, context, acceptance),
           module.work_order_id("target", "Bob", "T", goal, context, acceptance))
    # A part cannot forge a section heading of its own: every line of a
    # part is indented, so the target sees three sections and three only.
    forged = goal + "\n\n背景与约束：\n" + context
    body = module.compose_work_order(forged, context, acceptance)
    headings = [line for line in body.splitlines()
                if line.startswith("目标：") or line.startswith("背景与约束：")
                or line.startswith("完成标准：")]
    expect("the work order has exactly three sections", len(headings), 3)


def test_the_work_order_gates(module):
    """The gates a work order has to pass, and the ones it must not slip past."""
    # Ten zero-width spaces are not ten characters of content: they are not
    # whitespace to split(), so they would pass a ten-character gate.
    zero_width = "".join(chr(code) for code in (0x200b, 0x200c, 0x200d,
                                                 0x2060, 0xfeff))
    try:
        module.validate_work_order(
            {"goal": zero_width * 2, "context": "背" * 40, "acceptance": "验" * 30},
            "reach", strict=True)
        refused = False
    except module.ToolError:
        refused = True
    expect("a goal of zero-width characters is refused", refused, True)

    # Two parts that differ only by whitespace are the same text.
    goal = "甲乙丙丁" * 5
    context = "甲乙丙丁" * 4 + " 甲乙丙丁"
    try:
        module.validate_work_order(
            {"goal": goal, "context": context, "acceptance": "验" * 30},
            "reach", strict=True)
        refused = False
    except module.ToolError as error:
        refused = "同一段话" in str(error)
    expect("two parts that differ only by whitespace are the same text",
           refused, True)

    # Two parts that differ only by a zero-width space are the same text
    # too: the invisible characters are taken out BEFORE the parts are
    # compared, so they cannot make one text look like another.
    goal = "把这段结论写成大白话"
    context = "把这段结论写成大白" + chr(0x200b) + "话"
    try:
        module.validate_work_order(
            {"goal": goal, "context": context, "acceptance": "验" * 30},
            "reach", strict=True)
        refused = False
    except module.ToolError as error:
        refused = "同一段话" in str(error)
    expect("two parts that differ only by a zero-width space are the same text",
           refused, True)


def test_a_long_note_is_cut(module):
    """The note goes into the posted work order: it has a maximum."""
    fresh_state(module)
    bots = {
        "caller": bot_row("caller", "Bob - CEO", os.getcwd()),
        "target": bot_row("target", "Alice - CTO", "/tmp/somewhere-else"),
    }
    host = FakeHost(module, bots)
    module.tool_reach({
        "to": "Alice", "title": "T",
        "goal": "把网关的 502 查清楚并修掉它",
        "context": ("昨晚 nginx 重启之后 origin 一直返回 521，"
                    "已经确认是 DNS 解析的问题，冻结区不许动 nginx 的配置。"),
        "acceptance": "改完要有一条 curl 200 的证据，并说明为什么这次不会再复发。",
        "note": "补" * 10000,
    })
    body = host.sends[0]["text"] if host.sends else ""
    expect("the note is cut", len(body) < 12000, True)
    expect("the cut is marked", "已截断" in body, True)


def test_the_note_is_part_of_the_job_id(module):
    """The note is cut where the body is written - not before the job id.

    The same bug as the three parts, one field over: if the note were cut
    before the id was made, two work orders whose notes differ only past
    the cut would get the same id, and the second would be swallowed as
    "already dispatched" - its work would never be done.
    """
    goal = "把网关的 502 查清楚并修掉它"
    context = ("昨晚 nginx 重启之后 origin 一直返回 521，"
               "已经确认是 DNS 解析的问题，冻结区不许动 nginx 的配置。")
    acceptance = "改完要有一条 curl 200 的证据，并说明为什么这次不会再复发。"
    common = "补" * (module.WORK_ORDER_MAX_NOTE + 100)
    note_a = common + "甲"
    note_b = common + "乙"
    first = module.work_order_id("target", "Bob", "T", goal, context, acceptance, note_a)
    second = module.work_order_id("target", "Bob", "T", goal, context, acceptance, note_b)
    expect("two notes past the cut are two jobs", first == second, False)
    expect("the same note is one job",
           module.work_order_id("target", "Bob", "T", goal, context, acceptance, note_a),
           module.work_order_id("target", "Bob", "T", goal, context, acceptance, note_a))
    # The cut happens where the body is written, so the posted text is cut
    # and the id is not.
    body_a = module.build_payload("Bob", "T", goal, context, acceptance, note_a)
    body_b = module.build_payload("Bob", "T", goal, context, acceptance, note_b)
    expect("the two notes render the same", body_a, body_b)
    expect("the rendered note is cut", "已截断" in body_a, True)
    expect("the rendered note is shorter than the note",
           len(body_a) < len(note_a) + len(goal) + len(context)
           + len(acceptance) + len("T") + 200, True)

def test_the_turn_of_a_work_order(module):
    """A NULL turn is an unknown round, not the first round.

    When the work order's own turn is unknown, any final answer counts: a
    bot must not be locked out of its own work by a transcript that does
    not say which round it is.  When the turn IS known, only an answer of
    exactly that turn counts - an answer whose own turn is unknown cannot
    prove that it belongs to that round.
    """
    work_order = {"text": "【自派】这是 Alice - CTO 在群里给自己派的一份活…",
                  "status": "sent"}
    answer = {"text": "已派后台 thread 执行「自派试跑」…", "final": True}
    real_db = module.DB_PATH
    roots = []

    def job():
        now = module.now_ms()
        return {
            "id": "job-guard", "nonce": "n-guard", "shortId": "abcd1234",
            "callerBotId": BOT_ID, "callerBotName": "Alice - CTO",
            "targetBotId": BOT_ID, "targetBotName": "Alice - CTO",
            "title": "自派试跑", "sinceSeq": 100, "sinceAt": now,
            "createdAt": now, "state": "pending", "deliveredSeq": None,
            "deliveries": 0, "selfDispatch": True,
        }

    def with_transcript(rows):
        path, root = write_transcript(rows)
        roots.append(root)
        module.DB_PATH = path

    try:
        # The turn of the work order is unknown: any final answer counts.
        with_transcript([(100, "user", None, work_order),
                         (110, "agent", None, answer)])
        expect("an answer in an unknown turn releases the guard",
               module.in_self_dispatch_turn(BOT_ID, [job()]), False)

        with_transcript([(100, "user", None, work_order),
                         (110, "agent", 117, answer)])
        expect("an answer of another turn releases the guard when the turn is unknown",
               module.in_self_dispatch_turn(BOT_ID, [job()]), False)

        # The turn is known: only an answer of that turn counts.
        with_transcript([(100, "user", 116, work_order),
                         (110, "agent", 116, answer)])
        expect("an answer of the same turn releases the guard",
               module.in_self_dispatch_turn(BOT_ID, [job()]), False)

        with_transcript([(100, "user", 116, work_order),
                         (110, "agent", None, answer)])
        expect("an answer of an unknown turn does not release the guard",
               module.in_self_dispatch_turn(BOT_ID, [job()]), True)

        with_transcript([(100, "user", 0, work_order),
                         (110, "agent", None, answer)])
        expect("an unknown turn is not the first turn",
               module.in_self_dispatch_turn(BOT_ID, [job()]), True)

        with_transcript([(100, "user", 116, work_order),
                         (110, "agent", 117, answer)])
        expect("an answer of another turn does not release the guard",
               module.in_self_dispatch_turn(BOT_ID, [job()]), True)

        with_transcript([(100, "user", 116, work_order),
                         (110, "agent", None, {"text": "通知", "final": False})])
        expect("a notice in an unknown turn does not release the guard",
               module.in_self_dispatch_turn(BOT_ID, [job()]), True)
    finally:
        module.DB_PATH = real_db
        for root in roots:
            shutil.rmtree(root, ignore_errors=True)


# --- the work order ------------------------------------------------------------


def test_work_order_fields(module):
    """The work order is three parts, and all three have to be there.

    The target cannot see the group, so the background and the completion
    standard can only come from the caller.  A work order that leaves them
    out, that says too little, or that writes the same text twice is
    refused - and every problem is listed at once, so the caller does not
    have to guess which one was wrong.
    """
    fresh_state(module)
    write_policy(module, {"version": 1,
                          "defaults": {"strict_workorder": True},
                          "groups": {}})
    bots = {
        "caller": bot_row("caller", "Bob - CEO", os.getcwd()),
        "target": bot_row("target", "Alice - CTO", "/tmp/somewhere-else"),
    }
    host = FakeHost(module, bots)

    def refuse(arguments):
        """The refusal of a work order, or "" when it was accepted."""
        try:
            module.tool_reach(arguments)
        except module.ToolError as error:
            return str(error)
        return ""

    def problems(message):
        """The line that lists what is wrong with the work order."""
        for line in (message or "").splitlines():
            if line.startswith("工作单不合格："):
                return line
        return ""

    # (1) no context at all
    message = refuse({"to": "Alice", "title": "写个结论",
                      "goal": GOAL, "acceptance": ACCEPTANCE})
    expect("a work order without a context is refused", message != "", True)
    expect("the refusal says the context is missing",
           "缺 context" in problems(message), True)
    expect("the refusal does not blame the parts that are there",
           "缺 goal" in problems(message) or "缺 acceptance" in problems(message),
           False)

    # (2) no acceptance at all
    message = refuse({"to": "Alice", "title": "写个结论",
                      "goal": GOAL, "context": CONTEXT})
    expect("a work order without an acceptance is refused", message != "", True)
    expect("the refusal says the acceptance is missing",
           "缺 acceptance" in problems(message), True)

    # (3) two parts missing at once: both are named at once
    message = refuse({"to": "Alice", "title": "写个结论", "goal": GOAL})
    listed = problems(message)
    expect("a work order missing two parts is refused", message != "", True)
    expect("both missing parts are listed at once",
           "缺 context" in listed and "缺 acceptance" in listed, True)

    # (4) a goal that says too little
    message = refuse({"to": "Alice", "title": "写个结论", "goal": "这活太简单了",
                      "context": CONTEXT, "acceptance": ACCEPTANCE})
    expect("a goal that is too thin is refused", message != "", True)
    expect("the refusal says the goal is too thin",
           "太薄" in problems(message) and "goal" in problems(message), True)

    # (5) a placeholder is not a part
    message = refuse({"to": "Alice", "title": "写个结论", "goal": GOAL,
                      "context": "同上", "acceptance": ACCEPTANCE})
    expect("a placeholder is not a context", message != "", True)
    expect("the refusal says the context is a placeholder",
           "占位" in problems(message), True)

    # (6) the same text in all three parts
    same = ("这一段话同时写在三个地方，因为写的人根本没有分开想这三件事的意思，"
            "等于还是一段自由文本的任务书，对方拿到手还是得回头问一遍。")
    message = refuse({"to": "Alice", "title": "写个结论",
                      "goal": same, "context": same, "acceptance": same})
    expect("the same text in all three parts is refused", message != "", True)
    expect("the refusal says the parts are the same text",
           "同一段" in problems(message), True)

    # (7) the old free-text brief is gone, and says so
    message = refuse({"to": "Alice", "title": "写个结论",
                      "brief": "这是一段自由文本的任务书，目标、背景和标准都混在一起。"})
    expect("the old free text brief is refused", message != "", True)
    expect("the refusal says the brief is gone", "brief" in message, True)
    expect("the refusal names all three missing parts",
           "缺 goal" in problems(message) and "缺 context" in problems(message)
           and "缺 acceptance" in problems(message), True)

    # (8) a full work order goes out, with its three sections
    fresh_state(module)
    write_policy(module, {"version": 1,
                          "defaults": {"strict_workorder": True},
                          "groups": {}})
    host = FakeHost(module, bots)
    module.tool_reach({"to": "Alice", "title": "写个结论",
                        "goal": GOAL, "context": CONTEXT, "acceptance": ACCEPTANCE})
    body = host.sends[-1]["text"]
    expect("the full work order goes out", len(host.sends), 1)
    expect("the work order has a goal section", "目标：" in body, True)
    expect("the work order has a context section", "背景与约束：" in body, True)
    expect("the work order has an acceptance section", "完成标准：" in body, True)
    expect("the goal is in the work order", GOAL in body, True)
    expect("the context is in the work order", CONTEXT in body, True)
    expect("the acceptance is in the work order", ACCEPTANCE in body, True)

    # (9) the self-dispatch is checked by the same rules
    message = ""
    try:
        module.tool_reach_self({"title": "自派一份活", "goal": GOAL,
                                 "acceptance": ACCEPTANCE})
    except module.ToolError as error:
        message = str(error)
    expect("the self-dispatch is refused without a context", message != "", True)
    expect("the self-dispatch says the context is missing",
           "缺 context" in problems(message), True)
    expect("the self-dispatch says which tool it is", "reach_self" in message, True)

    # (10) the job id covers the three parts
    fresh_state(module)
    write_policy(module, {"version": 1,
                          "defaults": {"strict_workorder": True},
                          "groups": {}})
    host = FakeHost(module, bots)
    module.tool_reach({"to": "Alice", "title": "写个结论",
                        "goal": GOAL, "context": CONTEXT, "acceptance": ACCEPTANCE})
    first = module.read_orders()[0]["id"]
    again = module.tool_reach({"to": "Alice", "title": "写个结论",
                                "goal": GOAL, "context": CONTEXT,
                                "acceptance": ACCEPTANCE})
    expect("the same work order twice is one job", len(module.read_orders()), 1)
    expect("the same work order twice does not go out twice", len(host.sends), 1)
    expect("the second call says it was already dispatched",
           "已经派过了" in again, True)
    expect("the job is the same one", module.read_orders()[0]["id"], first)

    # The first job is done, so the target is free again.
    order = module.read_orders()[0]
    order["state"] = "delivered"
    module.write_order(order)
    changed = ACCEPTANCE + " 另外把改动的文件清单一起交上来。"
    module.tool_reach({"to": "Alice", "title": "写个结论",
                        "goal": GOAL, "context": CONTEXT, "acceptance": changed})
    orders = module.read_orders()
    expect("another completion standard is another job", len(orders), 2)
    expect("the two jobs have different ids",
           len(orders) == 2 and orders[0]["id"] != orders[1]["id"], True)


# --- 10. the origin of a dispatch, and the brief back into the group --------


def group_bot(bot_id, name, members):
    """One group in the fake roster."""
    return {"id": bot_id, "name": name, "kind": "group", "backend": "",
            "cwd": "", "hidden": False, "deleted": False, "groups": [],
            "members": list(members)}


def write_host_db(bots, entries=(), kv=()):
    """A temp database with the three tables the server reads.

    The bots table is filled with the fake roster, so the group list the
    server reads is the group list the test means.  The entries are the
    transcript rows - (seq, bot_id, kind, turn, data) - and the kv rows are
    the key/value rows - (k, v) - the task boxes.
    """
    root = tempfile.mkdtemp(prefix="outreach-hostdb-")
    path = os.path.join(root, "codync.db")
    db = sqlite3.connect(path)
    try:
        db.execute("create table entries(seq integer primary key, bot_id text, "
                   "kind text, turn integer, data text, created_at integer, "
                   "updated_at integer)")
        db.execute("create table bots(id text primary key, deleted integer, "
                   "config text)")
        db.execute("create table kv(k text primary key, v text)")
        for bot in bots.values():
            config = {"name": bot["name"], "kind": bot.get("kind") or "agent",
                      "members": bot.get("members") or [],
                      "cwd": bot.get("cwd") or "",
                      "backend": bot.get("backend") or "",
                      "threadOf": bot.get("threadOf")}
            db.execute("insert into bots(id, deleted, config) values (?,?,?)",
                       (bot["id"], 1 if bot.get("deleted") else 0,
                        json.dumps(config, ensure_ascii=False)))
        for row in entries:
            seq, bot_id, kind, turn, data = row[:5]
            at = row[5] if len(row) > 5 else 0
            db.execute("insert into entries(seq, bot_id, kind, turn, data, "
                       "created_at, updated_at) values (?,?,?,?,?,?,?)",
                       (seq, bot_id, kind, turn,
                        json.dumps(data, ensure_ascii=False), at, at))
        for key, value in kv:
            db.execute("insert into kv(k, v) values (?,?)",
                       (key, json.dumps(value, ensure_ascii=False)))
        db.commit()
    finally:
        db.close()
    return path, root


def tool_row(seq, lane, title, author="caller", status="pending", at=None,
             turn=1):
    """One row of the host's transcript: a tool call in a lane.

    The row is written when the host starts the call, so by default it is
    as old as this test is - that is what makes it THIS call.  A row that
    is minutes old is a row the host never finished.

    The turn is the turn of the RESPONSE the call belongs to: the host
    writes it when it inserts the row.
    """
    if at is None:
        at = int(time.time() * 1000)
    return (seq, lane, "tool", turn, {"author": author, "title": title,
                                      "status": status}, at)


def brief_order(index=0, **extra):
    """A job that was dispatched in a group.

    It is a SELF-dispatch by default: only a job the bot gave itself is
    reported back into the group by the bot that did the work.  A job the
    bot gave to somebody else is reported by the dispatcher, in the
    dispatcher's own voice - so a delegate never briefs the room over the
    dispatcher's head.
    """
    order = {
        "id": "job-brief-%d" % index,
        "nonce": "n-brief-%d" % index,
        "shortId": "abc12345",
        "callerBotId": "caller",
        "callerBotName": "Bob - CEO",
        "targetBotId": "target",
        "targetBotName": "Alice - CTO",
        "title": "写个结论",
        "originGroupId": "group",
        "originGroupName": "群里的群",
        "sinceSeq": 10,
        "sinceAt": 0,
        "createdAt": 0,
        "state": "delivered",
        "deliveredSeq": 10,
        "deliveries": 1,
        "selfDispatch": True,
    }
    order.update(extra)
    return order


def brief_world(module, bots, entries=(), kv=()):
    """The fake host and the temp database one brief test runs in."""
    host = FakeHost(module, bots)
    path, root = write_host_db(bots, entries=entries, kv=kv)
    real_db = module.DB_PATH
    module.DB_PATH = path
    return host, path, root, real_db


def briefs_of(host):
    """The lines the tool posted into a group."""
    return [send for send in host.sends if send.get("botId") == "group"]


def test_the_origin_of_a_dispatch(module):
    """Which lane a dispatch came from: the group, or nowhere.

    The host writes the row of a tool call before the tool body runs, so
    while this server runs its own row is the pending one, and the lane of
    that row is the group the dispatch was made in.  It is only the origin
    when there is EXACTLY ONE such row: two lanes at once cannot be told
    apart, and the answer is then private - a private dispatch must never
    inherit a group's origin.
    """
    fresh_state(module)
    bots = {
        "caller": bot_row("caller", "Bob - CEO", os.getcwd()),
        "target": bot_row("target", "Alice - CTO", "/tmp/elsewhere"),
        "group": group_bot("group", "群里的群", ["caller", "target"]),
    }
    host = FakeHost(module, bots)

    def origin(rows, tool="reach"):
        path, root = write_host_db(bots, entries=rows)
        real_db = module.DB_PATH
        module.DB_PATH = path
        try:
            return module.origin_group(tool, "caller")
        finally:
            module.DB_PATH = real_db
            shutil.rmtree(root, ignore_errors=True)

    found = origin([tool_row(10, "group", "codync_outreach_reach")])
    expect("a group lane is the origin", (found or {}).get("id"), "group")
    expect("the origin carries the group's name",
           (found or {}).get("name"), "群里的群")

    expect("the bot's own lane is not an origin",
           origin([tool_row(11, "caller", "codync_outreach_reach")]), None)

    # Two lanes at once: the newest row is the GROUP's lane, so a detector
    # that takes the first candidate would hand the private dispatch a
    # group's origin - and the group would hear about work nobody
    # dispatched there.
    expect("two lanes at once have no origin",
           origin([tool_row(12, "caller", "codync_outreach_reach"),
                   tool_row(13, "group", "codync_outreach_reach")]), None)

    expect("a renamed tool is still the tool",
           (origin([tool_row(14, "group", "app-codync_outreach_reach")]) or {}).get("id"),
           "group")
    expect("a prefixed tool is still the tool",
           (origin([tool_row(15, "group", "mcp__codync_outreach__reach")]) or {}).get("id"),
           "group")

    expect("a title that only contains the tool is not this tool",
           origin([tool_row(16, "group", "codync_outreach_reach_and_more")]), None)
    expect("another tool's title is not this tool",
           origin([tool_row(17, "group", "codync_outreach_reach_self")]), None)
    expect("a finished call is not this call",
           origin([tool_row(18, "group", "codync_outreach_reach",
                            status="completed")]), None)
    expect("another bot's call is not this call",
           origin([tool_row(19, "group", "codync_outreach_reach",
                            author="other")]), None)
    expect("a lane that is not a group is not an origin",
           origin([tool_row(20, "target", "codync_outreach_reach")]), None)
    expect("no transcript at all is no origin", origin([]), None)


def test_the_dispatch_records_its_origin(module):
    """A real dispatch writes down WHERE it came from.

    This is the wiring between the detector and the job file: the detector
    finds the lane of this very call, and the job file has to carry it, or
    the group never hears about the work that was dispatched in it.  The
    detector on its own proves nothing - a detector whose result is thrown
    away would leave every test green and the feature dead.

    So this test dispatches for real (against the fake host) and reads the
    job file that came out.
    """
    fresh_state(module)

    def dispatch(lane, tool):
        """One real dispatch, in a lane; the job file it leaves behind."""
        bots = {
            "caller": bot_row("caller", "Bob - CEO", os.getcwd()),
            "target": bot_row("target", "Alice - CTO", "/tmp/elsewhere"),
            "group": group_bot("group", "群里的群", ["caller", "target"]),
        }
        host = FakeHost(module, bots)
        path, root = write_host_db(
            bots, entries=[tool_row(10, lane, tool, author="caller",
                                    status="pending")])
        real_db = module.DB_PATH
        module.DB_PATH = path
        try:
            module.tool_reach({
                "to": "Alice", "title": "写个结论",
                "goal": GOAL, "context": CONTEXT, "acceptance": ACCEPTANCE})
            orders = module.read_orders()
        finally:
            module.DB_PATH = real_db
            shutil.rmtree(root, ignore_errors=True)
        return host, orders

    host, orders = dispatch("group", "codync_outreach_reach")
    expect("the dispatch went out", len(host.sends), 1)
    expect("the job was filed", len(orders), 1)
    if not orders:
        return
    expect("the job carries the group it came from",
           orders[0].get("originGroupId"), "group")
    expect("the job carries the group's name",
           orders[0].get("originGroupName"), "群里的群")

    # The same dispatch in the caller's own private lane: private stays
    # private, and the group hears nothing.
    fresh_state(module)
    host, orders = dispatch("caller", "codync_outreach_reach")
    expect("the private dispatch went out", len(host.sends), 1)
    expect("the private job was filed", len(orders), 1)
    if orders:
        expect("a private job carries no group", orders[0].get("originGroupId"), "")
        expect("a private job carries no group's name",
               orders[0].get("originGroupName"), "")


def test_the_brief_into_the_group(module):
    """The one short line a group-origin job gets back.

    It names the task, it says nothing about the result, it is short, and
    it is posted once.
    """
    fresh_state(module)
    bots = {
        "caller": bot_row("caller", "Bob - CEO", os.getcwd()),
        "target": bot_row("target", "Alice - CTO", "/tmp/elsewhere"),
        "group": group_bot("group", "群里的群", ["caller", "target"]),
    }
    host, path, root, real_db = brief_world(
        module, bots,
        # The live shape: the kv row holds the task LIST itself.
        kv=[("work.target", [
            {"id": "task-42", "brief": "标题：写个结论\nJOB_ID: abc12345\n完成标准：..."},
        ])])
    try:
        order = brief_order()
        expect("the brief is posted", module.maybe_brief(order), True)
        lines = briefs_of(host)
        expect("one line goes into the group", len(lines), 1)
        if not lines:
            return
        line = lines[0]["text"]
        expect("the line names the task", "task-42" in line, True)
        expect("the line is short", len(line) <= 150, True)
        expect("the line is the tool's, not the boss's",
               lines[0].get("pasted"), [line])
        expect("the nonce is the brief's",
               lines[0].get("clientNonce"), "outreach-brief-%s" % order["id"])
        expect("the job says the brief was posted",
               bool(order.get("briefPostedAt")), True)
        expect("the line carries no result", "做完了" in line, False)
        expect("the line is not a relay", "转达" in line, False)

        # The second time: nothing goes out.
        expect("the second brief posts nothing", module.maybe_brief(order), False)
        expect("the second brief sent nothing", len(briefs_of(host)), 1)
    finally:
        module.DB_PATH = real_db
        shutil.rmtree(root, ignore_errors=True)


def test_the_brief_is_not_for_a_private_job(module):
    """A job dispatched only in a private chat stays private."""
    fresh_state(module)
    bots = {
        "caller": bot_row("caller", "Bob - CEO", os.getcwd()),
        "target": bot_row("target", "Alice - CTO", "/tmp/elsewhere"),
        "group": group_bot("group", "群里的群", ["caller", "target"]),
    }
    host, path, root, real_db = brief_world(module, bots)
    try:
        order = brief_order(originGroupId="", originGroupName="")
        expect("a private job gets no brief", module.maybe_brief(order), False)
        expect("a private job sends nothing", len(host.sends), 0)
        expect("a private job is not marked", bool(order.get("briefPostedAt")), False)
    finally:
        module.DB_PATH = real_db
        shutil.rmtree(root, ignore_errors=True)


def test_the_brief_needs_the_group_to_be_still_there(module):
    """No brief when the target or the caller is not in the group any more."""
    fresh_state(module)
    bots = {
        "caller": bot_row("caller", "Bob - CEO", os.getcwd()),
        "target": bot_row("target", "Alice - CTO", "/tmp/elsewhere"),
        "group": group_bot("group", "群里的群", ["caller", "target"]),
    }
    host, path, root, real_db = brief_world(module, bots)
    try:
        order = brief_order()
        order["targetBotId"] = "stranger"
        expect("a target that is not a member gets no brief",
               module.maybe_brief(order), False)
        order = brief_order()
        order["callerBotId"] = "stranger"
        expect("a caller that left the group gets no brief",
               module.maybe_brief(order), False)
        expect("nothing went into the group", len(briefs_of(host)), 0)
    finally:
        module.DB_PATH = real_db
        shutil.rmtree(root, ignore_errors=True)


def test_the_brief_names_exactly_one_member(module):
    """A line that would wake more than the target is not posted.

    Two members with the same first word: the handle of the target is the
    full name, and that name mentions the other member too.  A line that
    wakes two members is not a line that wakes the target.
    """
    fresh_state(module)
    bots = {
        "caller": bot_row("caller", "Bob - CEO", os.getcwd()),
        "target": bot_row("target", "Alice - CTO", "/tmp/elsewhere"),
        "other": bot_row("other", "Alice - CEO", "/tmp/elsewhere-2"),
        "group": group_bot("group", "群里的群", ["caller", "target", "other"]),
    }
    host, path, root, real_db = brief_world(module, bots)
    try:
        order = brief_order()
        expect("a line that wakes two members is not posted",
               module.maybe_brief(order), False)
        expect("nothing went into the group", len(briefs_of(host)), 0)
        # A brief that never goes out has to be visible: a silent drop
        # looks like a feature that never fires.
        counters = (module.read_rooms().get("group") or {}).get("counters") or {}
        expect("the refusal is counted", counters.get("refusedHandle"), 1)
    finally:
        module.DB_PATH = real_db
        shutil.rmtree(root, ignore_errors=True)


def test_which_task_the_brief_names(module):
    """The task the job became - and the job itself when it cannot be told."""
    fresh_state(module)
    bots = {
        "caller": bot_row("caller", "Bob - CEO", os.getcwd()),
        "target": bot_row("target", "Alice - CTO", "/tmp/elsewhere"),
        "group": group_bot("group", "群里的群", ["caller", "target"]),
    }

    def brief_of(tasks, title="写个结论", shape="list"):
        # The live shape is a LIST (measured on the VPS, 2026-11-27): the
        # kv row `work.<bot>` holds the task list itself.  The dict shape
        # with a "tasks" key is kept as a second case, so neither shape is
        # left untested - the first version of this test used ONLY the
        # wrong shape, and the whole suite was green while the live
        # feature found no task at all.
        payload = tasks if shape == "list" else {"tasks": tasks}
        host, path, root, real_db = brief_world(
            module, bots, kv=[("work.target", payload)])
        try:
            order = brief_order(title=title)
            module.maybe_brief(order)
            lines = briefs_of(host)
            return lines[0]["text"] if lines else ""
        finally:
            module.DB_PATH = real_db
            shutil.rmtree(root, ignore_errors=True)

    line = brief_of([{"id": "task-42",
                       "brief": "标题：写个结论\nJOB_ID: abc12345"}])
    expect("the task with the job id is named", "task-42" in line, True)

    # The same, with the other shape.
    line = brief_of([{"id": "task-42",
                       "brief": "标题：写个结论\nJOB_ID: abc12345"}],
                    shape="dict")
    expect("the task is named in the dict shape too", "task-42" in line, True)

    line = brief_of([{"id": "task-77", "brief": "标题：别的活",
                       "result": "做完了\n[OUTREACH_DONE:abc12345]"}])
    expect("the task with the marker is named", "task-77" in line, True)

    line = brief_of([{"id": "task-88", "brief": "标题：别的活"}],
                    title="那份要命的活")
    expect("a job with no task is named by its title", "那份要命的活" in line, True)
    expect("a job with no task names no task id", "task-88" in line, False)

    line = brief_of([{"id": "task-1", "brief": "JOB_ID: abc12345"},
                     {"id": "task-2", "brief": "JOB_ID: abc12345"}],
                    title="那份要命的活")
    expect("a job with several tasks is named by its title",
           "那份要命的活" in line, True)
    expect("a job with several tasks names no task id",
           ("task-1" in line) or ("task-2" in line), False)


def test_the_brief_budget(module):
    """The room's budget knows the brief: it is a question, not an answer."""
    fresh_state(module)
    bots = {
        "caller": bot_row("caller", "Bob - CEO", os.getcwd()),
        "target": bot_row("target", "Alice - CTO", "/tmp/elsewhere"),
        "group": group_bot("group", "群里的群", ["caller", "target"]),
    }
    host, path, root, real_db = brief_world(module, bots)
    try:
        for index in range(3):
            order = brief_order(index)
            expect("brief %d is allowed" % (index + 1),
                   module.maybe_brief(order), True)
        expect("three briefs went out", len(briefs_of(host)), 3)
        order = brief_order(3)
        expect("the fourth brief is refused", module.maybe_brief(order), False)
        expect("the fourth brief did not go out", len(briefs_of(host)), 3)

        # The counters: the briefs that went out, and the one that did not.
        rooms = module.read_rooms()
        counters = (rooms.get("group") or {}).get("counters") or {}
        expect("the briefs that went out are counted", counters.get("trigger"), 3)
        expect("the brief that was refused is counted",
               counters.get("nearTrigger"), 1)
    finally:
        module.DB_PATH = real_db
        shutil.rmtree(root, ignore_errors=True)


def test_the_brief_does_not_close_the_room(module):
    """A brief does not close a ring, and it does not open a silent room.

    The brief is a QUESTION the system asks the room.  It is not an
    answer, so it does not count towards the flood, it does not close a
    ring - and it does not reset the "nobody answers" clock either.  That
    clock belongs to the human: a brief that reset it would let the bots
    keep a silent room open for ever, one question at a time.
    """
    fresh_state(module)
    bots = {
        "caller": bot_row("caller", "Bob - CEO", os.getcwd()),
        "target": bot_row("target", "Alice - CTO", "/tmp/elsewhere"),
        "botA": bot_row("botA", "Anna", "/tmp/a"),
        "botB": bot_row("botB", "Ben", "/tmp/b"),
        "botC": bot_row("botC", "Cora", "/tmp/c"),
        "group": group_bot("group", "群里的群", ["caller", "target"]),
    }
    now = module.now_ms()
    # Three bots in a row: the ring.  A brief is not one of them, and it
    # does not close the ring.
    entries = [
        (1, "group", "agent", 1, {"author": "botA", "text": "A 说的"}, now - 3000),
        (2, "group", "agent", 1, {"author": "botB", "text": "B 说的"}, now - 2000),
        (3, "group", "agent", 1, {"author": "botC", "text": "C 说的"}, now - 1000),
    ]
    host, path, root, real_db = brief_world(module, bots, entries=entries)
    try:
        order = brief_order()
        expect("a brief does not close the ring", module.maybe_brief(order), True)
        expect("the brief went out", len(briefs_of(host)), 1)
    finally:
        module.DB_PATH = real_db
        shutil.rmtree(root, ignore_errors=True)

    # Four bots talking and nobody answering: the room is closed to the
    # bots.  A brief goes in (a question is good for a silent room), but
    # it does NOT reset the clock - the room stays closed to the bots
    # until the human says something.
    fresh_state(module)
    entries = [
        (1, "group", "agent", 1, {"author": "botA", "text": "A 说的"}, now - 4000),
        (2, "group", "agent", 1, {"author": "botB", "text": "B 说的"}, now - 3000),
        (3, "group", "agent", 1, {"author": "botC", "text": "C 说的"}, now - 2000),
        (4, "group", "agent", 1, {"author": "botA", "text": "A 又说的"}, now - 1000),
    ]
    host, path, root, real_db = brief_world(module, bots, entries=entries)
    try:
        order = brief_order()
        expect("a brief goes into a room nobody answers",
               module.maybe_brief(order), True)
        attempt = {"id": "botA", "name": "Anna", "text": "我来了", "now": now}
        budget = {"posts": module.merge_posts(
            module.room_posts("group", module.roster()),
            module.room_log("group")), "trippedAt": module.room_breaker("group")}
        allowed, refusal, _why = module.decide_room_post(budget, attempt)
        expect("the brief does not open a silent room again",
               (allowed, refusal), (False, "escalate"))
    finally:
        module.DB_PATH = real_db
        shutil.rmtree(root, ignore_errors=True)

    # The human says one word: the room is open again.  The human's
    # message is the one with no sender - and it is recognised even when
    # the human PASTED it (upstream: `pasted` holds the runs of a message
    # the human did not type, so a pasted message of the boss's carries it
    # too - measured on the live group at seq 24245, 23012, 20258).
    fresh_state(module)
    entries = [
        (1, "group", "agent", 1, {"author": "botA", "text": "A 说的"}, now - 4000),
        (2, "group", "agent", 1, {"author": "botB", "text": "B 说的"}, now - 3000),
        (3, "group", "agent", 1, {"author": "botC", "text": "C 说的"}, now - 2000),
        (4, "group", "agent", 1, {"author": "botA", "text": "A 又说的"}, now - 1000),
        (5, "group", "user", 1, {"text": "我听着呢",
                                 "clientNonce": "5D1A724F-062A-4154-8B1F-AF82FEA77EA1",
                                 "pasted": ["我听着呢"]}, now - 500),
    ]
    host, path, root, real_db = brief_world(module, bots, entries=entries)
    try:
        attempt = {"id": "botA", "name": "Anna", "text": "我来了", "now": now}
        budget = {"posts": module.merge_posts(
            module.room_posts("group", module.roster()),
            module.room_log("group")), "trippedAt": module.room_breaker("group")}
        allowed, refusal, _why = module.decide_room_post(budget, attempt)
        expect("the human's pasted message opens the room again",
               (allowed, refusal), (True, None))
    finally:
        module.DB_PATH = real_db
        shutil.rmtree(root, ignore_errors=True)


def test_the_brief_is_only_for_a_self_dispatch(module):
    """A delegate never briefs the room over the dispatcher's head.

    A job the bot gave to ITSELF is reported by the bot that did the work:
    the brief names it and asks it to say the conclusion in its own words.

    A job the bot gave to somebody ELSE is not.  Its result goes back to
    the dispatcher in the dispatcher's own private chat, and the dispatcher
    decides whether to report it to the group.  Otherwise the room hears
    the same work twice - measured live on job 76fde39a: three posts in
    the group and two voices for one job.
    """
    fresh_state(module)
    bots = {
        "caller": bot_row("caller", "Bob - CEO", os.getcwd()),
        "target": bot_row("target", "Alice - CTO", "/tmp/elsewhere"),
        "group": group_bot("group", "群里的群", ["caller", "target"]),
    }
    host, path, root, real_db = brief_world(module, bots)
    try:
        delegated = brief_order(selfDispatch=False)
        expect("a job given to somebody else gets no brief",
               module.maybe_brief(delegated), False)
        expect("a delegated job sends nothing into the group",
               len(briefs_of(host)), 0)
        expect("a delegated job is not marked",
               bool(delegated.get("briefPostedAt")), False)

        own = brief_order(selfDispatch=True)
        expect("a job given to itself gets a brief",
               module.maybe_brief(own), True)
        expect("one line goes into the group", len(briefs_of(host)), 1)
    finally:
        module.DB_PATH = real_db
        shutil.rmtree(root, ignore_errors=True)


def test_the_brief_quota_starts_again_when_the_human_speaks(module):
    """At most three briefs since the HUMAN's last real message.

    The count is the room's own state, not a window over the transcript:
    the human's message can be older than any window, and the briefs
    behind their back still add up.  And the human's message starts the
    count again - a room the human is in is not a room to be nagged in.
    """
    fresh_state(module)
    bots = {
        "caller": bot_row("caller", "Bob - CEO", os.getcwd()),
        "target": bot_row("target", "Alice - CTO", "/tmp/elsewhere"),
        "group": group_bot("group", "群里的群", ["caller", "target"]),
    }
    now = module.now_ms()
    # The human spoke a minute ago, the briefs go out NOW: the human's
    # message is the last thing the human said, and the count starts from
    # it.
    human_at = now - 60000
    entries = [
        (1, "group", "user", 4, {"text": "我在", "clientNonce": "boss-1",
                                 "pasted": ["我在"]}, human_at),
    ]
    host, path, root, real_db = brief_world(module, bots, entries=entries)
    try:
        for index in range(3):
            expect("brief %d is allowed" % (index + 1),
                   module.maybe_brief(brief_order(index), now=now), True)
        expect("three briefs went out", len(briefs_of(host)), 3)
        expect("the fourth brief is refused",
               module.maybe_brief(brief_order(3), now=now), False)
        expect("the fourth brief did not go out", len(briefs_of(host)), 3)
        room_state = module.read_rooms().get("group") or {}
        expect("the count is the room's own state",
               room_state.get("briefsSinceHuman"), 3)
        expect("the room remembers when the human spoke",
               room_state.get("lastHumanAt"), human_at)

        # The human speaks again - the count starts again, and a brief goes
        # out: the room the human is in is not a room to be nagged in.
        db = sqlite3.connect(path)
        db.execute("insert into entries(seq, bot_id, kind, turn, data, "
                   "created_at, updated_at) values (?,?,?,?,?,?,?)",
                   (2, "group", "user", 5,
                    json.dumps({"text": "我还在",
                                "clientNonce": "boss-2"}, ensure_ascii=False),
                    now + 1000, now + 1000))
        db.commit()
        db.close()
        expect("a brief goes out again after the human spoke",
               module.maybe_brief(brief_order(4), now=now + 2000), True)
        expect("four briefs went out in the end", len(briefs_of(host)), 4)
        room_state = module.read_rooms().get("group") or {}
        expect("the count started again", room_state.get("briefsSinceHuman"), 1)
        expect("the room remembers the newer message",
               room_state.get("lastHumanAt"), now + 1000)
    finally:
        module.DB_PATH = real_db
        shutil.rmtree(root, ignore_errors=True)


def test_the_brief_quota_is_the_groups_own(module):
    """The quota is the group's: the policy file sets it per group."""
    fresh_state(module)
    bots = {
        "caller": bot_row("caller", "Bob - CEO", os.getcwd()),
        "target": bot_row("target", "Alice - CTO", "/tmp/elsewhere"),
        "group": group_bot("group", "群里的群", ["caller", "target"]),
    }
    host, path, root, real_db = brief_world(module, bots)
    try:
        policy = module.group_policy("group", "群里的群")
        expect("the default quota is three",
               policy["brief_quota_without_boss"], module.BRIEF_MAX)
        expect("the default is one voice per job",
               policy["briefing_mode"], "dri")
        expect("cross-group reach is closed by default",
               policy["allow_cross_group_reach"], False)

        # The policy file is written by the operator, once, at setup.
        with open(os.path.join(module.STATE_DIR, "group_policy.json"),
                  "w", encoding="utf-8") as handle:
            json.dump({"groups": {"群里的群": {
                "briefing_mode": "dri",
                "allow_cross_group_reach": False,
                "brief_quota_without_boss": 1,
            }}}, handle, ensure_ascii=False)

        expect("the quota is the group's own",
               module.group_policy("group", "群里的群")
               ["brief_quota_without_boss"], 1)
        expect("the group is found by its name too",
               module.group_policy("other", "群里的群")
               ["brief_quota_without_boss"], 1)

        expect("the first brief is allowed",
               module.maybe_brief(brief_order(0)), True)
        expect("the second brief is refused by the group's quota",
               module.maybe_brief(brief_order(1)), False)
        expect("one brief went out", len(briefs_of(host)), 1)
    finally:
        module.DB_PATH = real_db
        shutil.rmtree(root, ignore_errors=True)


def test_a_group_does_not_reach_outside_itself(module):
    """A group is a boundary, and the policy file is the only door.

    The group of a dispatch is OBSERVED - it is the lane the call happened
    in - so the boundary needs no table and no copy of the roster.  The
    default is closed: the exception is written down, the rule is not.
    """
    fresh_state(module)
    bots = {
        "caller": bot_row("caller", "Bob - CEO", os.getcwd()),
        "target": bot_row("target", "Alice - CTO", "/tmp/elsewhere"),
        "outsider": bot_row("outsider", "Erin - CFO", "/tmp/outside"),
        "group": group_bot("group", "群里的群", ["caller", "target"]),
    }

    def reach(tool_row_seq):
        """One reach from the group's lane; the refusal it got, if any."""
        host = FakeHost(module, bots)
        path, root = write_host_db(bots, entries=[tool_row_seq])
        real_db = module.DB_PATH
        module.DB_PATH = path
        try:
            module.tool_reach({
                "to": "Erin", "title": "写个结论",
                "goal": GOAL, "context": CONTEXT, "acceptance": ACCEPTANCE})
            return "went out", host
        except module.ToolError as error:
            return str(error), host
        finally:
            module.DB_PATH = real_db
            shutil.rmtree(root, ignore_errors=True)

    refusal, host = reach(tool_row(10, "group", "codync_outreach_reach"))
    expect("a reach out of the group is refused",
           "不在" in refusal and "群是边界" in refusal, True)
    expect("nothing went out", len(host.sends), 0)

    # The policy file opens the door, and only the policy file does.
    with open(os.path.join(module.STATE_DIR, "group_policy.json"),
              "w", encoding="utf-8") as handle:
        json.dump({"groups": {"group": {
            "allow_cross_group_reach": True}}}, handle, ensure_ascii=False)
    refusal, host = reach(tool_row(11, "group", "codync_outreach_reach"))
    expect("the policy file opens the door", refusal, "went out")
    expect("the work order went out", len(host.sends), 1)


def test_the_brief_triggered_turn_cannot_dispatch(module):
    """The response a brief started may not start new work.

    The brief asks the target a question.  The answer is the target's own
    words - not a new piece of work.  A dispatch made in the response a
    brief started is how the loop is made: brief -> answer -> work ->
    brief -> answer.

    The trigger is found by TURN: the entry that started a response is the
    newest user entry of the lane whose turn is below the response's turn.
    The seq rule is not the same thing - a brief that lands in the middle
    of a running response is newer by seq but starts no response - so a
    dispatch from the boss's own turn is not refused.
    """
    fresh_state(module)
    bots = {
        "caller": bot_row("caller", "Alice - CTO", os.getcwd()),
        "target": bot_row("target", "Bob - CEO", "/tmp/elsewhere"),
        "group": group_bot("group", "群里的群", ["caller", "target"]),
    }

    def reach(entries):
        """One reach in a lane; the refusal it got, if any."""
        host = FakeHost(module, bots)
        path, root = write_host_db(bots, entries=entries)
        real_db = module.DB_PATH
        module.DB_PATH = path
        try:
            module.tool_reach({
                "to": "Bob", "title": "写个结论",
                "goal": GOAL, "context": CONTEXT, "acceptance": ACCEPTANCE})
            return "went out", host
        except module.ToolError as error:
            return str(error), host
        finally:
            module.DB_PATH = real_db
            shutil.rmtree(root, ignore_errors=True)

    # The brief started the response: the dispatch is refused.
    brief_triggered = [
        (10, "group", "user", 4, {"text": "@Alice 活干完了，说两句",
                                  "clientNonce": "outreach-brief-job-1",
                                  "pasted": ["@Alice 活干完了，说两句"]}, 0),
        tool_row(11, "group", "codync_outreach_reach", turn=5),
    ]
    refusal, host = reach(brief_triggered)
    expect("a dispatch in the brief's turn is refused",
           "简报" in refusal, True)
    expect("the refusal says not to retry", "不要重试" in refusal, True)
    expect("nothing went out", len(host.sends), 0)

    # The boss started the response, and a brief landed in the middle of
    # it (a higher seq, a higher turn, but it starts no response).
    boss_triggered = [
        (10, "group", "user", 4, {"text": "@Alice 干活", "clientNonce": "boss-1"},
         0),
        (11, "group", "agent", 5, {"author": "caller", "text": "说的"}, 0),
        (12, "group", "user", 6, {"text": "@Alice 简报",
                                  "clientNonce": "outreach-brief-job-2",
                                  "pasted": ["@Alice 简报"]}, 0),
        tool_row(13, "group", "codync_outreach_reach", turn=5),
    ]
    refusal, host = reach(boss_triggered)
    expect("a dispatch from the boss's own turn goes out",
           refusal, "went out")
    expect("the work order went out", len(host.sends), 1)


def test_a_human_message_is_read_by_its_nonce(module):
    """Who spoke is read from the nonce, and from nothing else.

    Upstream, `pasted` holds "the runs of a user message the user typed
    themselves: not pasted, quoted or forwarded text" - so the HUMAN's own
    message carries it whenever the human pasted or quoted something.
    Measured on the live group: the boss's messages carry `pasted` both
    set (seq 24245, 23012, 20258, 20230) and unset (seq 24513, 24440).

    So a human message that was pasted is still the human's message: it
    opens the room, and it is not "a bot talking where nobody answers".
    """
    fresh_state(module)
    bots = {
        "caller": bot_row("caller", "Bob - CEO", os.getcwd()),
        "target": bot_row("target", "Alice - CTO", "/tmp/elsewhere"),
        "botA": bot_row("botA", "Anna", "/tmp/a"),
        "group": group_bot("group", "群里的群", ["caller", "target"]),
    }
    now = module.now_ms()

    def room_of(entries):
        """The room's posts, for a transcript."""
        host, path, root, real_db = brief_world(module, bots, entries=entries)
        try:
            return module.room_posts("group", module.roster())
        finally:
            module.DB_PATH = real_db
            shutil.rmtree(root, ignore_errors=True)

    # The human pasted, and the host gave the message no nonce.
    posts = room_of([
        (1, "group", "user", 1, {"text": "我听着呢", "pasted": ["我听着呢"]},
         now - 1000),
    ])
    expect("a pasted message with no nonce is the human's",
           [(post["id"], post["name"]) for post in posts], [("", "")])

    # The human pasted and the host minted a UUID.
    posts = room_of([
        (1, "group", "user", 1, {"text": "我听着呢",
                                 "clientNonce": "5D1A724F-062A-4154-8B1F",
                                 "pasted": ["我听着呢"]}, now - 1000),
    ])
    expect("a pasted message with a UUID is the human's",
           [(post["id"], post["name"]) for post in posts], [("", "")])

    # A tool post is a tool post: it has a sender.
    posts = room_of([
        (1, "group", "user", 1, {"text": "【Bob 转达】结论是三行",
                                 "clientNonce": "speak-90e6f49386f8e561b725",
                                 "pasted": ["【Bob 转达】结论是三行"]}, now - 1000),
    ])
    expect("a tool post has a sender",
           [(post["id"], post["name"]) for post in posts], [("caller", "Bob")])

    # The round-5.5 marker: [outreach · <name>]. Same attribution; old
    # transcript rows keep theirs through the legacy parse.
    posts = room_of([
        (2, "group", "user", 1, {"text": "[outreach · Bob] 结论是三行",
                                 "clientNonce": "speak-90e6f49386f8e561b725",
                                 "pasted": ["[outreach · Bob] 结论是三行"]}, now - 1000),
    ])
    expect("the [outreach · name] marker has a sender",
           [(post["id"], post["name"]) for post in posts], [("caller", "Bob")])

    # The system's brief is a tool post, but not a bot's post.
    posts = room_of([
        (1, "group", "user", 1, {"text": "@Alice 活干完了",
                                 "clientNonce": "outreach-brief-job-1",
                                 "pasted": ["@Alice 活干完了"]}, now - 1000),
    ])
    expect("the brief is the system's post",
           [(post["id"], post["name"]) for post in posts],
           [("", module.BRIEF_NAME)])


def test_the_brief_quota_is_seeded_from_the_transcript(module):
    """An upgrade does not hand the room a fresh quota.

    The room's own count starts at zero when the build that counts it
    arrives, and the briefs that already went out are in the transcript.
    So the first count of a room is SEEDED from the transcript: the room
    keeps the budget it has already spent.
    """
    fresh_state(module)
    bots = {
        "caller": bot_row("caller", "Bob - CEO", os.getcwd()),
        "target": bot_row("target", "Alice - CTO", "/tmp/elsewhere"),
        "group": group_bot("group", "群里的群", ["caller", "target"]),
    }
    now = module.now_ms()
    # Three briefs already went out in this room, before the counting
    # build arrived.
    entries = [
        (1, "group", "user", 4, {"text": "@Alice 活干完了",
                                 "clientNonce": "outreach-brief-old-1",
                                 "pasted": ["x"]}, now - 90000),
        (2, "group", "user", 5, {"text": "@Alice 活干完了",
                                 "clientNonce": "outreach-brief-old-2",
                                 "pasted": ["x"]}, now - 80000),
        (3, "group", "user", 6, {"text": "@Alice 活干完了",
                                 "clientNonce": "outreach-brief-old-3",
                                 "pasted": ["x"]}, now - 70000),
    ]
    host, path, root, real_db = brief_world(module, bots, entries=entries)
    try:
        expect("a brief is refused: the room already had three",
               module.maybe_brief(brief_order(), now=now), False)
        expect("nothing went out", len(briefs_of(host)), 0)
        room_state = module.read_rooms().get("group") or {}
        expect("the count is the three that already went out",
               room_state.get("briefsSinceHuman"), 3)
    finally:
        module.DB_PATH = real_db
        shutil.rmtree(root, ignore_errors=True)


def test_the_room_log_counts_one_post_once(module):
    """The same post logged twice is one post.

    The nonce is the one-shot guard the host uses: a crash between the post
    going out and the job file being written sends it again, and the host
    returns the entry it already has.  The room's log must not count that as
    two posts, or the brief cap fires at half the rate.
    """
    fresh_state(module)
    now = module.now_ms()
    post = {"id": "", "name": module.BRIEF_NAME, "text": "@Alice 任务 abc 跑完了",
            "at": now, "nonce": "outreach-brief-job-1"}
    module.log_room_post("group", post)
    module.log_room_post("group", dict(post))
    posts = module.room_log("group")
    expect("the same post is one post", len(posts), 1)
    counters = (module.read_rooms().get("group") or {}).get("counters") or {}
    expect("the brief is counted once", counters.get("trigger"), 1)


def test_the_work_order_thresholds(module):
    """The minimum lengths of the three parts.

    The background and the completion standard used to be 40 and 25
    characters: a bot had to pad them, and padded text is not content.
    """
    fresh_state(module)
    bots = {
        "caller": bot_row("caller", "Bob - CEO", os.getcwd()),
        "target": bot_row("target", "Alice - CTO", "/tmp/elsewhere"),
    }
    host = FakeHost(module, bots)

    parts = {}
    accepted = True
    try:
        parts = module.validate_work_order(
            {"goal": GOAL, "context": "背" * 15, "acceptance": "验" * 15}, "reach", strict=True)
    except module.ToolError:
        accepted = False
    expect("a 15-character context is accepted", accepted, True)
    expect("a 15-character acceptance is accepted",
           parts.get("acceptance"), "验" * 15)

    refused = False
    try:
        module.validate_work_order(
            {"goal": GOAL, "context": "背" * 14, "acceptance": "验" * 15}, "reach", strict=True)
    except module.ToolError:
        refused = True
    expect("a 14-character context is refused", refused, True)

    refused = False
    try:
        module.validate_work_order(
            {"goal": GOAL, "context": "背" * 15, "acceptance": "验" * 14}, "reach", strict=True)
    except module.ToolError:
        refused = True
    expect("a 14-character acceptance is refused", refused, True)


def test_a_padded_work_order_is_refused(module):
    """A work order that pads its way past the gate is refused.

    The gate counts characters, so padding used to count: ten dots were
    ten characters, and "同上" four times was a goal.  A gate that can be
    padded is not a gate - so what is measured is what the part SAYS: the
    punctuation, the whitespace and the placeholder words do not count, and
    a part of nothing but digits is not an intent either.
    """
    fresh_state(module)

    def refused(parts):
        try:
            module.validate_work_order(parts, "reach", strict=True)
        except module.ToolError:
            return True
        return False

    # (1) the placeholder word, repeated until it is long enough
    expect("a goal padded with 同上 is refused",
           refused({"goal": "同上" * 4 + "ab", "context": CONTEXT,
                    "acceptance": ACCEPTANCE}), True)
    # (2) the punctuation, repeated until it is long enough
    expect("a goal padded with 。 is refused",
           refused({"goal": "。" * 9 + "好", "context": CONTEXT,
                    "acceptance": ACCEPTANCE}), True)
    # (3) a single placeholder word, repeated
    expect("a context padded with 略 is refused",
           refused({"goal": GOAL, "context": "略" * 14 + "x",
                    "acceptance": ACCEPTANCE}), True)
    # (4) a date, not an intent
    expect("a goal of digits only is refused",
           refused({"goal": "20261128" * 2, "context": CONTEXT,
                    "acceptance": ACCEPTANCE}), True)

    # And the gate is still a gate, not a wall: real words still pass, and
    # the punctuation in them does not count against them.
    expect("a real goal with punctuation in it is accepted",
           refused({"goal": "结论、边界、限制都要写清楚", "context": CONTEXT,
                    "acceptance": ACCEPTANCE}), False)
    expect("the punctuation is not counted against the goal",
           module.work_order_length("结论、边界、限制都要写清楚"), 11)
    expect("the placeholder words are not counted either",
           module.work_order_length("同上" * 4 + "ab"), 2)
    expect("a part of digits has no word in it",
           module.work_order_has_word("20261128"), False)
    expect("a part with a word in it has one",
           module.work_order_has_word("2026 年的目标"), True)


def test_the_origin_is_this_call_and_not_an_older_one(module):
    """The origin has to be THIS call, not a row an older call left behind.

    The host writes the row of a call before the body runs and finishes it
    after - but a call that dies leaves its row behind, running, forever.
    Such a row is in a group lane, it is by the same bot, and its title
    names the same tool - so a detector that only looks for "one running
    row of mine" hands a PRIVATE dispatch the origin of a dead call in a
    group, and the group hears about work nobody dispatched there.

    So the candidate has to be the caller's NEWEST running call, and it
    has to be young: the row of this call was written milliseconds ago.
    """
    fresh_state(module)
    bots = {
        "caller": bot_row("caller", "Bob - CEO", os.getcwd()),
        "target": bot_row("target", "Alice - CTO", "/tmp/elsewhere"),
        "group": group_bot("group", "群里的群", ["caller", "target"]),
    }

    def origin(rows, tool="reach"):
        path, root = write_host_db(bots, entries=rows)
        real_db = module.DB_PATH
        module.DB_PATH = path
        try:
            return module.origin_group(tool, "caller")
        finally:
            module.DB_PATH = real_db
            shutil.rmtree(root, ignore_errors=True)

    now = int(time.time() * 1000)
    old = now - 10 * 60 * 1000          # ten minutes old: a call that died

    # A dead call in a group lane, and nothing else: it is not this call.
    expect("a row that is minutes old is not this call",
           origin([tool_row(30, "group", "codync_outreach_reach", at=old)]), None)
    # The same dead row together with our own row: the dead one is not a
    # candidate any more, so ours is the one that is left.
    expect("a dead row does not hide ours",
           (origin([tool_row(30, "group", "codync_outreach_reach", at=old),
                    tool_row(31, "group", "codync_outreach_reach")]) or {}).get("id"),
           "group")
    # Two running rows of ours: they cannot be told apart, so the answer
    # is private.
    expect("two running rows of ours have no origin",
           origin([tool_row(30, "group", "codync_outreach_reach"),
                   tool_row(32, "group", "codync_outreach_reach")]), None)
    # Another server's tool, whose title ends in the same word.
    expect("another server's tool is not this tool",
           origin([tool_row(33, "group", "other_server_reach")]), None)
    # Our own row, a moment old: the group.
    expect("our own row is the origin",
           (origin([tool_row(34, "group", "codync_outreach_reach")]) or {}).get("id"),
           "group")


def test_the_brief_names_the_target_alone(module):
    """The brief names the target - and nobody else.

    The host wakes a member when the text holds `@<handle>`, so a handle
    that is another member's handle wakes that member too.  The first
    word of the target's name is tried first, and when that wakes two
    members the next name is tried - so the brief goes out naming one
    member, instead of not going out at all.
    """
    fresh_state(module)
    bots = {
        "caller": bot_row("caller", "Bob - CEO", os.getcwd()),
        "target": bot_row("target", "Alice - CTO", "/tmp/elsewhere"),
        # Another member whose handle is not the target's.
        "other": bot_row("other", "Dan - CFO", "/tmp/elsewhere-2"),
        "group": group_bot("group", "群里的群", ["caller", "target", "other"]),
    }
    host, path, root, real_db = brief_world(module, bots)
    try:
        order = brief_order()
        expect("the brief goes out", module.maybe_brief(order), True)
        lines = briefs_of(host)
        expect("one line goes into the group", len(lines), 1)
        if not lines:
            return
        line = lines[0]["text"]
        expect("the line names the target", "Alice" in line, True)
        expect("the line wakes the target alone",
               module.woken_members(line, bots["group"], bots), {"target"})
    finally:
        module.DB_PATH = real_db
        shutil.rmtree(root, ignore_errors=True)


def test_the_brief_through_the_delivery_timer(module, deliver):
    """The delivery timer posts the brief, and the job says it did."""
    fresh_state(module)
    bots = {
        "caller": bot_row("caller", "Bob - CEO", os.getcwd()),
        "target": bot_row("target", "Alice - CTO", "/tmp/elsewhere"),
        "group": group_bot("group", "群里的群", ["caller", "target"]),
    }
    host, path, root, real_db = brief_world(module, bots)
    try:
        now = module.now_ms()
        order = brief_order(state="pending", deliveredSeq=None, deliveries=0,
                            sinceSeq=100, sinceAt=now, createdAt=now)
        module.write_order(order)
        host.replies = [
            {"kind": "agent", "seq": 150, "createdAt": now + 100,
             "data": {"text": "做完了。\n[OUTREACH_DONE:abc12345]"}},
        ]
        host.tasks = []
        delivered = deliver.handle(module, order, module.now_ms(), {}, None)
        expect("the result is delivered", delivered, True)
        lines = briefs_of(host)
        expect("the group got the brief too", len(lines), 1)
        expect("the job says the brief was posted",
               bool(module.read_orders()[0].get("briefPostedAt")), True)
    finally:
        module.DB_PATH = real_db
        shutil.rmtree(root, ignore_errors=True)


def test_the_delegated_delivery_carries_the_dri_closing_note(module, deliver):
    """A delegated job from a group tells the dispatcher to close the loop.

    One job, one voice: the downstream NEVER reports into the group, so
    the dispatcher has to - and the delivery is the one moment it is sure
    to read.  So the delivery carries the instruction: which group, that
    this bot is the DRI, and the ONE path to close it.

    The old tail said "report or not - you decide", and that is exactly
    the sentence that kept the result sitting in the dispatcher's chat:
    the note has to REPLACE it, not sit below it.
    """
    fresh_state(module)
    bots = {
        "caller": bot_row("caller", "Bob - CEO", os.getcwd()),
        "target": bot_row("target", "Alice - CTO", "/tmp/elsewhere"),
        "group": group_bot("group", "群里的群", ["caller", "target"]),
    }
    FakeHost(module, bots)

    order = brief_order(selfDispatch=False, state="pending",
                        deliveredSeq=None, deliveries=0)
    closing = module.dri_closing_note(order)
    expect("the delegated job carries the closing note",
           "【outreach 回群提示】" in closing, True)
    expect("the note names the group", "群里的群" in closing, True)
    expect("the note gives neutral guidance",
           "回群说明一次" in closing, True)
    expect("the note has no role or reporting style",
           any(word in closing for word in ("DRI", "汇报", "老板", "负责人", "拍板")),
           False)
    expect("the note gives one path",
           "speak_in_group(to=\"Bob - CEO\", waitSeconds=0" in closing,
           True)
    expect("the note says the group hears it once", "只回群一次" in closing, True)
    expect("the closing hint passes the target bot ID to reach_status",
           "reach_status(to=\"target\", waitSeconds=0)" in closing, True)
    expect("the closing hint does not pass the target name to reach_status",
           "reach_status(to=\"Alice - CTO\"" in closing, False)

    text = deliver.delivery_text(order, "结论在这儿。", "", closing, True)
    expect("the delivery carries the note", "【outreach 回群提示】" in text, True)
    expect("the delivery tail names the closing itself",
           "结果由派活的这一方回群说明一次" in text, True)
    expect("the delivery does not leave it to the dispatcher",
           "回群与否由你自己决定" in text, False)
    expect("the delivery says it closes the loop once",
           "回群说明一次" in text, True)

    # A self-dispatch: the result is already in the bot's own chat, and the
    # group already heard the brief.
    expect("a self-dispatch has no closing note",
           module.dri_closing_note(brief_order(selfDispatch=True)), "")

    # The second delivery of the same job (the report that follows the
    # acknowledgement): the hint was already given, and a second one would
    # wake the dispatcher twice for one job.  But the TAIL still has to say
    # that the group is waiting - a private-chat tail here would tell the
    # dispatcher that the group does not need to hear about the job, which
    # is the opposite of the truth.
    second = brief_order(selfDispatch=False, deliveredSeq=42)
    expect("the second delivery has no closing note",
           module.dri_closing_note(second), "")
    second_text = deliver.delivery_text(second, "结论在这儿。", "", "", True)
    expect("the second delivery still says the group is waiting",
           "如果这份活还没回过群，就回一次" in second_text, True)
    expect("the second delivery does not say it stays in the private chat",
           "只回到这个私聊" in second_text, False)

    # A job dispatched in a private chat: there is no group to close in.
    private = brief_order(selfDispatch=False, originGroupId="",
                          originGroupName="")
    expect("a private job has no closing note",
           module.dri_closing_note(private), "")
    private_text = deliver.delivery_text(private, "结论在这儿。")
    expect("the private delivery says it stays here",
           "只回到这个私聊" in private_text, True)


def test_the_lost_origin_is_recovered_from_the_transcript(module):
    """A job whose origin was lost at dispatch time still knows its group.

    The dispatch records the group when the lane could be told.  When it
    could not - two lanes running at once, a stale row, a locked
    transcript - the job file says nothing, and the dispatcher would
    never hear that there IS a group to close the loop in.  The gap would
    be silent.

    The chain is exact, not a guess: the work order of THIS job (it
    carries the job's own nonce) was posted into the target's chat, and
    the tool row that wrote it was written a moment earlier, in the lane
    the dispatch happened in.

    And the rule is the dispatch's own rule: exactly ONE candidate, and it
    has to be a group lane.  The caller's own lane counts as a candidate -
    that is the candidate that made the dispatch ambiguous in the first
    place.
    """
    fresh_state(module)
    bots = {
        "caller": bot_row("caller", "Bob - CEO", os.getcwd()),
        "target": bot_row("target", "Alice - CTO", "/tmp/elsewhere"),
        "group": group_bot("group", "群里的群", ["caller", "target"]),
    }
    FakeHost(module, bots)
    at = int(time.time() * 1000)
    lost = brief_order(selfDispatch=False, originGroupId="",
                       originGroupName="", createdAt=at,
                       deliveredSeq=None, deliveries=0)
    nonce = lost.get("nonce")
    work_order = (30, "target", "user", 1,
                  {"clientNonce": nonce, "text": "【派活】"}, at)
    path, root = write_host_db(
        bots, entries=[tool_row(20, "group", "codync_outreach_reach", at=at),
                       work_order])
    real_db = module.DB_PATH
    module.DB_PATH = path
    try:
        recovered = module.dri_closing_note(lost)
    finally:
        module.DB_PATH = real_db
        shutil.rmtree(root, ignore_errors=True)
    expect("the lost origin is recovered", "群里的群" in recovered, True)

    # The caller's own lane at the same time: two lanes at once, so the
    # answer is private - exactly what the dispatch decided.
    path, root = write_host_db(
        bots, entries=[tool_row(20, "group", "codync_outreach_reach", at=at),
                       tool_row(21, "caller", "codync_outreach_reach", at=at),
                       work_order])
    module.DB_PATH = path
    try:
        expect("the caller's own lane at the same time has no origin",
               module.dri_closing_note(lost), "")
    finally:
        module.DB_PATH = real_db
        shutil.rmtree(root, ignore_errors=True)

    # A row that is not our tool's call is not the origin either.
    path, root = write_host_db(
        bots, entries=[tool_row(22, "group", "some_other_tool", at=at),
                       work_order])
    module.DB_PATH = path
    try:
        expect("another tool's row is not the origin",
               module.dri_closing_note(lost), "")
    finally:
        module.DB_PATH = real_db
        shutil.rmtree(root, ignore_errors=True)

    # Two groups at once: a job must never be reported into a group we had
    # to guess - the same rule the dispatch uses.
    two = {"group": group_bot("group", "群里的群", ["caller", "target"]),
           "other": group_bot("other", "另一个群", ["caller", "target"])}
    FakeHost(module, two)
    path, root = write_host_db(
        two, entries=[tool_row(23, "group", "codync_outreach_reach", at=at),
                      tool_row(24, "other", "codync_outreach_reach", at=at),
                      work_order])
    module.DB_PATH = path
    try:
        expect("two groups at once have no origin",
               module.dri_closing_note(lost), "")
    finally:
        module.DB_PATH = real_db
        shutil.rmtree(root, ignore_errors=True)


def test_the_job_file_keeps_the_origin(module):
    """The origin and the brief's mark survive another writer's save.

    The delivery timer and the agent's own `reach_status` both read a job
    file and write it back.  A writer that read the file before the
    dispatch wrote the origin down must not erase it - the group would
    never hear about the job.
    """
    current = {"id": "j", "state": "pending", "deliveredSeq": None,
               "deliveries": 0, "originGroupId": "group",
               "originGroupName": "群里的群", "briefPostedAt": 1000}
    incoming = {"id": "j", "state": "pending", "deliveredSeq": None,
                "deliveries": 0}
    merged = module.merge_orders(current, incoming)
    expect("the origin survives another writer", merged.get("originGroupId"), "group")
    expect("the group's name survives another writer",
           merged.get("originGroupName"), "群里的群")
    expect("the brief's mark survives another writer",
           merged.get("briefPostedAt"), 1000)

    later = dict(incoming)
    later["briefPostedAt"] = 2000
    merged = module.merge_orders(current, later)
    expect("the earliest brief mark is kept", merged.get("briefPostedAt"), 1000)


# --- round 5: the marker is the only closing ----------------------------------


def aged_job(module, job_id="job-long", short_id="abcd1234", age_minutes=40,
             **extra):
    """A pending job that was dispatched `age_minutes` ago."""
    now = module.now_ms()
    order = {
        "id": job_id, "nonce": "n-" + job_id, "shortId": short_id,
        "callerBotId": "caller", "callerBotName": "Bob - CEO",
        "targetBotId": "target", "targetBotName": "Alice - CTO",
        "title": "一份长活", "sinceSeq": 50,
        "sinceAt": now - age_minutes * 60 * 1000,
        "createdAt": now - age_minutes * 60 * 1000,
        "state": "pending", "deliveredSeq": None, "deliveries": 0,
    }
    order.update(extra)
    return order


def test_time_closes_nothing(module, deliver):
    """T2: a long job, an unmarked ack, threads still running.

    Time used to deliver whatever the target last said once the job had
    "waited long enough" - a 25-character acknowledgement became the
    recorded result of an 86-minute job.  Now the ack stays intermediate,
    the dispatcher gets ONE heartbeat, and the job stays open.
    """
    fresh_state(module)
    bots = {
        "caller": bot_row("caller", "Bob - CEO", os.getcwd()),
        "target": bot_row("target", "Alice - CTO", "/tmp/somewhere-else"),
    }
    host = FakeHost(module, bots)
    order = aged_job(module)
    module.write_order(order)
    host.replies = [{"kind": "agent", "seq": 100,
                     "createdAt": order["createdAt"] + 60 * 1000,
                     "data": {"text": "已派发双仓后台线程执行，待回传实测证据后审阅签认。"}}]
    host.tasks = [{"status": "running"}]
    now = module.now_ms()
    delivered = deliver.handle(module, order, now, {}, None)
    expect("the ack is not delivered, whatever the job's age", delivered, False)
    expect("the job is still open", order.get("state"), "pending")
    expect("the dispatcher got one heartbeat", len(host.sends), 1)
    expect("the heartbeat is the heartbeat",
           host.sends[0]["clientNonce"], "outreach-heartbeat-" + order["id"])
    expect("the heartbeat says the threads are running",
           "还在跑" in host.sends[0]["text"], True)
    deliver.handle(module, order, now + 20 * 1000, {}, None)
    expect("the heartbeat fires once, not every pass", len(host.sends), 1)


def test_the_stuck_alert_says_what_the_target_last_said(module, deliver):
    """T6: nothing running, the target silent, no marker.

    The dispatcher gets ONE alert with the target's last words verbatim,
    and the job stays open - a stuck target must not be closed by the
    clock, and it must not be forgotten either.
    """
    fresh_state(module)
    bots = {
        "caller": bot_row("caller", "Bob - CEO", os.getcwd()),
        "target": bot_row("target", "Alice - CTO", "/tmp/somewhere-else"),
    }
    host = FakeHost(module, bots)
    order = aged_job(module, job_id="job-stuck")
    module.write_order(order)
    last_words = "卡住了，我先去查别的环境。"
    host.replies = [{"kind": "agent", "seq": 100,
                     "createdAt": module.now_ms() - 12 * 60 * 1000,
                     "data": {"text": last_words}}]
    host.tasks = [{"status": "done"}]
    delivered = deliver.handle(module, order, module.now_ms(), {}, None)
    expect("the stuck job is not delivered", delivered, False)
    expect("the job stays open", order.get("state"), "pending")
    expect("the dispatcher got one alert", len(host.sends), 1)
    expect("the alert quotes the target's last words",
           last_words in host.sends[0]["text"], True)
    expect("the alert names the way out (a late marker)",
           "OUTREACH_DONE" in host.sends[0]["text"], True)
    expect("the alert names the way out (reach_close)",
           "reach_close" in host.sends[0]["text"], True)
    # And the silence does not re-alarm: the next timer pass adds nothing.
    deliver.handle(module, order, module.now_ms() + 20 * 1000, {}, None)
    expect("the stuck alert fires once, not every pass", len(host.sends), 1)


def test_the_stuck_alert_fires_for_a_target_that_never_spoke(module, deliver):
    """No replies at all, no threads: the most stuck case of all.

    The patrol used to sit behind the early return that skipped jobs with
    no new replies - exactly the case it existed for.
    """
    fresh_state(module)
    bots = {
        "caller": bot_row("caller", "Bob - CEO", os.getcwd()),
        "target": bot_row("target", "Alice - CTO", "/tmp/somewhere-else"),
    }
    host = FakeHost(module, bots)
    order = aged_job(module, job_id="job-silent", age_minutes=45)
    module.write_order(order)
    host.replies = []
    host.tasks = []
    delivered = deliver.handle(module, order, module.now_ms(), {}, None)
    expect("the silent job is not delivered", delivered, False)
    expect("the silent job gets its alert",
           len(host.sends) == 1 and "还没有任何回复" in host.sends[0]["text"], True)


def test_the_report_window_is_not_a_stuck_alert(module, deliver):
    """A thread that JUST ended is a report being written, not a stuck target.

    The live acceptance (2026-11-29) caught the timer firing the ⚠️ alert
    31 seconds after the target's thread ended - inside the window where
    the model was writing the report that landed 24 s later, and the alert
    begs for a `reach_close` that would kill it.  The patrol now holds its
    tongue while the target's thread lanes show recent activity, and
    alerts only once that window has passed.
    """
    fresh_state(module)
    bots = {
        "caller": bot_row("caller", "Bob - CEO", os.getcwd()),
        "target": bot_row("target", "Alice - CTO", "/tmp/somewhere-else"),
        "thread": bot_row("thread-grace", "Alice - CTO",
                          "/tmp/somewhere-else", threadOf="target"),
    }

    def world(thread_age_seconds):
        """A 40-min job, no replies, no running tasks, one thread lane."""
        path, root = write_host_db(bots, entries=[
            (1, "thread-grace", "agent", 1, {"text": "background work"},
             module.now_ms() - thread_age_seconds * 1000),
        ])
        real_db = module.DB_PATH
        try:
            host = FakeHost(module, bots)
            # FakeHost points DB_PATH at a nonexistent file (its own
            # dual-world fix); the thread lane must be readable, so the
            # temp database goes in AFTER the host is built.
            module.DB_PATH = path
            order = aged_job(module, job_id="job-grace")
            module.write_order(order)
            order["state"] = "pending"
            now = module.now_ms()
            delivered = deliver.handle(module, order, now, {}, None)
            sends = len(host.sends)
            stored = {o["id"]: o for o in module.read_orders()}["job-grace"]
            return delivered, sends, stored
        finally:
            module.DB_PATH = real_db
            shutil.rmtree(root, ignore_errors=True)

    delivered, sends, stored = world(30)
    expect("a thread that ended 30 s ago is not stuck", delivered, False)
    expect("no alert inside the report-writing window", sends, 0)
    expect("the alert stays armed", stored.get("stuckAlertAt"), None)
    expect("the job stays open", stored.get("state"), "pending")

    delivered, sends, stored = world(200)
    expect("the grace passed: the alert fires", (delivered, sends), (False, 1))
    expect("the alert is the stuck alert",
           stored.get("stuckAlertAt") is not None, True)


def test_a_late_marker_is_still_the_result(module, deliver):
    """T3/T4: the marker lands 55 minutes - or half a day - late.

    The marked report is the result whenever it arrives; the
    second-delivery window that used to drop it is gone.
    """
    fresh_state(module)
    bots = {
        "caller": bot_row("caller", "Bob - CEO", os.getcwd()),
        "target": bot_row("target", "Alice - CTO", "/tmp/somewhere-else"),
    }
    host = FakeHost(module, bots)
    order = aged_job(module, age_minutes=60)
    module.write_order(order)
    report = "结论：双仓交叉验证一致。\n[OUTREACH_DONE:%s]" % order["shortId"]
    host.replies = [
        {"kind": "agent", "seq": 100,
         "createdAt": order["createdAt"] + 60 * 1000, "data": {"text": "收到，开工。"}},
        # the marker lands 55 minutes after the ack
        {"kind": "agent", "seq": 200,
         "createdAt": order["createdAt"] + 56 * 60 * 1000,
         "data": {"text": report}},
    ]
    host.tasks = []
    delivered = deliver.handle(module, order, module.now_ms(), {}, None)
    expect("the late marker is delivered", delivered, True)
    expect("the ack was never delivered", order.get("deliveredSeq"), 200)
    expect("the delivery carries the report",
           "双仓交叉验证一致" in host.sends[-1]["text"], True)

    # T4: a marker that lands near the end of the chase TTL still lands.
    fresh_state(module)
    order = aged_job(module, job_id="job-late", age_minutes=23 * 60)
    module.write_order(order)
    host.replies = [{"kind": "agent", "seq": 300,
                     "createdAt": order["createdAt"] + 23 * 60 * 60 * 1000,
                     "data": {"text": report}}]
    host.tasks = []
    delivered = deliver.handle(module, order, module.now_ms(), {}, None)
    expect("a marker half a day late is still the result", delivered, True)


def test_the_incident_replays_self_healed(module, deliver):
    """The 865942ec shape: delivered with the wrong ack, the marker late.

    The old second-delivery window dropped the real report for good.  Now
    the marked reply past the wrong deliveredSeq is delivered, and the
    job's record points at the real report.
    """
    fresh_state(module)
    bots = {
        "caller": bot_row("caller", "Bob - CEO", os.getcwd()),
        "target": bot_row("target", "Alice - CTO", "/tmp/somewhere-else"),
    }
    host = FakeHost(module, bots)
    order = aged_job(module, age_minutes=90)
    wrong_ack = "已派发双仓后台线程执行，待回传实测证据后审阅签认。"
    report = "结论：全部通过。\n[OUTREACH_DONE:%s]" % order["shortId"]
    order["state"] = "delivered"
    order["deliveredSeq"] = 100
    order["deliveredAt"] = order["createdAt"] + 30 * 60 * 1000
    order["deliveredLen"] = len(wrong_ack)
    order["deliveredText"] = wrong_ack
    order["deliveries"] = 1
    module.write_order(order)
    host.replies = [
        {"kind": "agent", "seq": 100,
         "createdAt": order["createdAt"] + 60 * 1000,
         "data": {"text": wrong_ack}},
        # the real report lands 55 minutes after the wrong delivery
        {"kind": "agent", "seq": 25859,
         "createdAt": order["deliveredAt"] + 55 * 60 * 1000,
         "data": {"text": report}},
    ]
    host.tasks = []
    delivered = deliver.handle(module, order, module.now_ms(), {}, None)
    expect("the real report is delivered after the wrong ack was", delivered, True)
    expect("the job's record now points at the marker",
           order.get("deliveredSeq"), 25859)
    expect("this was the second delivery", order.get("deliveries"), 2)
    expect("the delivery is not the ack again",
           "全部通过" in host.sends[-1]["text"], True)


def test_reach_close_releases_the_lock(module, deliver):
    """The dispatcher's explicit close: the one human way out.

    A job the target will never finish must not hold the one-job lock.
    `reach_close` closes the CALLER's own job, releases the lock, and the
    timer skips it.  Another bot's hand does not fit this key.
    """
    fresh_state(module)
    bots = {
        "caller": bot_row("caller", "Bob - CEO", os.getcwd()),
        "other": bot_row("other", "Carol - CPO", "/tmp/elsewhere"),
        "target": bot_row("target", "Alice - CTO", "/tmp/somewhere-else"),
    }
    host = FakeHost(module, bots)
    order = aged_job(module, job_id="job-close")
    module.write_order(order)

    try:
        module.tool_reach_close({})
        missing_to = ""
    except module.ToolError as exc:
        missing_to = str(exc)
    expect("reach_close without to points at the botlist bot ID",
           "list_reach_targets" in missing_to and "bot ID" in missing_to, True)

    # Another bot cannot close Bob's job: the server runs in Bob's
    # directory here, so the close is refused only when the job is not
    # hers - a job by "other" cannot be named.
    try:
        module.tool_reach_close({"to": "Alice", "id": "not-mine"})
        expect("a job that is not the caller's cannot be closed", True, False)
    except module.ToolError:
        expect("a job that is not the caller's cannot be closed", True, True)

    out = module.tool_reach_close({"to": "Alice", "id": order["shortId"],
                                   "note": "对方挂了"})
    orders = {o["id"]: o for o in module.read_orders()}
    expect("the job is aborted", orders["job-close"].get("state"), "aborted")
    expect("the close is recorded", orders["job-close"].get("abortNote"), "对方挂了")
    expect("the close is answered", "已关单" in out, True)
    expect("an aborted job does not hold the lock",
           module.blocking_job("target", module.read_orders(), module.now_ms()), None)
    expect("an aborted job is not closed twice",
           "已经关过" in module.tool_reach_close({"to": "Alice", "id": "job-close"}),
           True)
    # And the timer skips an aborted job: even a marked reply in the lane
    # is not re-delivered after the dispatcher closed it.
    host.replies = [{"kind": "agent", "seq": 100,
                     "createdAt": module.now_ms() - 30 * 1000,
                     "data": {"text": "结论：完成。\n[OUTREACH_DONE:%s]"
                                       % order["shortId"]}}]
    closed = {o["id"]: o for o in module.read_orders()}["job-close"]
    delivered = deliver.handle(module, closed, module.now_ms(), {}, None)
    expect("a closed job is not delivered again", delivered, False)
    expect("a closed job gets no more mail", len(host.sends), 0)


def test_reach_close_without_an_id_closes_the_live_job(module):
    """No id: the one live job for that target is the one that closes."""
    fresh_state(module)
    bots = {
        "caller": bot_row("caller", "Bob - CEO", os.getcwd()),
        "target": bot_row("target", "Alice - CTO", "/tmp/somewhere-else"),
    }
    FakeHost(module, bots)
    order = aged_job(module, job_id="job-live")
    module.write_order(order)
    out = module.tool_reach_close({"to": "Alice"})
    orders = {o["id"]: o for o in module.read_orders()}
    expect("the live job is closed", orders["job-live"].get("state"), "aborted")
    expect("the answer says so", "已关单" in out, True)
    # And when there is nothing live, the tool says so instead of guessing.
    try:
        module.tool_reach_close({"to": "Alice"})
        expect("nothing live is refused", True, False)
    except module.ToolError as error:
        expect("nothing live is refused", "没有进行中的活" in str(error), True)


def test_the_brief_refusal_tells_the_caller(module):
    """T7: a brief the room's budget refused is not swallowed silently.

    The refusal used to be invisible: the job said delivered, the room
    never heard the conclusion, and nobody knew why.  Now the caller is
    told, with the budget's own refusal text.
    """
    fresh_state(module)
    bots = {
        "caller": bot_row("caller", "Bob - CEO", os.getcwd()),
        "target": bot_row("target", "Alice - CTO", "/tmp/elsewhere"),
        "group": group_bot("group", "群里的群", ["caller", "target"]),
    }
    host, path, root, real_db = brief_world(module, bots)
    try:
        for index in range(3):
            module.maybe_brief(brief_order(index))
        expect("three briefs went out", len(briefs_of(host)), 3)
        blocked = brief_order(3)
        expect("the fourth brief is refused", module.maybe_brief(blocked), False)
        expect("the fourth brief did not go out", len(briefs_of(host)), 3)
        notes = [send for send in host.sends if send.get("botId") == "caller"]
        expect("the caller is told", len(notes), 1)
        expect("the note says the brief did not go out",
               "没有发出去" in notes[0]["text"], True)
        expect("the note says why", "简报" in notes[0]["text"], True)
        expect("the note is one per job",
               notes[0]["clientNonce"], "outreach-brief-blocked-" + blocked["id"])
    finally:
        module.DB_PATH = real_db
        shutil.rmtree(root, ignore_errors=True)


def test_the_status_heals_a_mislabeled_job(module):
    """A job closed WITHOUT its marker is corrected by `reach_status`.

    The file left by the old rules says "delivered" with a
    25-character acknowledgement in it.  The marker reply - the only
    thing that ever closes a job - is looked for past that record, and
    the file is put right.
    """
    fresh_state(module)
    bots = {
        "caller": bot_row("caller", "Bob - CEO", os.getcwd()),
        "target": bot_row("target", "Alice - CTO", "/tmp/somewhere-else"),
    }
    host = FakeHost(module, bots)
    now = module.now_ms()
    old = now - 90 * 60 * 1000
    wrong_ack = "已派发后台线程执行。"
    report = "结论：全部通过。\n[OUTREACH_DONE:abcd1234]"
    module.write_order({
        "id": "job-wrong", "nonce": "n-wrong", "shortId": "abcd1234",
        "callerBotId": "caller", "callerBotName": "Bob - CEO",
        "targetBotId": "target", "targetBotName": "Alice - CTO",
        "title": "被误标的活", "sinceSeq": 50, "sinceAt": old,
        "createdAt": old, "state": "delivered", "deliveredSeq": 100,
        "deliveredText": wrong_ack, "deliveredLen": len(wrong_ack),
        "deliveries": 1,
    })
    host.replies = [
        {"kind": "agent", "seq": 100, "createdAt": old + 60 * 1000,
         "data": {"text": wrong_ack}},
        {"kind": "agent", "seq": 200, "createdAt": now,
         "data": {"text": report}},
    ]
    host.tasks = []
    out = module.tool_reach_status({"to": "Alice"})
    orders = {o["id"]: o for o in module.read_orders()}
    expect("the record now points at the marker",
           orders["job-wrong"].get("deliveredSeq"), 200)
    expect("the record now holds the report",
           "全部通过" in (orders["job-wrong"].get("deliveredText") or ""), True)
    expect("the correction is said out loud", "已纠正" in out, True)


def test_target_replies_reads_the_whole_lane(module):
    """T8: a busy target chat cannot hide the report any more.

    The history API answers only the LAST 60 entries of a chat; a marker
    pushed out of that window used to be invisible.  The transcript
    database has no window - and the fake history here returns only the
    last 60 entries, exactly like the real one, so the database read is
    the only way to see the marker.
    """
    fresh_state(module)
    bots = {
        "caller": bot_row("caller", "Bob - CEO", os.getcwd()),
        "target": bot_row("target", "Alice - CTO", "/tmp/somewhere-else"),
    }
    host = FakeHost(module, bots)
    now = module.now_ms()
    # The job is dispatched at now-60s.  The marker lands at now-50s (seq
    # 10), and 70 entries of chatter bury it: the API's 60-entry window
    # starts at seq 21.  The marker is inside the job's lifetime and
    # outside the API's window - the database is the only way to see it.
    rows = []
    for seq in range(1, 11):
        text = ("开工。" if seq < 10
                else "结论：全部通过。\n[OUTREACH_DONE:abcd1234]")
        rows.append((seq, "target", "agent", 1, {"text": text},
                     now - 60 * 1000 + seq * 1000))
    for seq in range(11, 81):
        rows.append((seq, "target", "agent", 1, {"text": "灌水 " * 12},
                     now - 60 * 1000 + seq * 1000))
    path, root = write_host_db(bots, entries=rows)
    real_db = module.DB_PATH
    module.DB_PATH = path
    try:
        # The fake host answers like the real one: only the LAST 60.
        host.replies = [{"kind": "agent", "seq": seq,
                         "createdAt": now - 60 * 1000 + seq * 1000,
                         "data": {"text": "灌水 " * 12}}
                        for seq in range(21, 81)]
        host.tasks = []
        replies = module.target_replies("target", 0)
        marked = [reply for reply in replies
                  if module.has_marker(reply[1].get("text") or "", "abcd1234")]
        expect("the database read sees past the 60-entry window",
               [reply[0] for reply in marked], [10])
        module.write_order({
            "id": "job-busy", "nonce": "n-busy", "shortId": "abcd1234",
            "callerBotId": "caller", "callerBotName": "Bob - CEO",
            "targetBotId": "target", "targetBotName": "Alice - CTO",
            "title": "一份被刷屏淹没的活", "sinceSeq": 0,
            "sinceAt": now - 60 * 1000,
            "createdAt": now - 60 * 1000, "state": "pending",
            "deliveredSeq": None, "deliveries": 0,
        })
        module.tool_reach_status({"to": "Alice"})
        orders = {o["id"]: o for o in module.read_orders()}
        expect("the marker past the window is the delivery",
               orders["job-busy"].get("deliveredSeq"), 10)
    finally:
        module.DB_PATH = real_db
        shutil.rmtree(root, ignore_errors=True)


def test_the_awaiting_close_patrol(module, deliver):
    """A delegated job's loop is watched: remind the DRI, then the group.

    After the result came back, the dispatcher owes the group one
    conclusion.  Fifteen minutes of silence gets a private reminder;
    thirty gets one line in the group itself.  A dispatcher who spoke in
    the group, or whose own threads are running (a second hop), is left
    alone.
    """
    bots = {
        "caller": bot_row("caller", "Bob - CEO", os.getcwd()),
        "target": bot_row("target", "Alice - CTO", "/tmp/elsewhere"),
        "group": group_bot("group", "群里的群", ["caller", "target"]),
    }
    now = module.now_ms()

    def world(entries=()):
        fresh_state(module)
        host, path, root, real_db = brief_world(module, bots, entries=entries)
        return host, path, root, real_db

    # 1. silent dispatcher: reminded in its own chat at +15 minutes.
    host, path, root, real_db = world()
    try:
        order = brief_order(selfDispatch=False, state="delivered",
                            deliveredSeq=100, deliveries=1,
                            deliveredAt=now - 16 * 60 * 1000,
                            createdAt=now - 60 * 60 * 1000)
        deliver.awaiting_close_pass(module, [order], module.now_ms())
        notes = [send for send in host.sends if send.get("botId") == "caller"]
        expect("the silent DRI is reminded", len(notes), 1)
        expect("the reminder is the reminder",
               notes[0]["clientNonce"], "outreach-close-" + order["id"])
        expect("the reminder says how to close it",
               "speak_in_group" in notes[0]["text"], True)
        expect("the reminder is marked on the job",
               bool(order.get("closeRemindedAt")), True)
        # No escalation yet: only thirty minutes earns one.
        expect("the group hears nothing at fifteen minutes",
               len(briefs_of(host)), 0)
    finally:
        module.DB_PATH = real_db
        shutil.rmtree(root, ignore_errors=True)

    # 2. still silent at +31 minutes: one line in the group, naming the DRI.
    host, path, root, real_db = world()
    try:
        order = brief_order(selfDispatch=False, state="delivered",
                            deliveredSeq=100, deliveries=1,
                            deliveredAt=now - 31 * 60 * 1000,
                            createdAt=now - 75 * 60 * 1000,
                            closeRemindedAt=now - 15 * 60 * 1000)
        deliver.awaiting_close_pass(module, [order], module.now_ms())
        lines = briefs_of(host)
        expect("the group is told once", len(lines), 1)
        expect("the escalation names the DRI", "Bob" in lines[0]["text"], True)
        expect("the escalation uses the [outreach] prefix",
               lines[0]["text"].startswith("[outreach] @"), True)
        expect("the escalation is neutral transport wording",
               any(word in lines[0]["text"]
                   for word in ("DRI", "汇报", "老板", "负责人", "拍板")),
               False)
        expect("the escalation asks for the conclusion",
               "源群尚未收到回群消息" in lines[0]["text"], True)
        expect("the escalation is marked on the job",
               bool(order.get("closeEscalatedAt")), True)
        deliver.awaiting_close_pass(module, [order], module.now_ms() + 20 * 1000)
        expect("the escalation fires once", len(briefs_of(host)), 1)
    finally:
        module.DB_PATH = real_db
        shutil.rmtree(root, ignore_errors=True)

    # 3. a dispatcher who spoke in the group is left alone.
    entries = [(1, "group", "agent", 1, {"author": "caller", "text": "结论是好的。"},
                now - 20 * 60 * 1000)]
    host, path, root, real_db = world(entries=entries)
    try:
        order = brief_order(selfDispatch=False, state="delivered",
                            deliveredSeq=100, deliveries=1,
                            deliveredAt=now - 31 * 60 * 1000,
                            createdAt=now - 75 * 60 * 1000)
        deliver.awaiting_close_pass(module, [order], module.now_ms())
        expect("a dispatcher who reported is not nagged", len(host.sends), 0)
    finally:
        module.DB_PATH = real_db
        shutil.rmtree(root, ignore_errors=True)

    # 4. a dispatcher with a second hop in flight is left alone.
    host, path, root, real_db = world()
    try:
        order = brief_order(selfDispatch=False, state="delivered",
                            deliveredSeq=100, deliveries=1,
                            deliveredAt=now - 31 * 60 * 1000,
                            createdAt=now - 75 * 60 * 1000)
        host.tasks_by_bot["caller"] = [{"status": "running"}]
        deliver.awaiting_close_pass(module, [order], module.now_ms())
        expect("a dispatcher mid-verification is not nagged", len(host.sends), 0)
    finally:
        module.DB_PATH = real_db
        shutil.rmtree(root, ignore_errors=True)


def test_the_work_order_names_the_job_in_the_task(module):
    """The work order tells the target to carry the job id on its task.

    `[JOB:<id>]` at the front of the task title is what makes the task
    findable from the job (and the progress visible in the group) - and it
    is explicitly NOT part of the closing, which stays the marker's.
    """
    payload = module.build_payload("Bob - CEO", "写个结论",
                                   GOAL, CONTEXT, ACCEPTANCE, "",
                                   short_id="abcd1234")
    expect("the work order asks for [JOB:<id>] on the task title",
           "[JOB:abcd1234]" in payload, True)
    expect("the work order says the hint is not the closing",
           "不影响交活" in payload, True)
    expect("the work order says a missing marker means no return",
           "永远不会被回流" in payload, True)
    expect("the work order says a late marker still counts",
           "多晚都算数" in payload, True)


def test_dispatcher_spoke_in_group(module):
    """The speech check reads the group's lane, and fails open.

    A dispatcher's own agent speech since the window is evidence the loop
    is being closed; the system's own trigger lines are USER entries and
    cannot pass for it.  An unreadable transcript counts as spoken - a
    reminder that never fires is quieter than one that nags.
    """
    bots = {
        "caller": bot_row("caller", "Bob - CEO", os.getcwd()),
        "group": group_bot("group", "群里的群", ["caller"]),
    }
    now = module.now_ms()
    order = brief_order(selfDispatch=False, originGroupId="group",
                        callerBotId="caller")
    entries = [
        # the system's own trigger line: a USER entry, not the dispatcher's voice
        (1, "group", "user", 1, {"text": "【Bob - CEO 转达】 @Bob 活干完了"},
         now - 10 * 60 * 1000),
        # the dispatcher's own "(pass)" turn-closer: it says nothing
        (2, "group", "agent", 1, {"author": "caller", "text": "(pass)"},
         now - 9 * 60 * 1000),
    ]
    host, path, root, real_db = brief_world(module, bots, entries=entries)
    try:
        expect("a system line is not the dispatcher's voice",
               module.dispatcher_spoke_in_group(order, now - 60 * 60 * 1000), False)
        entries_after = list(entries) + [
            (3, "group", "agent", 1, {"author": "caller", "text": "结论是好的。"},
             now - 5 * 60 * 1000)]
        path2, root2 = write_host_db(bots, entries=entries_after)
        module.DB_PATH = path2
        expect("the dispatcher's own speech is seen",
               module.dispatcher_spoke_in_group(order, now - 60 * 60 * 1000), True)
        expect("speech before the window is not seen",
               module.dispatcher_spoke_in_group(order, now - 4 * 60 * 1000), False)
        # An unreadable transcript counts as spoken: the patrol fails open,
        # because a reminder that never fires is quieter than one that
        # nags a dispatcher who already reported.
        module.DB_PATH = os.path.join(tempfile.gettempdir(),
                                      "no-such-lane-%d.db" % os.getpid())
        expect("an unreadable transcript counts as spoken",
               module.dispatcher_spoke_in_group(order, 0), True)
    finally:
        module.DB_PATH = real_db
        shutil.rmtree(root, ignore_errors=True)
        shutil.rmtree(root2, ignore_errors=True)




def test_transport_layer_decoupling(module):
    """Generic body by default, strict three-part work orders opt-in, and
    neutral configurable wording for the return-to-group templates."""
    bots = {
        "caller": bot_row("caller", "Bob - CEO", os.getcwd()),
        "target": bot_row("target", "Alice - CTO", "/tmp/somewhere-else"),
        "group": group_bot("group", "群里的群", ["caller", "target"]),
    }

    # --- default: generic body accepted, no three-part structure required
    fresh_state(module)
    host = FakeHost(module, bots)
    body_text = "这是一段通用的工作说明，只写要做的事情，不需要三段结构。"
    first_out = module.tool_reach({"to": "Alice", "title": "通用任务", "body": body_text})
    expect("generic body is accepted by default", len(host.sends), 1)
    expect("the dispatch answer passes the target bot ID to reach_status",
           "reach_status(to=\"target\")" in first_out, True)
    expect("the dispatch answer does not pass the target name to reach_status",
           "reach_status(to=\"Alice - CTO\")" in first_out, False)
    payload = host.sends[-1]["text"]
    expect("the generic body is in the payload", body_text in payload, True)
    expect("the generic payload has no three-part headings",
           "目标：" in payload, False)
    expect("the payload wording is transport-level",
           "负责人在群里" in payload, False)
    expect("the payload is a work order", "转给你的工作单" in payload, True)
    orders = module.read_orders()
    expect("one job is filed for a generic body", len(orders), 1)
    if orders:
        short = orders[0].get("shortId") or ""
        expect("shortId is 8 hex",
               len(short) == 8 and all(ch in "0123456789abcdef" for ch in short),
               True)
        expected = module.workorder.work_order_id(
            "target", "Bob - CEO", "通用任务", "", "", "", body=body_text)
        expect("the generic job id is the raw body digest",
               orders[0].get("id"), expected[:24])

    again = module.tool_reach({"to": "Alice", "title": "通用任务",
                               "body": body_text})
    expect("the same generic body twice is one job",
           len(module.read_orders()), 1)
    expect("the same generic body does not go out twice", len(host.sends), 1)
    expect("the second generic call says already dispatched",
           "已经派过了" in again, True)

    order = module.read_orders()[0]
    order["state"] = "delivered"
    module.write_order(order)
    module.tool_reach({"to": "Alice", "title": "通用任务",
                       "body": body_text + " 再补一句。"})
    orders = module.read_orders()
    expect("a different body is another job", len(orders), 2)
    expect("two generic bodies have different job ids",
           len(orders) == 2 and orders[0]["id"] != orders[1]["id"], True)

    # The raw body is hashed, not the cut text: two bodies differing only
    # past the cut render the same but remain two jobs.
    common = "甲" * (module.WORK_ORDER_MAX_FIELD + 100)
    long_a = common + "乙"
    long_b = common + "丙"
    expect("generic bodies render the same past the cut",
           module.workorder.compose_generic_body(long_a),
           module.workorder.compose_generic_body(long_b))
    expect("generic job ids cover the raw body",
           module.workorder.work_order_id("target", "Bob - CEO", "T", "", "", "",
                                          body=long_a) ==
           module.workorder.work_order_id("target", "Bob - CEO", "T", "", "", "",
                                          body=long_b), False)

    # default self-dispatch accepts generic body too
    fresh_state(module)
    host = FakeHost(module, bots)
    module.tool_reach_self({"title": "自派通用",
                            "body": "这是一段自派的通用正文内容，不需要三段。"})
    expect("self-dispatch accepts a generic body", len(host.sends), 1)
    expect("self-dispatch payload has the generic body",
           "自派的通用正文内容" in host.sends[-1]["text"], True)

    # --- default: legacy parts accepted as-is (no length gates)
    fresh_state(module)
    host = FakeHost(module, bots)
    module.tool_reach({"to": "Alice", "title": "旧三段",
                       "goal": "x", "context": "y", "acceptance": "z"})
    expect("legacy parts are accepted by default without length gates",
           len(host.sends), 1)
    legacy_payload = host.sends[-1]["text"]
    expect("legacy default renders the three sections",
           all(section in legacy_payload
               for section in ("目标：", "背景与约束：", "完成标准：")), True)

    # --- empty work order refused in default mode
    fresh_state(module)
    host = FakeHost(module, bots)
    empty_error = ""
    try:
        module.tool_reach({"to": "Alice", "title": "空"})
    except module.ToolError as error:
        empty_error = str(error)
    expect("an empty work order is refused", empty_error != "", True)
    expect("the empty refusal mentions body", "body" in empty_error, True)
    expect("an empty work order sends nothing", len(host.sends), 0)

    # --- strict_workorder on globally
    fresh_state(module)
    write_policy(module, {"version": 1,
                          "defaults": {"strict_workorder": True},
                          "groups": {}})
    host = FakeHost(module, bots)
    strict_error = ""
    try:
        module.tool_reach({"to": "Alice", "title": "坏结构",
                           "body": "这是通用正文，但严格模式要求三段结构。"})
    except module.ToolError as error:
        strict_error = str(error)
    expect("strict mode rejects a generic body alone", strict_error != "", True)
    expect("the strict refusal names the policy key",
           "strict_workorder" in strict_error, True)
    expect("strict refusal sends nothing", len(host.sends), 0)
    module.tool_reach({"to": "Alice", "title": "好结构",
                       "goal": GOAL, "context": CONTEXT,
                       "acceptance": ACCEPTANCE})
    expect("strict mode accepts a full three-part work order",
           len(host.sends), 1)

    # --- policy layering: defaults -> per-group override
    fresh_state(module)
    write_policy(module, {
        "version": 1,
        "defaults": {
            "strict_workorder": True,
            "brief_template": "[outreach] @{handle} DEFAULT {name}",
            "closing_hint_template": "HINT {group} {name} {target} :: {mechanism}",
            "closing_nudge_template": "[outreach] @{handle} NUDGE {name} {elapsed_min} {target}",
        },
        "groups": {
            "group": {
                "strict_workorder": False,
                "brief_template": "[outreach] @{handle} GROUP {name}",
            }
        },
    })
    global_policy = module.group_policy("", "")
    expect("policy defaults apply globally",
           global_policy.get("strict_workorder"), True)
    expect("policy default brief template",
           global_policy.get("brief_template"),
           "[outreach] @{handle} DEFAULT {name}")
    grouped = module.group_policy("group", "群里的群")
    expect("group entry overrides defaults",
           grouped.get("strict_workorder"), False)
    expect("group brief template override",
           grouped.get("brief_template"),
           "[outreach] @{handle} GROUP {name}")
    expect("group inherits the default closing hint",
           grouped.get("closing_hint_template"),
           "HINT {group} {name} {target} :: {mechanism}")
    expect("group inherits the default closing nudge",
           grouped.get("closing_nudge_template"),
           "[outreach] @{handle} NUDGE {name} {elapsed_min} {target}")

    order = brief_order(selfDispatch=False, deliveredSeq=None, deliveries=0)
    note = module.dri_closing_note(order)
    expect("closing hint uses the policy template",
           note.startswith("HINT 群里的群 Bob - CEO Alice - CTO :: "), True)
    expect("closing hint still carries the mechanism",
           "speak_in_group" in note, True)

    # --- brief_template placeholders and fallback
    custom = module.workorder.compose_brief_line(
        "Alice", "abcd1234", title="标题",
        template="[outreach] {handle}|{name}|{task_id}|{title}")
    expect("brief template placeholders are substituted",
           custom, "[outreach] Alice|abcd1234|abcd1234|标题")
    broken = module.workorder.compose_brief_line(
        "Alice", "abcd1234", template="[outreach] {missing}")
    expect("a broken brief template falls back to the default",
           broken.startswith("[outreach] @Alice 后台任务"), True)
    broken_attr = module.workorder.compose_brief_line(
        "Alice", "abcd1234", template="[outreach] {handle.nonexistent}")
    expect("a template with an attribute placeholder falls back too",
           broken_attr.startswith("[outreach] @Alice 后台任务"), True)
    default_brief = module.workorder.compose_brief_line("Alice", "abcd1234")
    expect("the default brief has no role or reporting style",
           any(word in default_brief
               for word in ("DRI", "汇报", "老板", "负责人", "拍板")), False)
    default_nudge = module.workorder.DEFAULT_CLOSING_NUDGE_TEMPLATE.format(
        handle="Bob", name="x", title="x", group="g", elapsed_min=1,
        target="Bob")
    expect("the default nudge has no role or reporting style",
           any(word in default_nudge
               for word in ("DRI", "汇报", "老板", "负责人", "拍板")), False)
    expect("the default nudge carries the [outreach] prefix",
           default_nudge.startswith("[outreach] @Bob"), True)
    expect("the default nudge includes the required message argument",
           "message=" in default_nudge, True)

    # --- maybe_brief uses the policy brief_template
    fresh_state(module)
    write_policy(module, {
        "version": 1,
        "groups": {"group": {
            "brief_template": "[outreach] @{handle} CUSTOM {title} ({task_id})",
        }},
    })
    host, path, root, real_db = brief_world(module, bots)
    try:
        custom_order = brief_order()
        expect("custom brief template posts", module.maybe_brief(custom_order), True)
        lines = briefs_of(host)
        expect("custom brief uses the policy wording",
               len(lines) == 1 and "CUSTOM 写个结论" in lines[0]["text"], True)
        expect("custom brief keeps the [outreach] prefix",
               len(lines) == 1 and lines[0]["text"].startswith("[outreach] @"), True)
    finally:
        module.DB_PATH = real_db
        shutil.rmtree(root, ignore_errors=True)

    # --- escalate_close uses the policy closing_nudge_template
    fresh_state(module)
    write_policy(module, {
        "version": 1,
        "groups": {"group": {
            "closing_nudge_template":
                "[outreach] @{handle} NUDGE {name} {elapsed_min} {target}",
        }},
    })
    now = module.now_ms()
    host, path, root, real_db = brief_world(module, bots)
    try:
        nudge_order = brief_order(
            selfDispatch=False, state="delivered", deliveredSeq=100,
            deliveries=1, deliveredAt=now - 31 * 60 * 1000,
            createdAt=now - 75 * 60 * 1000)
        expect("custom nudge template posts",
               module.escalate_close(nudge_order, now=now), True)
        lines = briefs_of(host)
        expect("custom nudge uses the policy wording",
               len(lines) == 1 and "NUDGE 写个结论 31 Bob - CEO" in lines[0]["text"],
               True)
        expect("custom nudge keeps the [outreach] prefix",
               len(lines) == 1 and lines[0]["text"].startswith("[outreach] @"), True)
    finally:
        module.DB_PATH = real_db
        shutil.rmtree(root, ignore_errors=True)

    # --- legacy policy file shape (no defaults block) still works
    fresh_state(module)
    write_policy(module, {"version": 1,
                          "groups": {"group": {"brief_quota_without_boss": 1}}})
    legacy_policy = module.group_policy("group", "群里的群")
    expect("legacy policy shape still works",
           legacy_policy.get("brief_quota_without_boss"), 1)
    expect("legacy policy defaults strict_workorder off",
           legacy_policy.get("strict_workorder"), False)
    expect("legacy policy fills neutral brief template",
           legacy_policy.get("brief_template"),
           module.workorder.DEFAULT_BRIEF_TEMPLATE)


# --- preflight and environment -----------------------------------------------


def make_preflight_db(path, bots):
    """A temp database with the tables preflight checks and the given bots."""
    db = sqlite3.connect(path)
    try:
        db.execute("create table bots(id text primary key, deleted integer, config text)")
        db.execute("create table entries(seq integer primary key, bot_id text, "
                   "kind text, turn integer, created_at integer, data text)")
        db.execute("create table kv(k text primary key, v text)")
        for bot_id, deleted, config in bots:
            db.execute("insert into bots(id, deleted, config) values (?,?,?)",
                       (bot_id, deleted, json.dumps(config, ensure_ascii=False)))
        db.commit()
    finally:
        db.close()


def test_preflight(module):
    root = tempfile.mkdtemp(prefix="outreach-preflight-")
    try:
        db_path = os.path.join(root, "codync.db")
        token_path = os.path.join(root, "token")
        with open(token_path, "w", encoding="utf-8", newline="\n") as handle:
            handle.write("secret-token-value\n")
        make_preflight_db(db_path, [
            ("thread-1", 0, {"name": "Thread", "threadOf": "bot-1"}),
            ("groupchat-g.bot-1", 0, {"name": "Alice - CTO", "threadOf": "bot-1"}),
            ("groupchat-nothread", 0, {"name": "Mirror"}),
            ("lane-thread", 0, {"name": "Lane", "threadOf": "bot-1"}),
            ("deleted-1", 1, {"name": "Deleted"}),
            ("group-1", 0, {"name": "Group", "kind": "group"}),
            ("hidden-1", 0, {"name": "Hidden", "hidden": True}),
            ("bot-1", 0, {"name": "Alice - CTO"}),
            ("bot-2", 0, {"name": "Bob - CEO"}),
        ])
        calls = []

        def ok_api(method, body, timeout=30):
            calls.append((method, body))
            if method == "history":
                return {"entries": []}
            if method == "chatCall":
                return {"tasks": []}
            return {}

        ok, lines = module.preflight(db_path=db_path, token_path=token_path,
                                     api_func=ok_api)
        text = "\n".join(lines)
        expect("preflight passes on a healthy host", ok, True)
        expect("preflight reports the token", "[ok] token:" in text, True)
        expect("preflight reports the db", "[ok] db:" in text, True)
        expect("preflight reports the first usable bot", "[ok] bot: bot-1" in text, True)
        expect("preflight reports the api", "[ok] api:" in text, True)
        expect("preflight reports work_status", "[ok] work_status:" in text, True)
        expect("preflight never prints the token contents",
               "secret-token-value" in text, False)
        expect("preflight calls history then chatCall work_status",
               calls, [("history", {"botId": "bot-1", "limit": 1}),
                       ("chatCall", {"botId": "bot-1", "name": "work_status"})])

        ok, lines = module.preflight(
            db_path=db_path, token_path=os.path.join(root, "missing-token"),
            api_func=ok_api)
        text = "\n".join(lines)
        expect("preflight fails on a missing token", ok, False)
        expect("preflight says the token is missing", "[FAIL] token:" in text, True)
        expect("preflight skips the api without a token",
               "api/work_status: not checked" in text, True)

        missing_table = os.path.join(root, "missing-table.db")
        db = sqlite3.connect(missing_table)
        try:
            db.execute("create table bots(id text, deleted integer, config text)")
            db.commit()
        finally:
            db.close()
        ok, lines = module.preflight(db_path=missing_table, token_path=token_path,
                                     api_func=ok_api)
        expect("preflight fails on a missing table", ok, False)
        expect("preflight says the db is missing a table",
               "[FAIL] db:" in "\n".join(lines), True)

        missing_column = os.path.join(root, "missing-column.db")
        make_preflight_db(missing_column, [("bot-1", 0, {"name": "Alice"})])
        db = sqlite3.connect(missing_column)
        try:
            db.execute("drop table entries")
            db.execute("create table entries(seq integer primary key, bot_id text, "
                       "kind text, turn integer, data text)")
            db.commit()
        finally:
            db.close()
        ok, lines = module.preflight(db_path=missing_column, token_path=token_path,
                                     api_func=ok_api)
        expect("preflight fails on a missing column", ok, False)
        expect("preflight names the missing column",
               "created_at" in "\n".join(lines), True)

        def history_fails(method, body, timeout=30):
            if method == "history":
                raise module.ToolError("boom history")
            return {"tasks": None}

        ok, lines = module.preflight(db_path=db_path, token_path=token_path,
                                     api_func=history_fails)
        text = "\n".join(lines)
        expect("preflight fails when the api raises", ok, False)
        expect("preflight reports the history failure", "[FAIL] api:" in text, True)
        expect("preflight still checks work_status after history fails",
               "[ok] work_status:" in text, True)

        def status_fails(method, body, timeout=30):
            if method == "chatCall":
                raise module.ToolError("boom status")
            return {"entries": []}

        ok, lines = module.preflight(db_path=db_path, token_path=token_path,
                                     api_func=status_fails)
        text = "\n".join(lines)
        expect("preflight fails when chatCall raises", ok, False)
        expect("preflight reports the work_status failure",
               "[FAIL] work_status:" in text and "boom status" in text, True)

        no_bot_db = os.path.join(root, "no-bot.db")
        make_preflight_db(no_bot_db, [
            ("thread-1", 0, {"name": "Thread"}),
            ("group-1", 0, {"name": "Group", "kind": "group"}),
            ("deleted-1", 1, {"name": "Deleted"}),
            ("hidden-1", 0, {"name": "Hidden", "hidden": True}),
        ])
        never_called = []

        def should_not_call(method, body, timeout=30):
            never_called.append(method)
            return {}

        ok, lines = module.preflight(db_path=no_bot_db, token_path=token_path,
                                     api_func=should_not_call)
        text = "\n".join(lines)
        expect("preflight fails when there is no usable bot", ok, False)
        expect("preflight reports no usable bot", "[FAIL] bot:" in text, True)
        expect("preflight skips the api without a usable bot",
               never_called, [])

        bad_token_path = os.path.join(root, "token-bad")
        with open(bad_token_path, "wb") as handle:
            handle.write(b"\xff\xfe\x00not-utf8")
        ok, lines = module.preflight(db_path=db_path,
                                     token_path=bad_token_path,
                                     api_func=ok_api)
        text = "\n".join(lines)
        expect("preflight fails on a non-UTF-8 token", ok, False)
        expect("preflight reports a non-UTF-8 token as a failed token check",
               "[FAIL] token:" in text, True)
        expect("preflight emits no traceback for a non-UTF-8 token",
               "Traceback" in text, False)
    finally:
        shutil.rmtree(root, ignore_errors=True)


def test_mirror_lanes_are_not_bots(module):
    fresh = load(module.__file__, "outreach_mirror_lanes_test")
    bots = {
        "bot-a": bot_row("bot-a", "Alice - CTO", "/tmp/alice"),
        "groupchat-1111.bot-a": bot_row(
            "groupchat-1111.bot-a", "Alice - CTO", "/tmp/alice", threadOf="bot-a"),
        "groupchat-2222.bot-a": bot_row(
            "groupchat-2222.bot-a", "Alice - CTO", "/tmp/alice", threadOf="bot-a"),
        "lane-threadof": bot_row(
            "lane-threadof", "Alice - CTO", "/tmp/alice", threadOf="bot-a"),
        "groupchat-3333.odd": bot_row(
            "groupchat-3333.odd", "Odd", "/tmp/odd"),
    }
    path, root = write_host_db(bots)
    try:
        fresh.DB_PATH = path
        rows = fresh.roster()
        expect("roster drops per-group mirror lanes", sorted(rows), ["bot-a"])
        expect("resolve_bot by name finds the canonical bot",
               fresh.resolve_bot("Alice - CTO")["id"], "bot-a")
        expect("resolve_bot by bot ID finds the canonical bot",
               fresh.resolve_bot("bot-a")["id"], "bot-a")
        listing = fresh.tool_list_reach_targets({})
        expect("botlist shows the canonical bot ID", "bot-a" in listing, True)
        expect("botlist hides groupchat mirror IDs", "groupchat-" in listing, False)
        expect("botlist tells callers to pass the bot ID",
               "bot ID" in listing and "不要填名字" in listing, True)
    finally:
        shutil.rmtree(root, ignore_errors=True)

    dup = {
        "bot-a": bot_row("bot-a", "Alice - CTO", "/tmp/alice"),
        "bot-b": bot_row("bot-b", "Alice - CTO", "/tmp/alice-two"),
        "groupchat-1111.bot-a": bot_row(
            "groupchat-1111.bot-a", "Alice - CTO", "/tmp/alice", threadOf="bot-a"),
    }
    path, root = write_host_db(dup)
    try:
        fresh.DB_PATH = path
        error = None
        try:
            fresh.resolve_bot("Alice - CTO")
        except fresh.ToolError as exc:
            error = str(exc)
        expect("ambiguous name error lists candidate bot IDs",
               error is not None and "bot-a" in error and "bot-b" in error, True)
        expect("ambiguous name error points at list_reach_targets",
               error is not None and "list_reach_targets" in error, True)
        error = None
        try:
            fresh.resolve_bot("Nobody")
        except fresh.ToolError as exc:
            error = str(exc)
        expect("no-match error points at list_reach_targets and bot IDs",
               error is not None and "list_reach_targets" in error
               and "bot IDs" in error, True)
    finally:
        shutil.rmtree(root, ignore_errors=True)


def test_environment_overrides(module):
    old = os.environ.get("CODYNC_HOME")
    try:
        target = os.path.join(tempfile.gettempdir(), "outreach-home-override")
        os.environ["CODYNC_HOME"] = target
        expect("CODYNC_HOME overrides the Codync directory",
               module.codync_home(), target)
    finally:
        if old is None:
            os.environ.pop("CODYNC_HOME", None)
        else:
            os.environ["CODYNC_HOME"] = old

    # CODYNC_PORT defaults to 19222, accepts 1..65535, and gives a clear
    # SystemExit (never a traceback) on a bad value.
    old_port = os.environ.get("CODYNC_PORT")
    try:
        os.environ.pop("CODYNC_PORT", None)
        expect("CODYNC_PORT defaults to 19222", module.env_port(), 19222)
        os.environ["CODYNC_PORT"] = "12345"
        expect("CODYNC_PORT reads an explicit port", module.env_port(), 12345)
        for bad in ("abc", "0", "70000", "1.5"):
            os.environ["CODYNC_PORT"] = bad
            message = ""
            try:
                module.env_port()
            except SystemExit as error:
                message = str(error)
            expect("CODYNC_PORT rejects %r with a clear message" % bad,
                   "CODYNC_PORT" in message and "65535" in message, True)
    finally:
        if old_port is None:
            os.environ.pop("CODYNC_PORT", None)
        else:
            os.environ["CODYNC_PORT"] = old_port

    # The standalone instruction writer validates CODYNC_PORT the same way.
    ins_path = os.path.join(os.path.dirname(HERE), "tools",
                            "codync-set-instructions.py")
    if not os.path.isfile(ins_path):
        ins_path = os.path.join(os.path.dirname(module.__file__), "tools",
                                "codync-set-instructions.py")
    spec = importlib.util.spec_from_file_location("codync_set_instructions",
                                                  ins_path)
    ins = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(ins)
    old_port = os.environ.get("CODYNC_PORT")
    try:
        os.environ.pop("CODYNC_PORT", None)
        expect("set-instructions defaults CODYNC_PORT to 19222",
               ins.env_port(), 19222)
        os.environ["CODYNC_PORT"] = "23456"
        expect("set-instructions reads CODYNC_PORT", ins.env_port(), 23456)
        for bad in ("abc", "0", "70000"):
            os.environ["CODYNC_PORT"] = bad
            message = ""
            try:
                ins.env_port()
            except SystemExit as error:
                message = str(error)
            except Exception as error:
                message = "unexpected: %s" % error
            expect("set-instructions rejects %r with a clear message" % bad,
                   "CODYNC_PORT" in message and "65535" in message, True)
    finally:
        if old_port is None:
            os.environ.pop("CODYNC_PORT", None)
        else:
            os.environ["CODYNC_PORT"] = old_port


def test_review_clamps_and_fallbacks(module):
    """Review fixes: clamp after prefixing, and broken template fallback."""
    bots = {
        "caller": bot_row("caller", "Bob - CEO", os.getcwd()),
        "target": bot_row("target", "Alice - CTO", "/tmp/somewhere-else"),
        "group": group_bot("group", "群里的群", ["caller", "target"]),
    }

    # maybe_brief: a custom template without the prefix and near the cap must
    # still fit BRIEF_MAX_CHARS after the [outreach] prefix is prepended.
    fresh_state(module)
    write_policy(module, {"version": 1, "groups": {"group": {
        "brief_template": "@{handle} " + "x" * 160,
    }}})
    host, path, root, real_db = brief_world(module, bots)
    try:
        expect("an unprefixed long brief still posts",
               module.maybe_brief(brief_order()), True)
        lines = briefs_of(host)
        text = lines[0]["text"] if lines else ""
        expect("a prefixed brief is clamped to BRIEF_MAX_CHARS",
               len(lines) == 1 and
               len(text) <= module.workorder.BRIEF_MAX_CHARS, True)
        expect("a clamped brief keeps its prefix and target mention",
               text.startswith("[outreach] @Alice"), True)
    finally:
        module.DB_PATH = real_db
        shutil.rmtree(root, ignore_errors=True)

    # dri_closing_note: broken attribute placeholder falls back to default.
    fresh_state(module)
    write_policy(module, {"version": 1, "groups": {"group": {
        "closing_hint_template": "HINT {group.nonexistent} {mechanism}",
    }}})
    hint_order = brief_order(selfDispatch=False, deliveredSeq=None,
                             deliveries=0)
    note = module.dri_closing_note(hint_order)
    expect("a broken closing hint template falls back to the default",
           "【outreach 回群提示】" in note and "Traceback" not in note, True)

    # escalate_close: broken attribute placeholder falls back to the default,
    # which carries the required message= argument.
    fresh_state(module)
    write_policy(module, {"version": 1, "groups": {"group": {
        "closing_nudge_template": "[outreach] @{handle} {group.nonexistent}",
    }}})
    now = module.now_ms()
    host, path, root, real_db = brief_world(module, bots)
    try:
        order = brief_order(
            selfDispatch=False, state="delivered", deliveredSeq=100,
            deliveries=1, deliveredAt=now - 31 * 60 * 1000,
            createdAt=now - 75 * 60 * 1000)
        expect("a broken nudge template still posts",
               module.escalate_close(order, now=now), True)
        lines = briefs_of(host)
        text = lines[0]["text"] if lines else ""
        expect("a broken nudge template falls back to default with message=",
               "speak_in_group" in text and "message=" in text, True)
    finally:
        module.DB_PATH = real_db
        shutil.rmtree(root, ignore_errors=True)

    # escalate_close: an oversized custom template is clamped after prefixing.
    fresh_state(module)
    write_policy(module, {"version": 1, "groups": {"group": {
        "closing_nudge_template": "@{handle} " + "y" * 200,
    }}})
    now = module.now_ms()
    host, path, root, real_db = brief_world(module, bots)
    try:
        order = brief_order(
            selfDispatch=False, state="delivered", deliveredSeq=100,
            deliveries=1, deliveredAt=now - 31 * 60 * 1000,
            createdAt=now - 75 * 60 * 1000)
        expect("an unprefixed long nudge still posts",
               module.escalate_close(order, now=now), True)
        lines = briefs_of(host)
        text = lines[0]["text"] if lines else ""
        expect("a prefixed nudge is clamped to BRIEF_MAX_CHARS",
               len(lines) == 1 and
               len(text) <= module.workorder.BRIEF_MAX_CHARS, True)
        expect("a clamped nudge keeps its prefix and target mention",
               text.startswith("[outreach] @Bob"), True)
    finally:
        module.DB_PATH = real_db
        shutil.rmtree(root, ignore_errors=True)


def test_per_group_strict_dispatch(module):
    """Per-group strict_workorder overrides the global default on dispatch."""
    bots = {
        "caller": bot_row("caller", "Bob - CEO", os.getcwd()),
        "target": bot_row("target", "Alice - CTO", "/tmp/somewhere-else"),
        "group": group_bot("group", "群里的群", ["caller", "target"]),
    }

    def run(policy):
        fresh_state(module)
        write_policy(module, policy)
        host = FakeHost(module, bots)
        path, root = write_host_db(
            bots, entries=[tool_row(10, "group", "codync_outreach_reach")])
        real_db = module.DB_PATH
        module.DB_PATH = path
        error = ""
        try:
            try:
                module.tool_reach({"to": "Alice", "title": "通用任务",
                                   "body": "这是严格模式检查用的通用正文。"})
            except module.ToolError as exc:
                error = str(exc)
            sends = list(host.sends)
            orders = module.read_orders()
        finally:
            module.DB_PATH = real_db
            shutil.rmtree(root, ignore_errors=True)
        return error, sends, orders

    error, sends, orders = run({
        "version": 1,
        "defaults": {"strict_workorder": False},
        "groups": {"group": {"strict_workorder": True}},
    })
    expect("a strict group rejects a generic body on direct dispatch",
           "strict_workorder" in error, True)
    expect("a strict group sends nothing", sends, [])
    expect("a strict group files no job", orders, [])

    error, sends, orders = run({
        "version": 1,
        "defaults": {"strict_workorder": True},
        "groups": {"group": {"strict_workorder": False}},
    })
    expect("a group override disables strict_workorder for dispatch",
           error, "")
    expect("a non-strict group dispatches a generic body", len(sends), 1)
    expect("a non-strict group files the job with its origin",
           bool(orders) and orders[0].get("originGroupId"), "group")


def test_short_id_guard(module):
    """No job is sent or recorded unless its shortId is a valid 8-hex id."""
    bots = {
        "caller": bot_row("caller", "Bob - CEO", os.getcwd()),
        "target": bot_row("target", "Alice - CTO", "/tmp/somewhere-else"),
    }
    real_work_order_id = module.work_order_id
    for bad in ("", "not-an-id", "zzzzzzzz"):
        fresh_state(module)
        host = FakeHost(module, bots)
        error = ""
        try:
            module.work_order_id = lambda *args, _bad=bad, **kwargs: _bad
            try:
                module.tool_reach({"to": "Alice", "title": "任务",
                                   "body": "用于检查 shortId 守卫的正文。"})
            except module.ToolError as exc:
                error = str(exc)
        finally:
            module.work_order_id = real_work_order_id
        expect("dispatch refuses invalid shortId %r" % bad, error != "", True)
        expect("no send occurs without a valid shortId %r" % bad,
               host.sends, [])
        expect("no job is filed without a valid shortId %r" % bad,
               module.read_orders(), [])


def test_preflight_cli(module):
    """The --preflight CLI path exits nonzero with a FAIL line, no traceback."""
    root = tempfile.mkdtemp(prefix="outreach-preflight-cli-")
    try:
        env = dict(os.environ)
        env["CODYNC_HOME"] = root
        proc = subprocess.run(
            [sys.executable, module.__file__, "--preflight"],
            env=env, capture_output=True, text=True, timeout=30)
        expect("preflight CLI exits nonzero without a token",
               proc.returncode, 1)
        expect("preflight CLI prints a token FAIL line",
               "[FAIL] token:" in proc.stdout, True)
        expect("preflight CLI emits no traceback",
               "Traceback" in (proc.stdout + proc.stderr), False)
    finally:
        shutil.rmtree(root, ignore_errors=True)


# --- the run ------------------------------------------------------------------


def main():
    server_path = sys.argv[1] if len(sys.argv) > 1 else DEFAULT_SERVER
    deliver_path = sys.argv[2] if len(sys.argv) > 2 else os.path.join(
        os.path.dirname(os.path.abspath(server_path)), "codync-outreach-deliver.py")
    if not os.path.isfile(server_path):
        print("  !! the server is not there: %s" % server_path)
        return 1
    module = load(server_path, "codync_outreach")
    deliver = load(deliver_path, "codync_outreach_deliver") \
        if os.path.isfile(deliver_path) else None
    if deliver is None:
        print("  !! the delivery timer is not there: %s" % deliver_path)
        return 1

    print("the pure rules")
    test_pure_rules(module)
    print("the completion marker")
    test_marker(module)
    print("time closes nothing and the stale limit")
    test_fallback_rules(module)
    print("the marker parser")
    test_marker_parser(module)
    print("the dispatch race")
    test_dispatch_race(module)
    print("an acknowledgement and then a marked result")
    test_ack_then_marked_result(module, deliver)
    print("two jobs, two markers")
    test_two_jobs_two_markers(module, deliver)
    print("the self-dispatch")
    test_reach_self(module)
    print("the self-dispatch guard")
    test_self_dispatch_guard(module)
    print("the self-dispatch delivery")
    test_self_dispatch_delivery(module, deliver)
    print("the lock timeout")
    test_lock_timeout(module)
    print("the prune and a held lock")
    test_prune_keeps_a_held_lock(module)
    print("the second round of fixes")
    test_second_round_fixes(module)
    print("the status and a delivered job")
    test_status_does_not_call_a_delivered_reply_the_result(module)
    print("the status and a foreign reply")
    test_status_does_not_call_a_foreign_reply_the_result(module)
    print("the status and another caller's reply")
    test_status_does_not_call_another_callers_reply_the_result(module)
    print("two jobs, one reply")
    test_two_jobs_do_not_share_one_reply(module)
    print("the marker gives the reply to the older job")
    test_the_marker_gives_the_reply_to_the_older_job(module)
    print("one reply, one job")
    test_one_reply_answers_one_job(module)
    print("the job is filed when its lock is held")
    test_the_job_is_filed_when_its_lock_is_held(module)
    print("the target lock and the send")
    test_the_target_lock_outlasts_the_send(module)
    print("the prune and a held job lock")
    test_the_prune_keeps_a_job_whose_lock_is_held(module)
    print("the guards of the reply timers")
    test_the_reply_flags_guards(module)
    print("the lock file that is replaced")
    test_the_lock_file_that_is_replaced_is_a_new_lock(module)
    print("a job without a marker of its own")
    test_a_job_without_a_marker_does_not_borrow_one(module)
    print("the self-dispatch turn guard comes first")
    test_the_self_dispatch_turn_guard_comes_first(module)
    print("the same job in both places")
    test_the_reply_belongs_to_the_same_job_in_both_places(module)
    print("another caller's newer job")
    test_status_does_not_take_another_callers_newer_job(module)
    print("the result and the acknowledgement")
    test_status_takes_the_result_and_not_the_acknowledgement(module)
    print("the work order gates")
    test_two_work_orders_that_render_alike_are_two_jobs(module)
    test_the_work_order_gates(module)
    test_a_long_note_is_cut(module)
    test_the_note_is_part_of_the_job_id(module)
    print("the turn of a work order")
    test_the_turn_of_a_work_order(module)
    print("the three parts of a work order")
    test_work_order_fields(module)
    print("the origin of a dispatch")
    test_the_origin_of_a_dispatch(module)
    print("the origin is this call")
    test_the_origin_is_this_call_and_not_an_older_one(module)
    print("the dispatch records its origin")
    test_the_dispatch_records_its_origin(module)
    print("the brief into the group")
    test_the_brief_into_the_group(module)
    print("a private job stays private")
    test_the_brief_is_not_for_a_private_job(module)
    print("the brief and the group")
    test_the_brief_needs_the_group_to_be_still_there(module)
    print("the brief names one member")
    test_the_brief_names_exactly_one_member(module)
    print("the brief names the target alone")
    test_the_brief_names_the_target_alone(module)
    print("the task the brief names")
    test_which_task_the_brief_names(module)
    print("the brief and the budget")
    test_the_brief_budget(module)
    print("the brief and the room")
    test_the_brief_does_not_close_the_room(module)
    print("the brief is only for a self-dispatch")
    test_the_brief_is_only_for_a_self_dispatch(module)
    print("the brief quota and the human")
    test_the_brief_quota_starts_again_when_the_human_speaks(module)
    print("the quota is the group's own")
    test_the_brief_quota_is_the_groups_own(module)
    print("a group does not reach outside itself")
    test_a_group_does_not_reach_outside_itself(module)
    print("the brief's turn cannot dispatch")
    test_the_brief_triggered_turn_cannot_dispatch(module)
    print("who spoke is read by the nonce")
    test_a_human_message_is_read_by_its_nonce(module)
    print("the quota is seeded from the transcript")
    test_the_brief_quota_is_seeded_from_the_transcript(module)
    print("the thresholds of a work order")
    test_the_work_order_thresholds(module)
    print("a padded work order")
    test_a_padded_work_order_is_refused(module)
    print("transport-layer decoupling")
    test_transport_layer_decoupling(module)
    print("the room log counts one post once")
    test_the_room_log_counts_one_post_once(module)
    print("the brief through the delivery timer")
    test_the_brief_through_the_delivery_timer(module, deliver)
    print("the job file keeps the origin")
    test_the_job_file_keeps_the_origin(module)
    print("the delegated delivery closes the loop")
    test_the_delegated_delivery_carries_the_dri_closing_note(module, deliver)
    print("the lost origin is recovered")
    test_the_lost_origin_is_recovered_from_the_transcript(module)
    print("time closes nothing")
    test_time_closes_nothing(module, deliver)
    print("the stuck alert says what the target last said")
    test_the_stuck_alert_says_what_the_target_last_said(module, deliver)
    print("the stuck alert fires for a target that never spoke")
    test_the_stuck_alert_fires_for_a_target_that_never_spoke(module, deliver)
    print("the report window is not a stuck alert")
    test_the_report_window_is_not_a_stuck_alert(module, deliver)
    print("a late marker is still the result")
    test_a_late_marker_is_still_the_result(module, deliver)
    print("the incident replays self-healed")
    test_the_incident_replays_self_healed(module, deliver)
    print("reach_close releases the lock")
    test_reach_close_releases_the_lock(module, deliver)
    print("reach_close without an id closes the live job")
    test_reach_close_without_an_id_closes_the_live_job(module)
    print("the brief refusal tells the caller")
    test_the_brief_refusal_tells_the_caller(module)
    print("the status heals a mislabeled job")
    test_the_status_heals_a_mislabeled_job(module)
    print("the transcript is read without a window")
    test_target_replies_reads_the_whole_lane(module)
    print("the awaiting-close patrol")
    test_the_awaiting_close_patrol(module, deliver)
    print("the work order names the job in the task")
    test_the_work_order_names_the_job_in_the_task(module)
    print("who spoke in the group is read from the lane")
    test_dispatcher_spoke_in_group(module)
    print("preflight")
    test_preflight(module)
    print("mirror lanes are not bots")
    test_mirror_lanes_are_not_bots(module)
    print("environment overrides")
    test_environment_overrides(module)
    print("review clamps and template fallbacks")
    test_review_clamps_and_fallbacks(module)
    print("per-group strict workorder dispatch")
    test_per_group_strict_dispatch(module)
    print("shortId guard on dispatch")
    test_short_id_guard(module)
    print("preflight CLI")
    test_preflight_cli(module)

    if FAILURES:
        print("")
        print("  %d check(s) failed: %s" % (len(FAILURES), ", ".join(FAILURES)))
        return 1
    print("")
    print("  every check passed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
