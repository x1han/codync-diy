"""Scenario 2 repository: recurrence rule expansion."""

REPO = {
    "name": "recurrence",
    "package": "recurrence",
    "task_id": "medium-scheduler-recurrence",
    "title": "Fix recurrence validation, expansion, and UTC formatting",
    "objective": (
        "Fix the recurrence package. timeutil.parse_iso_ts accepts only timezone-aware ISO timestamps "
        "(Z or +/-HH:MM) and raises RecurrenceError for naive/invalid values; format_utc formats an aware "
        "datetime in UTC as YYYY-MM-DDTHH:MM:SSZ. Rule has freq in DAILY/WEEKLY/MONTHLY (exact uppercase), "
        "interval a positive non-bool integer (default 1), optional count positive non-bool integer, optional "
        "until timezone-aware ISO string, weekdays only for WEEKLY (collection of unique non-bool ints 0..6 "
        "with 0=Monday), and day_of_month only for MONTHLY (non-bool int 1..31). count and until are mutually "
        "exclusive; any invalid field raises RecurrenceError. expand_rule(start_iso, duration_minutes, rule, "
        "window_start=None, window_end=None) validates duration_minutes as positive non-bool int, start/window "
        "timestamps, and rule; window_start > window_end is invalid; if count/until/window_end are all absent "
        "it raises RecurrenceError (unbounded). Series generation starts at start: DAILY advances by interval "
        "days preserving local time/offset; WEEKLY considers dates at start's local time whose weekday is in "
        "weekdays (default: start weekday) and whose week index floor((date-start_date).days/7) is divisible "
        "by interval, starting at the start instant; MONTHLY advances k*interval months using day_of_month "
        "(default start day) clamped to the target month's last day, skipping candidates before start. until "
        "is inclusive on the UTC-start instant; count limits total series occurrences (before window "
        "filtering). Returned occurrences have start/end normalized to UTC datetimes with end = start + "
        "duration, sorted ascending, filtered to window_start <= start <= window_end (both inclusive; either "
        "bound optional). format.format_occurrence returns {start,end} formatted canonical UTC; "
        "format_occurrences maps a list; total_duration_minutes sums whole minutes. next_occurrence(start_iso, "
        "duration_minutes, rule, after_iso, inclusive=False) returns the first series occurrence whose UTC "
        "start is strictly after after_iso (or at/after when inclusive=True), or None; it works with bounded "
        "or unbounded rules. Do not modify any file under tests/."
    ),
    "files": {
        ".gitignore": r'''
__pycache__/
*.pyc
.pytest_cache/
''',
        "README.md": r'''
# recurrence

Calendar recurrence expansion (daily/weekly/monthly) with UTC normalization.

Acceptance command: `python3 -m unittest discover -s tests`
''',
        "recurrence/__init__.py": r'''
from .expand import expand_rule, next_occurrence
from .format import format_occurrence, format_occurrences, total_duration_minutes
from .models import Occurrence, RecurrenceError, Rule
from .rules import validate_rule
from .timeutil import format_utc, parse_iso_ts

__all__ = [
    "Occurrence",
    "RecurrenceError",
    "Rule",
    "expand_rule",
    "format_occurrence",
    "format_occurrences",
    "format_utc",
    "next_occurrence",
    "parse_iso_ts",
    "total_duration_minutes",
    "validate_rule",
]
''',
        "recurrence/models.py": r'''
"""Recurrence models."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime


class RecurrenceError(ValueError):
    """Raised when a recurrence rule or window is invalid."""


@dataclass(frozen=True)
class Rule:
    freq: str
    interval: int = 1
    weekdays: tuple | None = None
    day_of_month: int | None = None
    count: int | None = None
    until: str | None = None


@dataclass(frozen=True)
class Occurrence:
    start: datetime
    end: datetime
''',
        "recurrence/timeutil.py": r'''
"""Timestamp helpers."""

from __future__ import annotations

import datetime as _dt

from .models import RecurrenceError


def parse_iso_ts(value):
    if not isinstance(value, str):
        raise RecurrenceError(f"invalid timestamp: {value!r}")
    try:
        return _dt.datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError as exc:
        raise RecurrenceError(f"invalid timestamp: {value!r}") from exc


def format_utc(value):
    return value.isoformat().replace("+00:00", "Z")
''',
        "recurrence/rules.py": r'''
"""Rule validation helpers."""

from __future__ import annotations

import datetime as _dt

from .models import RecurrenceError
from .timeutil import parse_iso_ts


def validate_rule(rule):
    if not isinstance(rule, Rule):
        raise RecurrenceError("expected Rule")
    if rule.freq not in ("DAILY", "WEEKLY", "MONTHLY"):
        raise RecurrenceError("invalid frequency")
    if rule.interval < 1:
        raise RecurrenceError("interval must be positive")
    if rule.count is not None and rule.count < 1:
        raise RecurrenceError("count must be positive")
    if rule.until is not None:
        parse_iso_ts(rule.until)
    return rule


def start_local(start_iso):
    start = parse_iso_ts(start_iso)
    return start


def month_bounds(year, month):
    if month == 12:
        return year, 1
    return year, month + 1


def weekday_set(rule, start):
    if rule.weekdays is None:
        return {start.weekday()}
    return set(rule.weekdays)


def days_in_month(year, month):
    return 30
''',
        "recurrence/expand.py": r'''
"""Recurrence expansion."""

from __future__ import annotations

import datetime as _dt

from .models import Occurrence, RecurrenceError, Rule
from .rules import days_in_month, start_local, validate_rule, weekday_set
from .timeutil import parse_iso_ts


def _generate(start, duration_minutes, rule):
    freq = rule.freq
    index = 0
    while True:
        if freq == "DAILY":
            candidate = start + _dt.timedelta(days=index)
        elif freq == "WEEKLY":
            candidate = start + _dt.timedelta(weeks=index)
        else:
            month = start.month + index
            year = start.year + (month - 1) // 12
            month = (month - 1) % 12 + 1
            candidate = start.replace(year=year, month=month)
        if rule.count is not None and index >= rule.count:
            return
        if rule.until is not None and candidate > parse_iso_ts(rule.until):
            return
        start_utc = candidate.astimezone(_dt.timezone.utc)
        yield Occurrence(
            start=start_utc,
            end=start_utc + _dt.timedelta(minutes=duration_minutes),
        )
        index += 1


def expand_rule(
    start_iso,
    duration_minutes,
    rule,
    window_start=None,
    window_end=None,
):
    validate_rule(rule)
    start = start_local(start_iso)
    window_s = parse_iso_ts(window_start) if window_start is not None else None
    window_e = parse_iso_ts(window_end) if window_end is not None else None
    if window_s is not None and window_e is not None and window_s > window_e:
        raise RecurrenceError("window_start after window_end")
    result = []
    for occurrence in _generate(start, duration_minutes, rule):
        if window_s is not None and occurrence.start < window_s.astimezone(_dt.timezone.utc):
            continue
        if window_e is not None and occurrence.start > window_e.astimezone(_dt.timezone.utc):
            break
        result.append(occurrence)
    return result


def next_occurrence(start_iso, duration_minutes, rule, after_iso, inclusive=False):
    validate_rule(rule)
    start = start_local(start_iso)
    after = parse_iso_ts(after_iso).astimezone(_dt.timezone.utc)
    for occurrence in _generate(start, duration_minutes, rule):
        if occurrence.start > after or (inclusive and occurrence.start == after):
            return occurrence
    return None
''',
        "recurrence/format.py": r'''
"""Occurrence formatting helpers."""

from __future__ import annotations

from .timeutil import format_utc


def format_occurrence(occurrence):
    return {
        "start": format_utc(occurrence.start),
        "end": format_utc(occurrence.end),
    }


def format_occurrences(occurrences):
    return [format_occurrence(occurrence) for occurrence in occurrences]


def total_duration_minutes(occurrences):
    total = 0
    for occurrence in occurrences:
        total += int((occurrence.end - occurrence.start).total_seconds() / 60)
    return total
''',
        "tests/test_recurrence.py": r'''
import unittest
from datetime import datetime, timezone

from recurrence import (
    Occurrence,
    RecurrenceError,
    Rule,
    expand_rule,
    format_occurrence,
    format_occurrences,
    format_utc,
    next_occurrence,
    parse_iso_ts,
    total_duration_minutes,
    validate_rule,
)


class ValidationTests(unittest.TestCase):
    def test_parse_and_format_require_timezone(self):
        parsed = parse_iso_ts("2026-01-01T02:00:00+02:00")
        self.assertEqual(format_utc(parsed), "2026-01-01T00:00:00Z")
        with self.assertRaises(RecurrenceError):
            parse_iso_ts("2026-01-01T00:00:00")
        with self.assertRaises(RecurrenceError):
            parse_iso_ts("bad")

    def test_rule_validation_fields(self):
        validate_rule(Rule("DAILY"))
        validate_rule(Rule("WEEKLY", 2, (0, 2, 4), count=3))
        validate_rule(Rule("MONTHLY", 1, day_of_month=31, until="2026-12-31T00:00:00Z"))
        bad_rules = [
            Rule("HOURLY"),
            Rule("DAILY", 0),
            Rule("DAILY", True),
            Rule("DAILY", count=0),
            Rule("DAILY", count=2, until="2026-12-31T00:00:00Z"),
            Rule("DAILY", weekdays=(0,)),
            Rule("WEEKLY", weekdays=(7,)),
            Rule("WEEKLY", weekdays=(0, 0)),
            Rule("WEEKLY", weekdays=()),
            Rule("WEEKLY", day_of_month=1),
            Rule("MONTHLY", day_of_month=0),
            Rule("MONTHLY", day_of_month=32),
            Rule("DAILY", until="2026-01-01T00:00:00"),
        ]
        for rule in bad_rules:
            with self.assertRaises(RecurrenceError):
                validate_rule(rule)

    def test_expand_window_and_duration_validation(self):
        with self.assertRaises(RecurrenceError):
            expand_rule("2026-01-01T00:00:00Z", 0, Rule("DAILY", count=1))
        with self.assertRaises(RecurrenceError):
            expand_rule("2026-01-01T00:00:00Z", 30, Rule("DAILY", count=1), window_start="2026-01-03T00:00:00Z", window_end="2026-01-02T00:00:00Z")
        with self.assertRaises(RecurrenceError):
            expand_rule("2026-01-01T00:00:00Z", 30, Rule("DAILY"))
        with self.assertRaises(RecurrenceError):
            expand_rule("2026-01-01T00:00:00Z", True, Rule("DAILY", count=1))


class DailyTests(unittest.TestCase):
    def test_daily_interval_count_and_until(self):
        occs = expand_rule("2026-01-01T09:00:00Z", 30, Rule("DAILY", 2, count=3))
        self.assertEqual(
            format_occurrences(occs),
            [
                {"start": "2026-01-01T09:00:00Z", "end": "2026-01-01T09:30:00Z"},
                {"start": "2026-01-03T09:00:00Z", "end": "2026-01-03T09:30:00Z"},
                {"start": "2026-01-05T09:00:00Z", "end": "2026-01-05T09:30:00Z"},
            ],
        )
        occs = expand_rule(
            "2026-01-01T09:00:00Z",
            15,
            Rule("DAILY", until="2026-01-03T09:00:00Z"),
        )
        self.assertEqual(len(occs), 3)
        self.assertEqual(occs[-1].start, datetime(2026, 1, 3, 9, 0, tzinfo=timezone.utc))

    def test_daily_window_inclusive_both_ends(self):
        occs = expand_rule(
            "2026-01-01T00:00:00Z",
            60,
            Rule("DAILY", count=10),
            window_start="2026-01-03T00:00:00Z",
            window_end="2026-01-05T00:00:00Z",
        )
        self.assertEqual(
            [format_utc(occ.start) for occ in occs],
            [
                "2026-01-03T00:00:00Z",
                "2026-01-04T00:00:00Z",
                "2026-01-05T00:00:00Z",
            ],
        )

    def test_daily_until_before_start_is_empty(self):
        occs = expand_rule(
            "2026-01-10T00:00:00Z",
            5,
            Rule("DAILY", until="2026-01-09T00:00:00Z"),
        )
        self.assertEqual(occs, [])


class WeeklyTests(unittest.TestCase):
    def test_weekly_default_weekday_and_interval(self):
        occs = expand_rule(
            "2026-01-01T08:00:00Z",
            30,
            Rule("WEEKLY", 2, count=3),
        )
        self.assertEqual(
            [format_utc(occ.start) for occ in occs],
            [
                "2026-01-01T08:00:00Z",
                "2026-01-15T08:00:00Z",
                "2026-01-29T08:00:00Z",
            ],
        )

    def test_weekly_multiple_weekdays_inclusive_week_bucket(self):
        occs = expand_rule(
            "2026-01-01T08:00:00Z",
            30,
            Rule("WEEKLY", weekdays=(0, 2, 4), count=4),
        )
        self.assertEqual(
            [format_utc(occ.start) for occ in occs],
            [
                "2026-01-02T08:00:00Z",
                "2026-01-05T08:00:00Z",
                "2026-01-07T08:00:00Z",
                "2026-01-09T08:00:00Z",
            ],
        )

    def test_weekly_interval_two_with_weekdays(self):
        occs = expand_rule(
            "2026-01-05T08:00:00Z",
            10,
            Rule("WEEKLY", 2, weekdays=(0, 4), count=4),
        )
        self.assertEqual(
            [format_utc(occ.start) for occ in occs],
            [
                "2026-01-05T08:00:00Z",
                "2026-01-09T08:00:00Z",
                "2026-01-19T08:00:00Z",
                "2026-01-23T08:00:00Z",
            ],
        )


class MonthlyTests(unittest.TestCase):
    def test_monthly_clamps_to_month_end(self):
        occs = expand_rule(
            "2026-01-31T12:00:00Z",
            45,
            Rule("MONTHLY", count=4),
        )
        self.assertEqual(
            [format_utc(occ.start) for occ in occs],
            [
                "2026-01-31T12:00:00Z",
                "2026-02-28T12:00:00Z",
                "2026-03-31T12:00:00Z",
                "2026-04-30T12:00:00Z",
            ],
        )

    def test_monthly_leap_year_february(self):
        occs = expand_rule(
            "2024-01-31T00:00:00Z",
            30,
            Rule("MONTHLY", count=3),
        )
        self.assertEqual(
            [format_utc(occ.start) for occ in occs],
            [
                "2024-01-31T00:00:00Z",
                "2024-02-29T00:00:00Z",
                "2024-03-31T00:00:00Z",
            ],
        )

    def test_monthly_day_of_month_skips_before_start(self):
        occs = expand_rule(
            "2026-01-15T00:00:00Z",
            30,
            Rule("MONTHLY", day_of_month=1, count=2),
        )
        self.assertEqual(
            [format_utc(occ.start) for occ in occs],
            ["2026-02-01T00:00:00Z", "2026-03-01T00:00:00Z"],
        )

    def test_monthly_interval_and_until(self):
        occs = expand_rule(
            "2026-01-31T00:00:00Z",
            30,
            Rule("MONTHLY", 2, until="2026-05-31T00:00:00Z"),
        )
        self.assertEqual(
            [format_utc(occ.start) for occ in occs],
            [
                "2026-01-31T00:00:00Z",
                "2026-03-31T00:00:00Z",
                "2026-05-31T00:00:00Z",
            ],
        )


class TimezoneAndFormatTests(unittest.TestCase):
    def test_offset_preserved_and_utc_output(self):
        occs = expand_rule(
            "2026-01-01T23:30:00-02:00",
            30,
            Rule("DAILY", count=2),
        )
        self.assertEqual(
            [format_utc(occ.start) for occ in occs],
            ["2026-01-02T01:30:00Z", "2026-01-03T01:30:00Z"],
        )
        self.assertEqual(occs[0].start.tzinfo, timezone.utc)
        self.assertEqual(occs[0].end, datetime(2026, 1, 2, 2, 0, tzinfo=timezone.utc))

    def test_next_occurrence_and_format_helpers(self):
        rule = Rule("DAILY", 2, count=3)
        first = next_occurrence(
            "2026-01-01T00:00:00Z", 30, rule, "2026-01-02T12:00:00Z"
        )
        self.assertEqual(first.start, datetime(2026, 1, 3, 0, 0, tzinfo=timezone.utc))
        exact = next_occurrence(
            "2026-01-01T00:00:00Z", 30, rule, "2026-01-03T00:00:00Z", inclusive=True
        )
        self.assertEqual(exact, first)
        self.assertIsNone(
            next_occurrence("2026-01-01T00:00:00Z", 30, rule, "2026-01-05T00:00:00Z")
        )
        self.assertEqual(
            format_occurrence(first),
            {"start": "2026-01-03T00:00:00Z", "end": "2026-01-03T00:30:00Z"},
        )
        self.assertEqual(total_duration_minutes([first, first]), 60)


if __name__ == "__main__":
    unittest.main()
''',
    },
    "reference_files": {
        "recurrence/timeutil.py": r'''
"""Timestamp helpers."""

from __future__ import annotations

import datetime as _dt

from .models import RecurrenceError


def parse_iso_ts(value):
    if not isinstance(value, str):
        raise RecurrenceError(f"invalid timestamp: {value!r}")
    try:
        parsed = _dt.datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError as exc:
        raise RecurrenceError(f"invalid timestamp: {value!r}") from exc
    if parsed.tzinfo is None:
        raise RecurrenceError(f"timestamp must include timezone: {value!r}")
    return parsed


def format_utc(value):
    if not isinstance(value, _dt.datetime) or value.tzinfo is None:
        raise RecurrenceError("format_utc requires an aware datetime")
    return value.astimezone(_dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
''',
        "recurrence/rules.py": r'''
"""Rule validation helpers."""

from __future__ import annotations

import calendar

from .models import RecurrenceError, Rule
from .timeutil import parse_iso_ts


def _is_int(value):
    return isinstance(value, int) and not isinstance(value, bool)


def validate_rule(rule):
    if not isinstance(rule, Rule):
        raise RecurrenceError("expected Rule")
    if rule.freq not in ("DAILY", "WEEKLY", "MONTHLY"):
        raise RecurrenceError("invalid frequency")
    if not _is_int(rule.interval) or rule.interval < 1:
        raise RecurrenceError("interval must be a positive integer")
    if rule.count is not None and (not _is_int(rule.count) or rule.count < 1):
        raise RecurrenceError("count must be a positive integer")
    if rule.until is not None:
        if rule.count is not None:
            raise RecurrenceError("count and until are mutually exclusive")
        parse_iso_ts(rule.until)
    if rule.weekdays is not None:
        if rule.freq != "WEEKLY":
            raise RecurrenceError("weekdays are only valid for WEEKLY rules")
        if not isinstance(rule.weekdays, (list, tuple, set)):
            raise RecurrenceError("weekdays must be a collection of integers")
        seen = set()
        for day in rule.weekdays:
            if not _is_int(day) or not 0 <= day <= 6:
                raise RecurrenceError("weekday must be an integer in [0, 6]")
            if day in seen:
                raise RecurrenceError("weekdays must be unique")
            seen.add(day)
        if not seen:
            raise RecurrenceError("weekdays cannot be empty")
    if rule.day_of_month is not None:
        if rule.freq != "MONTHLY":
            raise RecurrenceError("day_of_month is only valid for MONTHLY rules")
        if not _is_int(rule.day_of_month) or not 1 <= rule.day_of_month <= 31:
            raise RecurrenceError("day_of_month must be an integer in [1, 31]")
    return rule


def start_local(start_iso):
    return parse_iso_ts(start_iso)


def weekday_set(rule, start):
    if rule.weekdays is None:
        return {start.weekday()}
    return {int(day) for day in rule.weekdays}


def days_in_month(year, month):
    return calendar.monthrange(year, month)[1]
''',
        "recurrence/expand.py": r'''
"""Recurrence expansion."""

from __future__ import annotations

import datetime as _dt

from .models import Occurrence, RecurrenceError, Rule
from .rules import _is_int, days_in_month, start_local, validate_rule, weekday_set
from .timeutil import parse_iso_ts

UTC = _dt.timezone.utc


def _month_candidate(start, index, rule):
    total = (start.year - 1) * 12 + (start.month - 1) + index * rule.interval
    year = total // 12 + 1
    month = total % 12 + 1
    desired = rule.day_of_month if rule.day_of_month is not None else start.day
    day = min(desired, days_in_month(year, month))
    return _dt.datetime(
        year,
        month,
        day,
        start.hour,
        start.minute,
        start.second,
        start.microsecond,
        tzinfo=start.tzinfo,
    )


def _iter_series(start, duration_minutes, rule):
    until = parse_iso_ts(rule.until).astimezone(UTC) if rule.until is not None else None
    emitted = 0
    if rule.freq == "DAILY":
        index = 0
        while True:
            if rule.count is not None and emitted >= rule.count:
                return
            candidate = start + _dt.timedelta(days=index * rule.interval)
            index += 1
            candidate_utc = candidate.astimezone(UTC)
            if until is not None and candidate_utc > until:
                return
            emitted += 1
            yield Occurrence(
                start=candidate_utc,
                end=candidate_utc + _dt.timedelta(minutes=duration_minutes),
            )
    elif rule.freq == "WEEKLY":
        weekdays = weekday_set(rule, start)
        start_date = start.date()
        day_index = 0
        while True:
            if rule.count is not None and emitted >= rule.count:
                return
            candidate_date = start_date + _dt.timedelta(days=day_index)
            week_index = day_index // 7
            day_index += 1
            if candidate_date.weekday() not in weekdays:
                continue
            if week_index % rule.interval != 0:
                continue
            candidate = _dt.datetime.combine(candidate_date, start.timetz())
            candidate_utc = candidate.astimezone(UTC)
            if until is not None and candidate_utc > until:
                return
            emitted += 1
            yield Occurrence(
                start=candidate_utc,
                end=candidate_utc + _dt.timedelta(minutes=duration_minutes),
            )
    else:
        index = 0
        while True:
            if rule.count is not None and emitted >= rule.count:
                return
            candidate = _month_candidate(start, index, rule)
            index += 1
            candidate_utc = candidate.astimezone(UTC)
            if candidate_utc < start.astimezone(UTC):
                continue
            if until is not None and candidate_utc > until:
                return
            emitted += 1
            yield Occurrence(
                start=candidate_utc,
                end=candidate_utc + _dt.timedelta(minutes=duration_minutes),
            )


def expand_rule(
    start_iso,
    duration_minutes,
    rule,
    window_start=None,
    window_end=None,
):
    validate_rule(rule)
    if not _is_int(duration_minutes) or duration_minutes <= 0:
        raise RecurrenceError("duration_minutes must be a positive integer")
    start = start_local(start_iso)
    window_s = parse_iso_ts(window_start) if window_start is not None else None
    window_e = parse_iso_ts(window_end) if window_end is not None else None
    if window_s is not None and window_e is not None and window_s > window_e:
        raise RecurrenceError("window_start after window_end")
    if rule.count is None and rule.until is None and window_e is None:
        raise RecurrenceError("expansion requires count, until, or window_end")
    ws_utc = window_s.astimezone(UTC) if window_s is not None else None
    we_utc = window_e.astimezone(UTC) if window_e is not None else None
    result = []
    for occurrence in _iter_series(start, duration_minutes, rule):
        if we_utc is not None and occurrence.start > we_utc:
            break
        if ws_utc is not None and occurrence.start < ws_utc:
            continue
        result.append(occurrence)
    return result


def next_occurrence(start_iso, duration_minutes, rule, after_iso, inclusive=False):
    validate_rule(rule)
    if not _is_int(duration_minutes) or duration_minutes <= 0:
        raise RecurrenceError("duration_minutes must be a positive integer")
    start = start_local(start_iso)
    after = parse_iso_ts(after_iso).astimezone(UTC)
    for occurrence in _iter_series(start, duration_minutes, rule):
        if occurrence.start > after or (inclusive and occurrence.start == after):
            return occurrence
    return None
''',
        "recurrence/format.py": r'''
"""Occurrence formatting helpers."""

from __future__ import annotations

from .models import RecurrenceError
from .timeutil import format_utc


def format_occurrence(occurrence):
    return {
        "start": format_utc(occurrence.start),
        "end": format_utc(occurrence.end),
    }


def format_occurrences(occurrences):
    return [format_occurrence(occurrence) for occurrence in occurrences]


def total_duration_minutes(occurrences):
    total_seconds = 0
    for occurrence in occurrences:
        delta = occurrence.end - occurrence.start
        if delta.total_seconds() < 0:
            raise RecurrenceError("occurrence end precedes start")
        total_seconds += int(delta.total_seconds())
    return total_seconds // 60
''',
    },
    "hidden_checks": {
        "recurrence_hidden.py": r'''
from datetime import datetime, timezone

from recurrence import (
    Occurrence,
    RecurrenceError,
    Rule,
    expand_rule,
    format_occurrence,
    format_utc,
    next_occurrence,
    parse_iso_ts,
    total_duration_minutes,
    validate_rule,
)


def starts(occs):
    return [format_utc(occ.start) for occ in occs]


def check_timeutil_and_rule_strict_validation():
    for bad in ["2026-01-01T00:00:00", "2026-01-01", "2026-13-01T00:00:00Z", 5]:
        try:
            parse_iso_ts(bad)
        except RecurrenceError:
            continue
        raise AssertionError(f"expected error for {bad!r}")
    bad_rules = [
        Rule("daily"),
        Rule("WEEKLY", 1.0),
        Rule("DAILY", count=True),
        Rule("DAILY", count=1, until="2026-01-01T00:00:00Z"),
        Rule("WEEKLY", weekdays=(0, 2, 2)),
        Rule("WEEKLY", weekdays=(-1,)),
        Rule("WEEKLY", weekdays="0"),
        Rule("MONTHLY", weekdays=(0,)),
        Rule("MONTHLY", day_of_month=True),
        Rule("MONTHLY", day_of_month=0),
        Rule("DAILY", until="2026-01-01T00:00:00"),
    ]
    for rule in bad_rules:
        try:
            validate_rule(rule)
        except RecurrenceError:
            continue
        raise AssertionError(f"expected rejection for {rule!r}")
    return "strict rule validation"


def check_unbounded_and_window_validation():
    try:
        expand_rule("2026-01-01T00:00:00Z", 10, Rule("DAILY"))
    except RecurrenceError:
        pass
    else:
        raise AssertionError("unbounded expansion was allowed")
    assert len(expand_rule("2026-01-01T00:00:00Z", 10, Rule("DAILY"), window_end="2026-01-03T00:00:00Z")) == 3
    for args in [
        ("2026-01-01T00:00:00Z", 10, Rule("DAILY", count=1), "2026-01-02T00:00:00Z", "2026-01-01T00:00:00Z"),
        ("2026-01-01T00:00:00Z", 0, Rule("DAILY", count=1), None, None),
        ("2026-01-01T00:00:00Z", True, Rule("DAILY", count=1), None, None),
        ("2026-01-01T00:00:00", 10, Rule("DAILY", count=1), None, None),
    ]:
        try:
            expand_rule(*args)
        except RecurrenceError:
            continue
        raise AssertionError(f"expected error for {args}")
    return "bounds and duration validation"


def check_daily_count_global_with_window_filter():
    occs = expand_rule(
        "2026-01-01T00:00:00Z",
        10,
        Rule("DAILY", count=3),
        window_start="2026-01-02T00:00:00Z",
        window_end="2026-01-04T00:00:00Z",
    )
    assert starts(occs) == ["2026-01-02T00:00:00Z", "2026-01-03T00:00:00Z"], starts(occs)
    occs = expand_rule(
        "2026-01-01T00:00:00Z",
        10,
        Rule("DAILY", count=3),
        window_start="2026-01-01T00:00:01Z",
    )
    assert starts(occs) == ["2026-01-02T00:00:00Z", "2026-01-03T00:00:00Z"], starts(occs)
    return "count applies before window filtering"


def check_weekly_interval_and_week_bucket_midweek():
    occs = expand_rule(
        "2026-01-07T12:00:00Z",
        5,
        Rule("WEEKLY", 2, weekdays=(0, 2, 4, 6), count=5),
    )
    assert starts(occs) == [
        "2026-01-07T12:00:00Z",
        "2026-01-09T12:00:00Z",
        "2026-01-11T12:00:00Z",
        "2026-01-12T12:00:00Z",
        "2026-01-21T12:00:00Z",
    ], starts(occs)
    return "weekly interval week bucket from start date"


def check_weekly_offset_until_inclusive():
    occs = expand_rule(
        "2026-01-01T23:30:00-02:00",
        15,
        Rule("WEEKLY", until="2026-01-09T01:30:00Z"),
    )
    assert starts(occs) == [
        "2026-01-02T01:30:00Z",
        "2026-01-09T01:30:00Z",
    ], starts(occs)
    assert len(expand_rule("2026-01-01T01:00:00+02:00", 15, Rule("DAILY", until="2025-12-31T22:59:59Z"))) == 0
    assert len(expand_rule("2026-01-01T01:00:00+02:00", 15, Rule("DAILY", until="2025-12-31T23:00:00Z"))) == 1
    return "offset normalization and inclusive until"


def check_monthly_clamping_leap_and_year_rollover():
    occs = expand_rule(
        "2024-01-31T23:30:00+02:00",
        30,
        Rule("MONTHLY", count=5),
    )
    assert starts(occs) == [
        "2024-01-31T21:30:00Z",
        "2024-02-29T21:30:00Z",
        "2024-03-31T21:30:00Z",
        "2024-04-30T21:30:00Z",
        "2024-05-31T21:30:00Z",
    ], starts(occs)
    occs = expand_rule(
        "2025-12-31T00:00:00Z",
        30,
        Rule("MONTHLY", 2, day_of_month=31, count=3),
    )
    assert starts(occs) == [
        "2025-12-31T00:00:00Z",
        "2026-02-28T00:00:00Z",
        "2026-04-30T00:00:00Z",
    ], starts(occs)
    return "month-end clamping and year rollover"


def check_monthly_day_skip_before_start_and_count():
    occs = expand_rule(
        "2026-01-20T05:00:00Z",
        10,
        Rule("MONTHLY", day_of_month=5, count=3),
    )
    assert starts(occs) == [
        "2026-02-05T05:00:00Z",
        "2026-03-05T05:00:00Z",
        "2026-04-05T05:00:00Z",
    ], starts(occs)
    occs = expand_rule(
        "2026-01-20T05:00:00Z",
        10,
        Rule("MONTHLY", day_of_month=5, count=3),
        window_start="2026-03-05T05:00:00Z",
    )
    assert starts(occs) == ["2026-03-05T05:00:00Z", "2026-04-05T05:00:00Z"], starts(occs)
    return "monthly candidate skip and global count"


def check_next_occurrence_unbounded_and_edges():
    occ = next_occurrence(
        "2026-01-01T00:00:00Z", 20, Rule("DAILY", 3), "2026-01-06T00:00:00Z"
    )
    assert format_utc(occ.start) == "2026-01-07T00:00:00Z"
    assert format_utc(
        next_occurrence(
            "2026-01-01T00:00:00Z", 20, Rule("DAILY", 3), "2026-01-04T00:00:00Z"
        ).start
    ) == "2026-01-07T00:00:00Z"
    assert format_utc(
        next_occurrence(
            "2026-01-01T00:00:00Z",
            20,
            Rule("DAILY", 3),
            "2026-01-04T00:00:00Z",
            inclusive=True,
        ).start
    ) == "2026-01-04T00:00:00Z"
    occ = next_occurrence(
        "2026-01-01T00:00:00Z",
        20,
        Rule("MONTHLY", 1),
        "2026-01-15T00:00:00Z",
        inclusive=True,
    )
    assert format_utc(occ.start) == "2026-02-01T00:00:00Z", format_utc(occ.start)
    bounded = next_occurrence(
        "2026-01-01T00:00:00Z", 20, Rule("DAILY", 2, count=2), "2026-01-04T00:00:00Z"
    )
    assert bounded is None
    return "next occurrence bounded and unbounded"


def check_format_and_total_duration():
    occ = Occurrence(
        datetime(2026, 1, 1, 2, 0, tzinfo=timezone.utc),
        datetime(2026, 1, 1, 2, 45, tzinfo=timezone.utc),
    )
    assert format_occurrence(occ) == {
        "start": "2026-01-01T02:00:00Z",
        "end": "2026-01-01T02:45:00Z",
    }
    assert total_duration_minutes([occ, occ, occ]) == 135
    assert total_duration_minutes([]) == 0
    return "formatting and duration"
''',
    },
}

from .expansions import scheduler_recurrence_expansion as _expansion  # noqa: E402

REPO["extensions"] = [_expansion.EXTENSION]
