"""Scheduler recurrence expansion: rule serialization and series exceptions."""

SERIAL_REFERENCE = r'''
"""Parse and serialize recurrence rules in a strict RRULE-like text format."""

from __future__ import annotations

import re

from .models import RecurrenceError, Rule
from .rules import validate_rule
from .timeutil import format_utc, parse_iso_ts

WEEKDAY_CODES = ("MO", "TU", "WE", "TH", "FR", "SA", "SU")
_WEEKDAY_INDEX = {code: index for index, code in enumerate(WEEKDAY_CODES)}
_ALLOWED_KEYS = ("FREQ", "INTERVAL", "BYDAY", "BYMONTHDAY", "COUNT", "UNTIL")
_COMPACT_UNTIL = re.compile(r"^(\d{4})(\d{2})(\d{2})T(\d{2})(\d{2})(\d{2})Z$")
_POSITIVE_INT = re.compile(r"^[0-9]+$")


def serialize_rule(rule):
    validate_rule(rule)
    parts = [f"FREQ={rule.freq}"]
    if rule.interval != 1:
        parts.append(f"INTERVAL={rule.interval}")
    if rule.weekdays is not None:
        parts.append(
            "BYDAY=" + ",".join(WEEKDAY_CODES[day] for day in sorted(rule.weekdays))
        )
    if rule.day_of_month is not None:
        parts.append(f"BYMONTHDAY={rule.day_of_month}")
    if rule.count is not None:
        parts.append(f"COUNT={rule.count}")
    if rule.until is not None:
        compact = format_utc(parse_iso_ts(rule.until)).replace("-", "").replace(":", "")
        parts.append(f"UNTIL={compact}")
    return ";".join(parts)


def _parse_positive_int(key, raw):
    if not _POSITIVE_INT.match(raw):
        raise RecurrenceError(f"{key} must be a positive integer")
    value = int(raw)
    if value < 1:
        raise RecurrenceError(f"{key} must be a positive integer")
    return value


def parse_rule(text):
    if not isinstance(text, str) or not text.strip():
        raise RecurrenceError("rule text must be a non-empty string")
    fields = {}
    for part in text.split(";"):
        if "=" not in part:
            raise RecurrenceError(f"invalid rule field: {part!r}")
        key, raw = part.split("=", 1)
        if not key or not raw:
            raise RecurrenceError(f"invalid rule field: {part!r}")
        if key not in _ALLOWED_KEYS:
            raise RecurrenceError(f"unknown rule field: {key}")
        if key in fields:
            raise RecurrenceError(f"duplicate rule field: {key}")
        fields[key] = raw
    if "FREQ" not in fields:
        raise RecurrenceError("FREQ is required")
    kwargs = {"freq": fields["FREQ"]}
    if "INTERVAL" in fields:
        kwargs["interval"] = _parse_positive_int("INTERVAL", fields["INTERVAL"])
    if "BYDAY" in fields:
        codes = fields["BYDAY"].split(",")
        weekdays = []
        for code in codes:
            if code not in _WEEKDAY_INDEX:
                raise RecurrenceError(f"invalid BYDAY code: {code!r}")
            weekdays.append(_WEEKDAY_INDEX[code])
        kwargs["weekdays"] = tuple(weekdays)
    if "BYMONTHDAY" in fields:
        kwargs["day_of_month"] = _parse_positive_int("BYMONTHDAY", fields["BYMONTHDAY"])
    if "COUNT" in fields:
        kwargs["count"] = _parse_positive_int("COUNT", fields["COUNT"])
    if "UNTIL" in fields:
        raw = fields["UNTIL"]
        match = _COMPACT_UNTIL.match(raw)
        if match:
            year, month, day, hour, minute, second = (int(x) for x in match.groups())
            # Validate via strict ISO parsing after assembly.
            iso = f"{year:04d}-{month:02d}-{day:02d}T{hour:02d}:{minute:02d}:{second:02d}Z"
            canonical = format_utc(parse_iso_ts(iso))
        else:
            canonical = format_utc(parse_iso_ts(raw))
        kwargs["until"] = canonical
    rule = Rule(**kwargs)
    validate_rule(rule)
    return rule
'''

