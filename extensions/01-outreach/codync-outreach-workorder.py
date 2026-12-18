#!/usr/bin/env python3
"""codync-outreach-workorder: the rules of a work order.

A work order is, by default, a generic non-empty `body`: the transport
layer does not prescribe a team workflow or a fixed document shape.  A
host that does want the legacy structured shape can turn on
`strict_workorder` in the policy file, and then the old three-part
validation (goal / context / acceptance, with minimum lengths, placeholder
and duplicate checks) runs exactly as before.

What lives here is the RULES and nothing else: no host call, no path,
no clock of its own.  The caller passes what it needs, so the same rules
can be used by the MCP server, by the delivery timer and by the tests
without any of them reaching into another's state.

  the work order     generic body by default, or the legacy three parts
                     when `strict_workorder` is on
  the three parts    the minimum lengths, the placeholder words, and the
                     cut that happens where the work order is written out
  the job id         the digest of the RAW content - never of the cut body
  the work order     what the target bot reads in its own chat
  the brief line     the one short line the group gets back (see
                     `compose_brief_line`)

UTF-8, no BOM, LF.
"""
import hashlib
import json


class ToolError(Exception):
    """A refusal the agent should read and act on."""


# --- the three parts of a work order -----------------------------------------
#
# The numbers are the smallest that still say something: a goal of ten
# characters, a background of fifteen, a completion standard of fifteen.
# (The background and the standard used to be 40 and 25: a bot that has
# to write fifteen characters of context can do it, and a bot that has to
# pad forty of them writes padding.)
GOAL_MIN_CHARS = 10
CONTEXT_MIN_CHARS = 15
ACCEPTANCE_MIN_CHARS = 15
WORK_ORDER_MAX_FIELD = 4000
WORK_ORDER_FIELDS = ("goal", "context", "acceptance")
# The minimum of each part, in the same order as WORK_ORDER_FIELDS.
WORK_ORDER_MIN_CHARS = {
    "goal": GOAL_MIN_CHARS,
    "context": CONTEXT_MIN_CHARS,
    "acceptance": ACCEPTANCE_MIN_CHARS,
}
# The words that carry no content.  A part that is only one of these is not
# a part: "同上" says that the background is somewhere else, and the target
# cannot see where.
PLACEHOLDER_WORDS = ("同上", "如上", "略", "todo", "tbd", "待定", "n/a",
                     "seeabove", "asabove")
# The decoration around a sentence: whitespace and the punctuation that
# carries no meaning of its own.  It is taken off before the part is
# measured, so a part of dots and dashes is not a part.
WORK_ORDER_DECORATION = (
    " \t\r\n　"
    "。．.，,、；;：:！!？?（）()【】[]「」『』\"'`~-—_")
# The characters that are not characters: zero-width spaces and joiners, the
# byte order mark, the word joiner, and the control characters.  They are
# not whitespace to `str.split()`, so ten of them would pass a ten-character
# gate without saying anything.  They are taken out before a part is
# measured.
WORK_ORDER_INVISIBLE = (
    "".join(chr(code) for code in (0x200b, 0x200c, 0x200d, 0x2060,
                                   0xfeff, 0x00ad))
    + "".join(chr(code) for code in range(0x00, 0x20)
              if code not in (0x09, 0x0a, 0x0d)))
# The note is optional, so it has no minimum - but it has a maximum: it goes
# into the posted work order and into the job id.
WORK_ORDER_MAX_NOTE = 4000
# The completion marker.  The work order tells the target to end its result
# with [OUTREACH_DONE:<job id>]; the reply that carries exactly that marker
# is the result of THAT job.
MARKER_PREFIX = "[OUTREACH_DONE:"
# The one line the group gets back when a job dispatched in a group is done.
BRIEF_MAX_CHARS = 150

# Neutral, transport-level wording.  A deployment can override these in the
# policy file (`defaults` / per-group `brief_template`, `closing_hint_template`,
# `closing_nudge_template`); the defaults do not assume roles, reporting style
# or a hierarchy.
DEFAULT_BRIEF_TEMPLATE = (
    "[outreach] @{handle} 后台任务（{name}）已完成，"
    "请向群里说明结果，别再派一遍活。"
)
DEFAULT_CLOSING_HINT_TEMPLATE = (
    "\n\n【outreach 回群提示】本工单源自群「{group}」。"
    "如需让该群收到结果，可按下面的路径回群说明一次：\n{mechanism}"
)
DEFAULT_CLOSING_NUDGE_TEMPLATE = (
    "[outreach] @{handle} 「{name}」的结果已交回 {elapsed_min} 分钟，"
    "源群尚未收到回群消息。请用 speak_in_group(to=\"{target}\", "
    "message=\"<一行触发语>\", waitSeconds=0) 回群说明一次。"
)


