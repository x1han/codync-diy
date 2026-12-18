#!/usr/bin/env python3
"""codync-outreach-room: the budget of a room.

The rules a room needs so its bots cannot flood it, repeat themselves, or
pass a loop around each other.  The numbers follow the same shape as the
host's room budget; a room here is slower than its chat, so the windows
are wider.  Every window is in milliseconds, because that is what the
timestamps are.

What lives here is the BUDGET and nothing else: no host call, and no path
of its own.  The budget file, the database and the lock are arguments -
read when the function is called - so the same rules work against a live
home directory and against a temporary one in a test.

One kind of post has its own place here: the system's brief back into the
group (the one line that asks the target to say the conclusion in its own
words).  It is a question, not an answer, so it is counted apart from the
bots' own posts - it does not close a ring, it does not count as a flood,
and it does not touch the "nobody answers" clock.  That clock belongs to the
HUMAN: only the human's own message opens the room again.

The room is also where the brief quota lives: at most BRIEF_MAX briefs
since the human's last real message in that room.  The count is the room's
own state, not a window over the transcript - the human's message can be
older than any window.

UTF-8, no BOM, LF.
"""
import json
import re
import sqlite3
import time


class ToolError(Exception):
    """A refusal the agent should read and act on."""


# --- the numbers --------------------------------------------------------------
SENDER_WINDOW_MS = 60 * 1000
SENDER_MAX = 10
RING_WINDOW_MS = 180 * 1000
ESCALATE_WINDOW_MS = 600 * 1000
ESCALATE_MAX = 4
BREAKER_COOLDOWN_MS = 180 * 1000
# The legacy marker's tail (【<who> 转达】): old transcript rows still carry
# it, and attribution over history depends on parsing it.  Current relayed
# posts carry [outreach · <who>] instead.
RELAY_SUFFIX = "转达"
# The room must not be addressed all at once.  The host wakes every member
# when nobody is named, and @all / @everyone does the same; the boss's rule
# (2026-11-25) is 群里不能 @ 所有人, so both are refused here.
#
# The word has to END there, and the @ has to START a word: "@Allan" is a
# name and "user@all.com" is an address, neither is a wake-up.  A space
# between the @ and the word is allowed, because that is how people write it.
EVERYONE_MENTION = re.compile(
    r"(?<![\w.])@\s*(?:全体成员|所有人|全体|everyone|all)(?![A-Za-z0-9_])",
    re.IGNORECASE)
# The nonce of the system's brief into the group.  It is what tells a brief
# apart from a bot's own post: the brief is a user entry marked `pasted`,
# and without this it would read as a post nobody sent.
BRIEF_NONCE_PREFIX = "outreach-brief-"
# The name a brief is known by.  It is not a bot: the brief is the system
# asking the target to speak, and attributing it to a bot would put words
# in that bot's mouth.
BRIEF_NAME = "（系统回群简报）"
# How many briefs one room may get since the HUMAN's last real message in
# it.  Past that the room is being nagged and the brief is refused.  The
# human's message starts the count again: a room the human is in is not a
# room to be nagged in.
BRIEF_MAX = 3
# The nonces this tool posts under.  A user entry that carries one of them
# was posted by a bot on the host's send API; anything else in a room is the
# human's own message.
#
# The nonce is the only safe test.  `pasted` is not: upstream it holds "the
# runs of a user message the user typed themselves: not pasted, quoted or
# forwarded text", so the HUMAN's own message carries it whenever the human
# pasted or quoted something.  Measured on the live group: the boss's
# messages appear with `pasted` both set (seq 24245, 23012, 20258, 20230)
# and unset (seq 24513, 24440, 24387).  Reading the human by `pasted` filed
# the boss's pasted messages as bot posts - so they counted as "a bot
# talking where nobody answers" and did not open the room.
TOOL_NONCE_PREFIXES = ("outreach-brief-", "reach-", "speak-", "outreach-deliver-")