SERIES_REFERENCE = r'''
"""Series expansion with exdate cancellations and occurrence overrides."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import timedelta, timezone

from .expand import expand_rule
from .models import Occurrence, RecurrenceError
from .timeutil import parse_iso_ts


@dataclass(frozen=True)
class Override:
    original_start: str
    new_start: str | None = None


def _utc(value):
    return parse_iso_ts(value).astimezone(timezone.utc)


def expand_series(
    start_iso,
    duration_minutes,
    rule,
    *,
    window_start=None,
    window_end=None,
    exdates=(),
    overrides=(),
):
    base = expand_rule(start_iso, duration_minutes, rule)
    if isinstance(exdates, (str, bytes)):
        raise RecurrenceError("exdates must be an iterable of timestamps")
    if isinstance(overrides, (str, bytes)):
        raise RecurrenceError("overrides must be an iterable of Override objects")
    try:
        exdates_list = list(exdates)
    except TypeError as exc:
        raise RecurrenceError("exdates must be an iterable") from exc
    try:
        overrides_list = list(overrides)
    except TypeError as exc:
        raise RecurrenceError("overrides must be an iterable") from exc
    exdate_instants = {_utc(item) for item in exdates_list}
    checked_overrides = []
    seen_original = set()
    for override in overrides_list:
        if not isinstance(override, Override):
            raise RecurrenceError("overrides must contain Override objects")
        original = _utc(override.original_start)
        if original in seen_original:
            raise RecurrenceError("duplicate override original_start")
        seen_original.add(original)
        moved = _utc(override.new_start) if override.new_start is not None else None
        checked_overrides.append((original, moved))

    by_start = {occ.start: occ for occ in base}
    remaining = {}
    for start, occ in by_start.items():
        if start in exdate_instants:
            continue
        remaining[start] = occ

    for original, moved in checked_overrides:
        if original not in remaining:
            raise RecurrenceError(f"override target not in series: {original.isoformat()}")
        occ = remaining.pop(original)
        if moved is None:
            continue
        new_end = moved + timedelta(minutes=duration_minutes)
        if moved in remaining:
            raise RecurrenceError(f"duplicate resulting start: {moved.isoformat()}")
        remaining[moved] = Occurrence(start=moved, end=new_end)

    result = sorted(remaining.values(), key=lambda item: item.start)
    if window_start is not None or window_end is not None:
        lower = _utc(window_start) if window_start is not None else None
        upper = _utc(window_end) if window_end is not None else None
        if lower is not None and upper is not None and lower > upper:
            raise RecurrenceError("window_start cannot be after window_end")
        result = [
            occ
            for occ in result
            if (lower is None or occ.start >= lower)
            and (upper is None or occ.start <= upper)
        ]
    return result
'''

SERIAL_BUGGY = (
    SERIAL_REFERENCE
    .replace(
        "def serialize_rule(rule):\n    validate_rule(rule)\n",
        "def serialize_rule(rule):\n",
    )
    .replace(
        '        parts.append(\n            "BYDAY=" + ",".join(WEEKDAY_CODES[day] for day in sorted(rule.weekdays))\n        )',
        '        parts.append("BYDAY=" + ",".join(WEEKDAY_CODES[day] for day in rule.weekdays))',
    )
    .replace(
        "        compact = format_utc(parse_iso_ts(rule.until)).replace(\"-\", \"\").replace(\":\", \"\")",
        "        compact = rule.until.replace(\"-\", \"\").replace(\":\", \"\")",
    )
    .replace(
        "        if key not in _ALLOWED_KEYS:\n            raise RecurrenceError(f\"unknown rule field: {key}\")\n",
        "",
    )
    .replace(
        "        if key in fields:\n            raise RecurrenceError(f\"duplicate rule field: {key}\")\n",
        "",
    )
    .replace(
        "    validate_rule(rule)\n    return rule",
        "    return rule",
    )
)