def as_text(value):
    """An argument as a string: an agent may pass a number or an object."""
    if value is None:
        return ""
    if isinstance(value, str):
        return value
    if isinstance(value, (int, float, bool)):
        return str(value)
    return ""


def strip_invisible(text):
    """The part without the characters that are not characters.

    A zero-width space is not whitespace to `str.split()`, so a part of ten
    of them would pass a ten-character gate without saying anything.
    """
    return "".join(ch for ch in (text or "") if ch not in WORK_ORDER_INVISIBLE)


def work_order_body(text):
    """The part as content: what is left when the noise is taken off.

    The invisible characters go first, then the decoration, then the
    placeholder words: what is left is what the part actually says.  "同上"
    is a placeholder - nothing is left - and "略" in "策略" is not, because
    "策" is still there.

    The body is lowercased, because it is only used to be measured and
    compared: the case of a letter is not content.
    """
    body = strip_invisible(text)
    body = "".join(ch for ch in body if ch not in WORK_ORDER_DECORATION)
    body = body.lower()
    for word in PLACEHOLDER_WORDS:
        body = body.replace(word, "")
    return body


def is_placeholder(text):
    """Whether this part is a placeholder instead of content.

    Nothing is left after the noise is taken off - so the part said
    nothing at all.
    """
    return not work_order_body(text)


def work_order_length(text):
    """How much content a part has: its letters and its digits.

    Only the letters and the digits count.  The punctuation says nothing,
    the placeholder words say nothing, and the whitespace says nothing -
    so a caller that pads its work order with them does not get past the
    gate: ten dots are not a goal, and "同上" four times is not a goal
    either.  This is the difference between a gate and a word count.
    """
    body = work_order_body(text)
    return len("".join(ch for ch in body if ch.isalnum()))


def work_order_has_word(text):
    """Whether the part says something in words.

    A part of nothing but digits is a date or a number, not an intent:
    "20261128" is not a goal, however long it is.
    """
    return any(ch.isalpha() for ch in work_order_body(text))


def work_order_normal(text):
    """The part as it is compared: whitespace does not make it different."""
    return "".join(work_order_body(text).split())


def compose_work_order(goal, context, acceptance):
    """The three parts as one text: what is posted.

    Every line of a part is indented, so a part cannot forge a section
    heading of its own: the target sees three sections and three sections
    only.  A part that is too long is cut HERE, and not before the job id
    is made: the id is the digest of the three raw parts, so two work
    orders that differ only past the cut are still two jobs.
    """
    def section(text):
        text = text or ""
        if len(text) > WORK_ORDER_MAX_FIELD:
            text = text[:WORK_ORDER_MAX_FIELD] + "…（过长，已截断）"
        return "\n".join("  " + line for line in text.splitlines())

    return ("目标：\n%s\n\n背景与约束：\n%s\n\n完成标准：\n%s"
            % (section(goal), section(context), section(acceptance)))


def compose_generic_body(body):
    """The generic work-order body as one text: what is posted.

    Like the three-part form, every line is indented and an over-long body
    is cut here rather than before the job id is made: the id covers the
    raw body, so two bodies that differ only past the cut are still two
    jobs.
    """
    text = body or ""
    if len(text) > WORK_ORDER_MAX_FIELD:
        text = text[:WORK_ORDER_MAX_FIELD] + "…（过长，已截断）"
    return "\n".join("  " + line for line in text.splitlines())


def cut_for_echo(text, limit=40):
    """A text short enough to quote back in an error message.

    The refusal quotes the offending text so the caller can see what was
    wrong - but a 10 000 character quote is a 10 000 character error
    message, and it burns the caller's context for nothing.
    """
    text = (text or "").strip()
    if len(text) <= limit:
        return text
    return text[:limit] + "…"