def now_ms():
    """The clock the budget counts in."""
    return int(time.time() * 1000)


# --- what a post is ------------------------------------------------------------


def is_brief(post):
    """Whether this post is the system's brief back into the group.

    The nonce says so: the brief is the one post the tool puts into a room
    under the `outreach-brief-` nonce.  Every post the tool posts carries
    its nonce, so both views - the transcript and the tool's own log -
    agree on what a brief is.
    """
    return ((post or {}).get("nonce") or "").startswith(BRIEF_NONCE_PREFIX)


def is_brief_attempt(attempt):
    """Whether this attempt is a brief and not a bot's own post."""
    if is_brief(attempt):
        return True
    return (attempt or {}).get("name") == BRIEF_NAME


def is_tool_post(nonce, pasted=False):
    """Whether this user entry was posted by a bot, and not by the human.

    The nonce says so, and only the nonce: the tool posts under its own
    prefixes, and the host's own composer never uses them - it mints a
    UUID (or, on some paths, nothing at all).  `pasted` cannot say it (see
    TOOL_NONCE_PREFIXES): for the human it means "this run was pasted or
    quoted, not typed".

    So `pasted` is not used here at all.  A human message that carries no
    nonce and was pasted is still the human's message: filing it as a bot
    post would leave the room "nobody answered" while the human is in it,
    and the bots would be silenced for talking to a room the human is in.
    The other way round is the soft failure: a post of some other tool
    that carries no nonce would read as the human - the room would look
    answered, and nobody would be silenced.

    `pasted` is still used further down, to tell a relayed line from a raw
    post (the marker) - not to tell the human from a bot.
    """
    nonce = nonce or ""
    for prefix in TOOL_NONCE_PREFIXES:
        if nonce.startswith(prefix):
            return True
    return False


def relay_sender(text):
    """The bot a relayed post came from, or None.

    Two formats: the current marker `[outreach · <who>]` (round 5.5), and
    the legacy `【<who> 转达】` - the transcript history is full of those,
    and attribution must keep working over old rows.  A bare `[outreach]`
    prefix (no name) is a SYSTEM line - the brief, the escalation nudge -
    and is never attributed to a bot.
    """
    text = (text or "").strip()
    if text.startswith("[outreach") and "]" in text:
        inside = text[1:text.index("]")]
        if not inside.startswith("outreach"):
            return None
        rest = inside[len("outreach"):].strip()
        if not rest.startswith("·"):
            return None          # a bare [outreach]: the system's own line
        return rest[len("·"):].strip() or None
    if not text.startswith("【"):
        return None
    end = text.find("】")
    if end < 0:
        return None
    who = text[1:end].strip()
    if not who.endswith(RELAY_SUFFIX):
        return None
    return who[: -len(RELAY_SUFFIX)].strip() or None