SERIES_BUGGY = (
    SERIES_REFERENCE
    .replace(
        "    base = expand_rule(start_iso, duration_minutes, rule)",
        "    base = expand_rule(\n        start_iso,\n        duration_minutes,\n        rule,\n        window_start=window_start,\n        window_end=window_end,\n    )",
    )
    .replace(
        "    exdate_instants = {_utc(item) for item in exdates_list}",
        "    exdate_instants = {parse_iso_ts(item).isoformat() for item in exdates_list}",
    )
    .replace(
        "        if start in exdate_instants:\n            continue",
        "        if start.isoformat() in exdate_instants:\n            continue",
    )
    .replace(
        "        if original not in remaining:\n            raise RecurrenceError(f\"override target not in series: {original.isoformat()}\")\n        occ = remaining.pop(original)\n        if moved is None:\n            continue\n        new_end = moved + timedelta(minutes=duration_minutes)\n        if moved in remaining:\n            raise RecurrenceError(f\"duplicate resulting start: {moved.isoformat()}\")",
        "        if original not in remaining:\n            continue\n        occ = remaining.pop(original)\n        if moved is None:\n            continue\n        new_end = occ.end",
    )
    .replace(
        "    result = sorted(remaining.values(), key=lambda item: item.start)\n    if window_start is not None or window_end is not None:\n        lower = _utc(window_start) if window_start is not None else None\n        upper = _utc(window_end) if window_end is not None else None\n        if lower is not None and upper is not None and lower > upper:\n            raise RecurrenceError(\"window_start cannot be after window_end\")\n        result = [\n            occ\n            for occ in result\n            if (lower is None or occ.start >= lower)\n            and (upper is None or occ.start <= upper)\n        ]\n    return result",
        "    result = sorted(remaining.values(), key=lambda item: item.start)\n    return result",
    )
)