def validate_work_order(args, tool, strict=False):
    """The work order to dispatch, or a refusal that lists every problem.

    Two modes, chosen by the deployment's policy (`strict_workorder`):

    - Default (strict=False): the transport layer takes a generic,
      non-empty `body`.  For backward compatibility it also accepts the
      legacy `goal` / `context` / `acceptance` parts as written, without
      minimum-length or structure gates.  Nothing else is imposed.
    - Strict (strict=True): the legacy three-part validation runs exactly
      as before.  A part that is missing, too thin, a placeholder, or the
      same text as another part is refused; every problem is listed at
      once.  A part that is too long is not refused: it is cut where the
      work order is written out, so the job id still covers the whole of it.

    The same function is used for `reach` and for `reach_self`: what a
    work order has to look like does not depend on who it is for.
    """
    body = as_text(args.get("body")).strip()
    raw = {}
    for field in WORK_ORDER_FIELDS:
        raw[field] = as_text(args.get(field)).strip()

    if not strict:
        if body:
            return {"body": body, "goal": "", "context": "", "acceptance": ""}
        if any(raw[field] for field in WORK_ORDER_FIELDS):
            return {"body": "", "goal": raw["goal"],
                    "context": raw["context"], "acceptance": raw["acceptance"]}
        raise ToolError(
            "工作单不能是空的：%s 至少写一个非空的 body（要转达的任务内容），"
            "或提供 legacy 的 goal / context / acceptance 三段。" % tool)

    parts = raw
    problems = []
    for field in WORK_ORDER_FIELDS:
        value = parts[field]
        if not value:
            problems.append("缺 %s" % field)
            continue
        count = work_order_length(value)
        if count < WORK_ORDER_MIN_CHARS[field]:
            problems.append("%s 太薄：只有 %d 字（≥%d 字，标点、空白和占位词不算）"
                            % (field, count, WORK_ORDER_MIN_CHARS[field]))
        if not work_order_has_word(value):
            # Only digits and symbols: a date, a number, a padding - not
            # something the target could act on.
            problems.append("%s 里只有数字和符号，没有字，不算内容" % field)
        if is_placeholder(value):
            # The echo is cut: a refusal that repeats a 10 000 character
            # placeholder is a 10 000 character refusal, and it burns the
            # caller's context for nothing.
            problems.append("%s 是占位词（\"%s\"），不算内容"
                            % (field, cut_for_echo(value)))
    # The three parts have to be three parts.  The same text in two of them
    # means one of them was not written.
    for index, first in enumerate(WORK_ORDER_FIELDS):
        for second in WORK_ORDER_FIELDS[index + 1:]:
            if (parts[first] and parts[second]
                    and work_order_normal(parts[first]) == work_order_normal(parts[second])):
                problems.append("%s 和 %s 写的是同一段话，要分成三段写" % (first, second))

    if problems:
        lines = [
            "工作单不合格：%s。" % "；".join(problems),
            "%s 已开启 strict_workorder，要结构化三段 —— goal=这次要对方做成什么（≥%d字）；"
            "context=已定下来的结论、边界、限制（%s，只能写在这里，≥%d字）；"
            "acceptance=怎么算做完、交付什么、怎么回报（≥%d字）。"
            % (tool, GOAL_MIN_CHARS,
               "对方看不到群聊" if tool == "reach" else "私聊里的回合看不到群聊",
               CONTEXT_MIN_CHARS, ACCEPTANCE_MIN_CHARS),
            "补齐后再派。",
        ]
        if as_text(args.get("brief")).strip():
            lines.append("（`brief` 已经拆成 goal / context / acceptance 三段，"
                         "不再接受自由文本的任务书。）")
        raise ToolError("\n".join(lines))

    # The parts are NOT cut here.  The job id is the digest of the parts
    # as they are, so a work order that differs only past the cut is
    # still its own job - the cut happens where the work order is
    # written out (see compose_work_order).
    return {"body": "", "goal": parts["goal"], "context": parts["context"],
            "acceptance": parts["acceptance"]}


def work_order_id(target_id, source, title, goal, context, acceptance, note="",
                  body=""):
    """The id of one work order: the digest of its content.

    The three parts are hashed AS THEY ARE, not the text they render into:
    the rendered text is not one-to-one - an over-long part is cut when
    the body is written, so two parts that differ only after the cut
    point render the same - and two different work orders must never end
    up with the same id: the second one would be swallowed as "already
    dispatched" and its work would never be done.

    The same rule covers the note: the note is cut in the body too, and
    the digest is over the note as it is.

    There is no timestamp in it: the same work order twice is the same
    job, so a retry after a timeout cannot double-post.
    """
    parts_digest = json.dumps(
        {"goal": goal, "context": context, "acceptance": acceptance},
        ensure_ascii=False, sort_keys=True)
    if body:
        # Generic mode: the id is over the raw body, not the cut text.
        parts_digest = json.dumps({"body": body}, ensure_ascii=False,
                                  sort_keys=True)
    return hashlib.sha256(
        ("%s\n%s\n%s\n%s\n%s" % (target_id, source, title, parts_digest, note)).encode("utf-8")
    ).hexdigest()[:32]