def room_posts(group_id, rows, limit=200, db_path=None, handles=None):
    """The room's recent posts, oldest first.

    Each post is {"id": <the bot's id, or "">, "name": <the name it is known
    by>, "text": ..., "at": ms, "nonce": <the host's clientNonce, or "">}.

    A bot's own answer in the room is an agent entry; a relayed line is a
    user entry marked `pasted`; the system's brief is a user entry marked
    `pasted` too, and the nonce says which one it is; the human's own
    message is a user entry that no bot posted, and it is **not** a post -
    it is the answer the room was waiting for, so it has no sender.

    Who posted a user entry is read from the NONCE, not from `pasted` (see
    is_tool_post): the human pastes and quotes too, and a human's pasted
    message is still the human's message.

    The transcript is read from the database, not from the history API: the
    room is loud (thousands of tool entries an hour) and the API's window
    would hold almost no messages.
    """
    posts = []
    try:
        db = sqlite3.connect("file:%s?mode=ro" % db_path, uri=True)
    except sqlite3.Error as error:
        raise ToolError("the group transcript is unreadable: %s" % error)
    try:
        rows_out = list(db.execute(
            "select kind, created_at, data from entries "
            "where bot_id=? and kind in ('agent','user') order by seq desc limit ?",
            (group_id, limit)))
    except sqlite3.Error as error:
        raise ToolError("the group transcript is unreadable: %s" % error)
    finally:
        db.close()
    for kind, created_at, data in reversed(rows_out):
        try:
            entry = json.loads(data) or {}
        except (TypeError, ValueError):
            continue
        if not isinstance(entry, dict):
            continue
        text = (entry.get("text") or "").strip()
        if not text or text == "(pass)":
            continue
        at = int(created_at or 0)
        nonce = entry.get("clientNonce") or ""
        if kind == "agent":
            author = entry.get("author") or ""
            if not author:
                continue
            info = rows.get(author) or {}
            posts.append({"id": author, "name": info.get("name") or author,
                          "text": text, "at": at, "nonce": nonce})
            continue
        # A user entry: the human's own message, a line a bot relayed, or
        # the system's brief.
        if not is_tool_post(nonce):
            # The human's own message: it has no sender, because it is not
            # a post - it is the answer the room was waiting for.
            posts.append({"id": "", "name": "", "text": text, "at": at, "nonce": nonce})
            continue
        if is_brief({"nonce": nonce}):
            # The brief is a named post, but not a bot's post: it is the
            # system asking the room a question.
            posts.append({"id": "", "name": BRIEF_NAME, "text": text,
                          "at": at, "nonce": nonce})
            continue
        who = relay_sender(text)
        if not who:
            # A relayed line without a marker (`raw`): it is still a bot's
            # post, so it must not read as the human answering.  The tool's
            # own log of what it posted is what attributes it.
            posts.append({"id": "", "name": "（没有标记的投递）", "text": text,
                          "at": at, "nonce": nonce})
            continue
        bot_id = ""
        for info in rows.values():
            if info["kind"] == "group" or info["deleted"]:
                continue
            if handles and who.lower() in handles(info["name"]):
                bot_id = info["id"]
                break
        posts.append({"id": bot_id, "name": who, "text": text, "at": at, "nonce": nonce})
    return posts


def handles(name):
    """The names a bot answers to: its name, its name without spaces, its first word.

    The same rule the group chat uses for an @-mention.
    """
    lower = (name or "").strip().lower()
    out = [lower, lower.replace(" ", "")]
    if lower:
        out.append(lower.split()[0])
    seen = []
    for handle in out:
        if handle and handle not in seen:
            seen.append(handle)
    return seen


def same_sender(one, other):
    """Whether two posts are from the same bot: the id first, the name second."""
    if one.get("id") and other.get("id"):
        return one["id"] == other["id"]
    if one.get("name") and other.get("name"):
        return one["name"].strip().lower() == other["name"].strip().lower()
    return False


def human_posted_at(posts):
    """When the human last spoke in this room, in ms (0 when it cannot be told).

    The human's message is the post with no sender: a bot's post carries
    its id or its name, the human's carries neither.
    """
    return max([post.get("at") or 0 for post in (posts or [])
                if not post.get("id") and not post.get("name")] or [0])


# --- the rules -----------------------------------------------------------------