TESTS = r'''

from recurrence.serial import parse_rule, serialize_rule
from recurrence.series import Override, expand_series


class RecurrenceExpansionTests(unittest.TestCase):
    def test_serialize_rule_canonical_output(self):
        self.assertEqual(
            serialize_rule(Rule("DAILY")),
            "FREQ=DAILY",
        )
        self.assertEqual(
            serialize_rule(Rule("WEEKLY", interval=2, weekdays=(2, 0), count=5)),
            "FREQ=WEEKLY;INTERVAL=2;BYDAY=MO,WE;COUNT=5",
        )
        self.assertEqual(
            serialize_rule(Rule("MONTHLY", day_of_month=31, until="2026-01-31T02:00:00+02:00")),
            "FREQ=MONTHLY;BYMONTHDAY=31;UNTIL=20260131T000000Z",
        )
        with self.assertRaises(RecurrenceError):
            serialize_rule(Rule("WEEKLY", weekdays=(0, 0)))

    def test_parse_rule_strict_and_roundtrip(self):
        rule = parse_rule("FREQ=WEEKLY;BYDAY=WE,MO;INTERVAL=2;COUNT=3")
        self.assertEqual(rule, Rule("WEEKLY", interval=2, weekdays=(2, 0), count=3))
        self.assertEqual(
            serialize_rule(rule),
            "FREQ=WEEKLY;INTERVAL=2;BYDAY=MO,WE;COUNT=3",
        )
        parsed_until = parse_rule("FREQ=DAILY;UNTIL=20260131T020000Z")
        self.assertEqual(parsed_until.until, "2026-01-31T02:00:00Z")
        parsed_offset = parse_rule("FREQ=DAILY;UNTIL=2026-01-31T02:00:00+02:00")
        self.assertEqual(parsed_offset.until, "2026-01-31T00:00:00Z")

    def test_parse_rule_rejects_malformed_text(self):
        for text in [
            "",
            "FREQ=DAILY;FREQ=WEEKLY",
            "FREQ=DAILY;BAD=1",
            "INTERVAL=2",
            "FREQ=DAILY;INTERVAL=0",
            "FREQ=DAILY;INTERVAL=01x",
            "FREQ=WEEKLY;BYDAY=XX",
            "FREQ=DAILY;BYDAY=MO",
            "FREQ=MONTHLY;BYMONTHDAY=0",
            "FREQ=DAILY;COUNT=2;UNTIL=2026-01-01T00:00:00Z",
            "FREQ=DAILY;COUNT=+2",
            "FREQ=DAILY;=",
        ]:
            with self.assertRaises(RecurrenceError):
                parse_rule(text)

    def test_expand_series_exdate_cancellation_and_moves(self):
        rule = Rule("DAILY", count=3)
        result = expand_series(
            "2026-01-01T09:00:00Z",
            60,
            rule,
            exdates=["2026-01-02T09:00:00Z", "2026-01-02T11:00:00+02:00"],
            overrides=[
                Override("2026-01-03T09:00:00Z", "2026-01-05T08:30:00Z"),
            ],
        )
        self.assertEqual(
            [(format_utc(o.start), format_utc(o.end)) for o in result],
            [
                ("2026-01-01T09:00:00Z", "2026-01-01T10:00:00Z"),
                ("2026-01-05T08:30:00Z", "2026-01-05T09:30:00Z"),
            ],
        )

    def test_expand_series_cancel_override_and_duplicate_result(self):
        rule = Rule("DAILY", count=3)
        result = expand_series(
            "2026-01-01T00:00:00Z",
            30,
            rule,
            overrides=[Override("2026-01-02T00:00:00Z")],
        )
        self.assertEqual(
            [format_utc(o.start) for o in result],
            ["2026-01-01T00:00:00Z", "2026-01-03T00:00:00Z"],
        )
        with self.assertRaises(RecurrenceError):
            expand_series(
                "2026-01-01T00:00:00Z",
                30,
                rule,
                overrides=[Override("2026-01-02T00:00:00Z", "2026-01-01T00:00:00Z")],
            )
        with self.assertRaises(RecurrenceError):
            expand_series(
                "2026-01-01T00:00:00Z",
                30,
                rule,
                overrides=[Override("2026-01-02T00:00:00Z", "2026-01-02T00:00:00Z"), Override("2026-01-02T00:00:00Z")],
            )

    def test_expand_series_window_and_override_edges(self):
        rule = Rule("DAILY", count=3)
        with self.assertRaises(RecurrenceError):
            expand_series(
                "2026-01-01T00:00:00Z",
                30,
                rule,
                overrides=[Override("2026-01-09T00:00:00Z", "2026-01-01T00:00:00Z")],
            )
        result = expand_series(
            "2026-01-01T00:00:00Z",
            30,
            rule,
            window_start="2026-01-02T00:00:00Z",
            window_end="2026-01-03T00:00:00Z",
            overrides=[Override("2026-01-01T00:00:00Z", "2026-01-02T06:00:00Z")],
        )
        self.assertEqual(
            [format_utc(o.start) for o in result],
            ["2026-01-02T00:00:00Z", "2026-01-02T06:00:00Z", "2026-01-03T00:00:00Z"],
        )
        with self.assertRaises(RecurrenceError):
            expand_series(
                "2026-01-01T00:00:00Z",
                30,
                rule,
                window_start="2026-01-05T00:00:00Z",
                window_end="2026-01-01T00:00:00Z",
            )

    def test_expand_series_validation_and_exdate_offsets(self):
        rule = Rule("DAILY", count=2)
        with self.assertRaises(RecurrenceError):
            expand_series("2026-01-01T00:00:00Z", 30, rule, exdates="2026-01-01T00:00:00Z")
        with self.assertRaises(RecurrenceError):
            expand_series("2026-01-01T00:00:00Z", 30, rule, overrides="bad")
        with self.assertRaises(RecurrenceError):
            expand_series("2026-01-01T00:00:00Z", 30, rule, overrides=[object()])
        with self.assertRaises(RecurrenceError):
            expand_series("2026-01-01T00:00:00Z", 30, rule, exdates=["naive"])
        result = expand_series(
            "2026-01-01T00:00:00Z",
            30,
            rule,
            exdates=["2026-01-01T02:00:00+02:00"],
        )
        self.assertEqual([format_utc(o.start) for o in result], ["2026-01-02T00:00:00Z"])
        with self.assertRaises(RecurrenceError):
            expand_series("2026-01-01T00:00:00Z", 30, Rule("DAILY"))
'''