def build_payload(source, title, goal, context, acceptance, note, short_id="",
                  self_dispatch=False, body=""):
    """The work order as the target bot reads it in its own chat."""
    lines = []
    if self_dispatch:
        # The tag is what the anti-recursion guard looks for: a turn that
        # started from this line knows it must not dispatch itself again.
        lines += [
            "【自派】这是 %s 在群里给自己派的一份活（通过 outreach 工具投进这个私聊）。" % source,
            "你群里那一轮还在跑，宿主把这条排在后面：等那一轮结束，你在这个私聊里的回合就起来，"
            "那时候用 add_task 起后台 thread 是放行的。",
            "",
        ]
    lines += [
        "【派活】%s 通过 outreach 工具转给你的工作单。" % source,
        "",
        "标题：%s" % title,
        "",
        # The generic body (default) or the legacy three parts (strict
        # mode), as the text that is posted.  The job id is NOT the digest
        # of this text - it is the digest of the raw content, so two work
        # orders that render the same are still two jobs.
        compose_generic_body(body) if body
        else compose_work_order(goal, context, acceptance),
    ]
    if note:
        # The note is cut HERE, and not before the job id is made: the
        # id is the digest of the note as it is, so two work orders that
        # differ only past the cut are still two jobs.  The same rule as
        # the three parts.
        if len(note) > WORK_ORDER_MAX_NOTE:
            note = note[:WORK_ORDER_MAX_NOTE] + "…（过长，已截断）"
        lines += ["", "补充：", note]
    lines += [
        "",
        "请按你的职责落地：用 add_task 把执行派给你自己的后台 thread，"
        "做完把结论带回来（结果会回到这个私聊）。",
    ]
    if short_id:
        lines += [
            "",
            "JOB_ID: %s" % short_id,
            "交活格式（必须照做）：结论的最后一行原样写这一行，前面不要再加别的东西：",
            "%s%s]" % (MARKER_PREFIX, short_id),
            "（带这一行的回复才算交活；没有它，结果永远不会被回流 —— 忘了写就"
            "立刻补一条末行带它的短回复，多晚都算数。）",
            "开工时用 add_task 起后台任务，把 [JOB:%s] 写在任务标题的最前面"
            "（只是让进度可查，不影响交活）。" % short_id,
        ]
    return "\n".join(lines)


def job_marker(short_id):
    """The marker the target must end its result with, for one job."""
    if not short_id:
        return ""
    return "%s%s]" % (MARKER_PREFIX, short_id)


def compose_brief_line(handle, task_id="", title="", template=None):
    """The one line that goes back into the group when a job is done.

    It names the task (or, when the task cannot be found, the job), and it
    carries no result and no fixed writing style: the wording comes from
    `template` (the policy's `brief_template`) or the neutral default.
    Supported placeholders: {handle}, {name} (the task id or title, cut to
    fit), {task_id}, {title}.  The `[outreach]` prefix marks a system line.

    The line is short: the room's messages are cut, and a line that says
    everything says nothing.  When the job has to be named, the title is
    the part that is cut - the rest of the line is the instruction.
    """
    handle = handle or ""
    if not isinstance(template, str) or not template.strip():
        template = DEFAULT_BRIEF_TEMPLATE
    task_id = task_id or ""
    title = (title or "").strip()
    if task_id:
        name = task_id
    else:
        name = title or "那件事"
    values = {"handle": handle, "name": name, "task_id": task_id, "title": title}

    def render(candidate):
        vals = dict(values)
        vals["name"] = candidate
        try:
            return template.format(**vals)
        except (KeyError, IndexError, ValueError, AttributeError, TypeError):
            vals = dict(values)
            vals["name"] = candidate
            return DEFAULT_BRIEF_TEMPLATE.format(**vals)

    line = render(name)
    if len(line) > BRIEF_MAX_CHARS and "{name}" in template:
        room = BRIEF_MAX_CHARS - len(render(""))
        if room < 0:
            room = 0
        if len(name) > room:
            name = name[:room]
        line = render(name)
    if len(line) > BRIEF_MAX_CHARS:
        line = line[:BRIEF_MAX_CHARS]
    return line