def decide_room_post(state, attempt):
    """Whether a bot may post into a room, and why not.

    `state` is {"posts": [{"id", "name", "text", "at"}], "trippedAt": ms or
    None, "briefsSinceHuman": int}; `attempt` is {"id", "name", "text",
    "now"}.  Pure: the same inputs always give the same answer, so the
    installer can check it without a host.

    The rules, in the order they are checked: the brief cap, the breaker
    (the room is closed after a loop), the sender's rate, the loop itself,
    and a room where nobody answers.

    A brief is a question, not an answer, so it is counted apart from the
    bots' posts: it does not close a ring, it does not count towards a
    sender's flood, it is not "a bot talking where nobody answers" - and
    it does not reset that clock either.  The clock belongs to the human:
    only the human's own message opens the room again.  A brief that reset
    it would let the bots keep talking into a silent room for ever, one
    question at a time.
    """
    now = attempt["now"]
    posts = [post for post in (state.get("posts") or [])
             if now - post["at"] < ESCALATE_WINDOW_MS]
    brief = is_brief_attempt(attempt)

    if brief:
        # The cap counts the briefs since the HUMAN's last real message in
        # this room, and that count is the room's own state: the human's
        # message can be older than any window over the transcript, so a
        # window would let the briefs add up behind the boss's back.
        briefs = state.get("briefsSinceHuman") or 0
        quota = state.get("briefQuota")
        if quota is None:
            quota = BRIEF_MAX
        try:
            quota = int(quota)
        except (TypeError, ValueError):
            quota = BRIEF_MAX
        if briefs >= quota:
            return False, "brief-rate", (
                "这个群从用户上次亲自说话起，已经有 %d 条回群简报了，到上限了。"
                "别再往群里发简报：让对方在群里自己说，或者问用户。"
                % briefs)

    tripped = state.get("trippedAt")
    if tripped is not None and now - tripped >= BREAKER_COOLDOWN_MS:
        tripped = None
    if tripped is not None:
        return False, "breaker", (
            "往这个群发消息的门已经关上了：刚才群里的 bot 们在互相兜圈子，"
            "%d 秒内不要再往这个群发消息。想说的话写在你自己的私聊里，用户看得到。"
            % (BREAKER_COOLDOWN_MS // 1000))

    # The sender's rate counts the posts of that sender only, and a brief
    # is nobody's post.
    by_sender = [post for post in posts
                 if not is_brief(post) and same_sender(post, attempt)
                 and now - post["at"] < SENDER_WINDOW_MS]
    if len(by_sender) >= SENDER_MAX:
        return False, "sender-rate", (
            "你 %d 秒内已经往这个群发了 %d 条，到上限了。这一轮别再发："
            "该说的这一次说完，剩下的写在你自己的私聊里。"
            % (SENDER_WINDOW_MS // 1000, SENDER_MAX))

    # The ring is the bots passing the talk around each other.  A brief is
    # not one of them: it never closes a ring.
    senders = [post for post in posts
               if not is_brief(post) and now - post["at"] < RING_WINDOW_MS
               and (post["id"] or post["name"])]
    tail = senders[-3:]
    if len(tail) == 3 and same_sender(tail[0], attempt) \
            and not same_sender(tail[0], tail[1]) \
            and not same_sender(tail[1], tail[2]) \
            and not same_sender(tail[0], tail[2]):
        return False, "ring", (
            "现在这个群发消息的门关上了：%s 正在把群里的 bot 兜成一个圈"
            "（%s → %s → %s）。不要重试，也不要换个群接着发；"
            "把你看到的告诉用户，让他决定怎么办。"
            % (attempt.get("name") or attempt.get("id") or "你",
               tail[0].get("name") or tail[0].get("id"),
               tail[1].get("name") or tail[1].get("id"),
               tail[2].get("name") or tail[2].get("id")))

    # "Nobody answers": the clock is reset by the HUMAN's own message, and
    # by nothing else.  A brief is a question the system asked, not an
    # answer the human gave, so it does not open the room again.
    answered_at = max([post["at"] for post in posts
                       if not post["id"] and not post["name"]] or [0])
    unanswered = [post for post in posts
                  if (post["id"] or post["name"]) and not is_brief(post)
                  and post["at"] > answered_at
                  and now - post["at"] < ESCALATE_WINDOW_MS]
    if not brief and len(unanswered) >= ESCALATE_MAX:
        # A brief is not refused by this rule: the room where nobody
        # answers is exactly the room a question is good for.  But it does
        # not reset the clock either - so the bots cannot keep the room
        # open by asking it questions.
        return False, "escalate", (
            "这个群最近 %d 分钟里已经有 %d 条 bot 的话没人回。别再往群里说了："
            "直接问用户他想听什么。他在群里自己说一句话，这扇门就重新开了。"
            % (ESCALATE_WINDOW_MS // 60000, ESCALATE_MAX))

    return True, None, ""


# --- the room's own state ------------------------------------------------------


def read_rooms(budget_path, read_json):
    """The room budgets, as they are on disk."""
    return (read_json(budget_path, {}) or {}).get("rooms") or {}


def write_rooms(rooms, budget_path, write_json):
    """Write the room budgets back."""
    write_json(budget_path, {"rooms": rooms})


def room_breaker(group_id, budget_path, read_json):
    """When this room's breaker was tripped, if it was."""
    return (read_rooms(budget_path, read_json).get(group_id) or {}).get("trippedAt")


def trip_breaker(group_id, now, budget_path, lock, read_json, write_json):
    """Close this room's door for a while."""
    with lock():
        rooms = read_rooms(budget_path, read_json)
        room = rooms.get(group_id) or {}
        room["trippedAt"] = now
        rooms[group_id] = room
        write_rooms(rooms, budget_path, write_json)


def room_log(group_id, budget_path, read_json):
    """The posts this tool made into that room, oldest first."""
    return list((read_rooms(budget_path, read_json).get(group_id) or {}).get("posts") or [])


def brief_reserve(group_id, human_at, seed=0, budget_path=None, lock=None,
                  read_json=None, write_json=None):
    """Take one brief's slot in this room, and return the count before it.

    The count is the number of briefs this room has had since the human's
    last real message - the ones that went out AND the one being taken
    now.  It is taken under the lock and BEFORE the room's rules are
    asked: two attempts at the same moment (the delivery timer and a
    `reach_status` of the same second) must not both see the last slot
    and both take it.

    The human's own message starts the count again - that is the rule: a
    room the human is in is not a room to be nagged in.

    On the first use of a room the count is SEEDED from the transcript
    (`seed`): the briefs that already went out in that room are counted
    too, so an upgrade does not hand the room a fresh quota on top of
    the briefs it already got.

    It is read and written under the same lock as the room's posts, and
    with the same read-modify-write, because the room's file is written
    whole: a counters write that did not read the file first would drop
    the room's posts.
    """
    with lock():
        rooms = read_rooms(budget_path, read_json)
        room = rooms.get(group_id) or {}
        last = room.get("lastHumanAt") or 0
        if "briefsSinceHuman" in room:
            count = room.get("briefsSinceHuman") or 0
        else:
            # The first time this room is counted: the briefs that already
            # went out are counted too.
            try:
                count = max(int(seed or 0), 0)
            except (TypeError, ValueError):
                count = 0
        if human_at and human_at > last:
            last = human_at
            count = 0
        room["lastHumanAt"] = last
        room["briefsSinceHuman"] = count + 1
        rooms[group_id] = room
        write_rooms(rooms, budget_path, write_json)
        return count


def brief_release(group_id, budget_path=None, lock=None, read_json=None,
                  write_json=None):
    """Give a reserved slot back: the brief did not go out.

    Without this a brief that was refused by another rule (the breaker,
    the ring) or that failed to go out would still be counted against
    the room, and the room would run out of briefs without ever having
    had them.
    """
    with lock():
        rooms = read_rooms(budget_path, read_json)
        room = rooms.get(group_id) or {}
        count = room.get("briefsSinceHuman") or 0
        room["briefsSinceHuman"] = max(0, count - 1)
        rooms[group_id] = room
        write_rooms(rooms, budget_path, write_json)


def log_room_post(group_id, post, budget_path, lock, read_json, write_json):
    """Remember a post this tool made.  True when it was logged.

    A line posted without an `[outreach · …]` marker (or the legacy
    【…转达】, which old transcripts still carry) cannot be attributed in
    the transcript - it is a user entry with no sender - so the budget
    would not see it and a `raw` post would be an unlimited flood.  The
    tool keeps its own log of what it posted, and the budget reads both.

    The counters live in the same room dict and are written here, under the
    same lock: the room's file is written whole, so a counters write that
    did not read-modify-write under the lock would drop the room's posts.

    False when the post was already logged: the same post twice is one
    post.  The caller learns it, so that a slot it reserved for this post
    can be given back.
    """
    with lock():
        rooms = read_rooms(budget_path, read_json)
        room = rooms.get(group_id) or {}
        posts = list(room.get("posts") or [])
        # The same post twice is one post.  The nonce is the one-shot guard
        # the host uses, so a post that carries one is logged once: a crash
        # between the post going out and the job file being written sends it
        # again (the host returns the entry it already has for the same
        # nonce), and the log must not count that as two posts - the brief
        # cap would fire at half the rate.
        nonce = post.get("nonce")
        if nonce and any(entry.get("nonce") == nonce for entry in posts):
            return False
        posts.append(post)
        # The log only has to cover the longest window the budget looks at.
        cutoff = now_ms() - ESCALATE_WINDOW_MS
        posts = [entry for entry in posts if (entry.get("at") or 0) >= cutoff][-100:]
        room["posts"] = posts
        if is_brief(post):
            # A brief that went out: the room was asked a question.  The
            # QUOTA is not counted here - the slot was reserved before the
            # brief was posted (brief_reserve), so that two attempts at the
            # same moment cannot both take the last slot.  This is only the
            # counter of what went out.
            room["counters"] = _bump(room.get("counters"), "trigger")
        rooms[group_id] = room
        write_rooms(rooms, budget_path, write_json)
        return True


def count_room_event(group_id, kind, budget_path, lock, read_json, write_json):
    """Count one brief event in the room's counters.

    The counters are a log, not a rule: `trigger` counts the briefs that
    went out, `nearTrigger` the ones the budget refused, and
    `refusedHandle` the ones that could not name exactly one member.  They
    are written under the same lock as the room's posts, and with the same
    read-modify-write, because the room's file is written whole.
    """
    with lock():
        rooms = read_rooms(budget_path, read_json)
        room = rooms.get(group_id) or {}
        room["counters"] = _bump(room.get("counters"), kind)
        rooms[group_id] = room
        write_rooms(rooms, budget_path, write_json)


def _bump(counters, kind):
    """The counters with one of them raised."""
    counters = dict(counters or {})
    counters[kind] = (counters.get(kind) or 0) + 1
    return counters


def merge_posts(transcript, logged):
    """The transcript plus the posts this tool made, one post each.

    The two lists are merged by the nonce, so a tagged post - which is in
    both - counts once, and a raw post - which is only in the log - is still
    attributed to the bot that made it.

    A transcript entry that carries no nonce (the host may not keep it) is
    matched on its text and its time instead: the same words within a few
    seconds are the same post, and counting it twice would make the flood
    guard fire at half the rate.
    """
    merged = {}
    for post in list(transcript) + list(logged):
        key = post.get("nonce") or "|".join([
            str(post.get("id", "")), str(post.get("at", 0)), str(post.get("text", ""))])
        merged[key] = post
    posts = sorted(merged.values(), key=lambda post: post.get("at") or 0)
    # A transcript entry that carries no nonce (the host may not keep it) is
    # matched on its words and its time against the tool's own log: the same
    # words a few seconds apart are the same post, and counting it twice
    # would make the flood guard fire at half the rate.
    for post in list(transcript):
        if post.get("nonce"):
            continue
        for other in logged:
            if other.get("text") != post.get("text"):
                continue
            if abs((other.get("at") or 0) - (post.get("at") or 0)) > 10000:
                continue
            for entry in list(posts):
                if entry.get("text") == post.get("text") \
                        and entry.get("id") == post.get("id") \
                        and abs((entry.get("at") or 0) - (post.get("at") or 0)) <= 10000:
                    posts.remove(entry)
            break
    return sorted(posts, key=lambda post: post.get("at") or 0)