HIDDEN = r'''

from recurrence.serial import parse_rule, serialize_rule
from recurrence.series import Override, expand_series


def check_serialize_and_parse_roundtrip_edges():
    cases = [
        Rule("DAILY", interval=1),
        Rule("DAILY", interval=9, until="2026-02-01T01:30:00+02:00"),
        Rule("WEEKLY", weekdays=(5, 1, 3), count=7),
        Rule("MONTHLY", day_of_month=15, until="2026-03-01T00:00:00Z"),
        Rule("MONTHLY", interval=3, day_of_month=31, count=1),
    ]
    for rule in cases:
        text = serialize_rule(rule)
        parsed = parse_rule(text)
        assert serialize_rule(parsed) == text, (text, serialize_rule(parsed))
        validate_rule(parsed)
    assert serialize_rule(Rule("WEEKLY", weekdays=(5, 1, 3), count=7)) == (
        "FREQ=WEEKLY;BYDAY=TU,TH,SA;COUNT=7"
    )
    return "serialize/parse roundtrip"


def check_parse_rule_rejects_duplicates_unknown_and_bad_values():
    bad = [
        "FREQ=DAILY;INTERVAL=2;INTERVAL=3",
        "FREQ=DAILY;FOO=1",
        "FREQ=daily",
        "FREQ=WEEKLY;BYDAY=MO,MO",
        "FREQ=WEEKLY;BYDAY=",
        "FREQ=MONTHLY;BYMONTHDAY=32",
        "FREQ=DAILY;COUNT=-1",
        "FREQ=DAILY;UNTIL=2026-01-01T00:00:00",
        "FREQ=DAILY;UNTIL=20260101T000000",
        "FREQ=DAILY;UNTIL=bad",
        "FREQ=DAILY;",
        "FREQ=DAILY;COUNT",
        "FREQ=DAILY=1",
    ]
    for text in bad:
        try:
            parse_rule(text)
        except RecurrenceError:
            continue
        raise AssertionError(f"expected rejection for {text!r}")
    try:
        serialize_rule(Rule("DAILY", interval=0))
    except RecurrenceError:
        pass
    else:
        raise AssertionError("serialize accepted invalid rule")
    return "parse validation"


def check_series_exdates_offsets_and_moved_end():
    rule = Rule("DAILY", count=4)
    result = expand_series(
        "2026-01-01T09:00:00Z",
        90,
        rule,
        exdates=["2026-01-02T11:00:00+02:00"],
        overrides=[
            Override("2026-01-04T11:00:00+02:00", "2026-01-06T10:00:00+03:00"),
        ],
    )
    assert [(format_utc(o.start), format_utc(o.end)) for o in result] == [
        ("2026-01-01T09:00:00Z", "2026-01-01T10:30:00Z"),
        ("2026-01-03T09:00:00Z", "2026-01-03T10:30:00Z"),
        ("2026-01-06T07:00:00Z", "2026-01-06T08:30:00Z"),
    ], result
    return "series exdates offsets and moved end"


def check_series_window_filtering_after_overrides():
    rule = Rule("DAILY", count=3)
    result = expand_series(
        "2026-01-01T00:00:00Z",
        45,
        rule,
        window_start="2026-01-02T00:00:00Z",
        window_end="2026-01-02T23:59:59Z",
        overrides=[
            Override("2026-01-01T00:00:00Z", "2026-01-02T12:00:00Z"),
            Override("2026-01-03T00:00:00Z", "2026-01-04T00:00:00Z"),
        ],
    )
    assert [format_utc(o.start) for o in result] == [
        "2026-01-02T00:00:00Z",
        "2026-01-02T12:00:00Z",
    ], result
    assert format_utc(result[1].end) == "2026-01-02T12:45:00Z", result
    try:
        expand_series(
            "2026-01-01T00:00:00Z",
            30,
            rule,
            window_start="2026-01-02T00:00:00Z",
            window_end="2026-01-01T00:00:00Z",
        )
    except RecurrenceError:
        pass
    else:
        raise AssertionError("invalid window accepted")
    return "window filtering after overrides"


def check_series_overrides_validation_and_duplicates():
    rule = Rule("DAILY", count=3)
    for kwargs in [
        {"overrides": [Override("2026-01-09T00:00:00Z")]},
        {"overrides": [Override("2026-01-01T00:00:00Z", "2026-01-02T00:00:00Z"), Override("2026-01-02T00:00:00Z")]},
        {"overrides": [Override("2026-01-01T00:00:00Z"), Override("2026-01-01T00:00:00Z")]},
        {"overrides": [Override("2026-01-01T00:00:00Z", "2026-01-01T00:00:00Z"), Override("2026-01-02T00:00:00Z", "2026-01-01T00:00:00Z")]},
    ]:
        try:
            expand_series("2026-01-01T00:00:00Z", 30, rule, **kwargs)
        except RecurrenceError:
            continue
        raise AssertionError(f"expected override rejection for {kwargs!r}")
    result = expand_series(
        "2026-01-01T00:00:00Z",
        30,
        rule,
        overrides=[Override("2026-01-02T00:00:00Z")],
    )
    assert [format_utc(o.start) for o in result] == [
        "2026-01-01T00:00:00Z",
        "2026-01-03T00:00:00Z",
    ], result
    return "override validation and cancellation"


def check_series_iterable_validation_and_unbounded():
    rule = Rule("DAILY", count=2)
    for exdates, overrides in [("2026-01-01T00:00:00Z", ()), ((), "bad"), (5, ())]:
        try:
            expand_series(
                "2026-01-01T00:00:00Z",
                30,
                rule,
                exdates=exdates,
                overrides=overrides,
            )
        except RecurrenceError:
            continue
        raise AssertionError(f"expected iterable rejection for {exdates!r}/{overrides!r}")
    try:
        expand_series("2026-01-01T00:00:00Z", 30, Rule("DAILY"))
    except RecurrenceError:
        pass
    else:
        raise AssertionError("unbounded series accepted")
    return "iterable and unbounded validation"
'''

EXTENSION = {
    "files": {
        "recurrence/serial.py": SERIAL_BUGGY,
        "recurrence/series.py": SERIES_BUGGY,
    },
    "reference_files": {
        "recurrence/serial.py": SERIAL_REFERENCE,
        "recurrence/series.py": SERIES_REFERENCE,
    },
    "tests": TESTS,
    "hidden_checks": {"recurrence_hidden.py": HIDDEN},
    "objective": (
        "serial.serialize_rule validates rule and serializes canonical text in fixed field order FREQ, INTERVAL "
        "(omitted when 1), BYDAY (sorted weekday codes MO..SU), BYMONTHDAY, COUNT, UNTIL (compact YYYYMMDDTHHMMSSZ "
        "normalized to UTC from offset until); serial.parse_rule strictly parses semicolon KEY=VALUE fields, rejecting "
        "missing/empty fields, unknown keys, duplicates, malformed positive ints, invalid BYDAY codes, and returns a "
        "validated Rule with canonical UTC extended until (accepting compact UTC or aware ISO); series.expand_series "
        "expands a bounded rule, validates iterables and Override objects (original_start/new_start aware, duplicate "
        "original rejected, override target must exist after exdate cancellation, moved start keeps duration, duplicate "
        "resulting starts rejected, exdates match by UTC instant), applies exdates/overrides before inclusive window "
        "filtering, and returns Occurrences sorted by start."
    ),
}
