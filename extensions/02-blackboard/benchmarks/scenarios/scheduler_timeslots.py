"""Scenario 2 repository: interval algebra and free/busy slots."""

REPO = {
    "name": "timeslots",
    "package": "timeslots",
    "task_id": "medium-scheduler-timeslots",
    "title": "Fix interval algebra, free-slot search, and daily reporting",
    "objective": (
        "Fix the timeslots package. timeutil.parse_ts accepts only timezone-aware ISO timestamps (Z or "
        "+/-HH:MM) and raises TimeSlotError for naive/invalid values, returning an aware UTC datetime; "
        "format_utc renders YYYY-MM-DDTHH:MM:SSZ; parse_interval accepts an Interval or dict {start,end}, "
        "normalizes both ends to UTC, and requires start strictly before end (zero/negative/invalid raises "
        "TimeSlotError). Interval objects are half-open [start,end). algebra.merge_intervals coerces inputs, "
        "sorts by start then end, and merges overlapping or touching intervals (next.start <= current.end), "
        "returning sorted merged intervals. intersect_intervals merges both input lists first and returns "
        "sorted non-overlapping pairwise intersections, omitting touching/zero-length results. "
        "subtract_intervals(base, busy) merges busy, subtracts from each base interval (touching busy does not "
        "split/remove), drops empty pieces, and returns sorted remaining intervals. total_minutes returns "
        "aggregate duration floored to whole minutes. availability.free_slots(busy, window_start, "
        "window_end, min_duration_minutes=0) validates a strictly positive window and non-bool non-negative "
        "integer min_duration_minutes, treats busy outside the window as irrelevant, returns free intervals in "
        "[window_start, window_end) whose duration is >= min_duration_minutes minutes (inclusive), sorted. "
        "find_common_free(busy_lists, window_start, window_end, min_duration_minutes=0) validates the window "
        "and duration, treats an empty list of calendars as fully free across the window, intersects the free "
        "slots of every calendar, and applies the minimum duration filter. report.partition_by_day(intervals, "
        "tz_offset_minutes=0) validates all intervals and a non-bool integer offset, splits intervals at local "
        "midnights for the fixed UTC offset, aggregates whole minutes per local date, and returns "
        "[{date: 'YYYY-MM-DD', minutes: int}] sorted by date for dates with segments. "
        "Do not modify any file under tests/."
    ),
    "files": {
        ".gitignore": r'''
__pycache__/
*.pyc
.pytest_cache/
''',
        "README.md": r'''
# timeslots

Half-open interval algebra, free-slot search, and per-day busy reporting.

Acceptance command: `python3 -m unittest discover -s tests`
''',
        "timeslots/__init__.py": r'''
from .algebra import (
    intersect_intervals,
    merge_intervals,
    subtract_intervals,
    total_minutes,
)
from .availability import find_common_free, free_slots
from .models import Interval, TimeSlotError
from .report import partition_by_day
from .timeutil import format_utc, parse_interval, parse_ts

__all__ = [
    "Interval",
    "TimeSlotError",
    "find_common_free",
    "format_utc",
    "free_slots",
    "intersect_intervals",
    "merge_intervals",
    "parse_interval",
    "parse_ts",
    "partition_by_day",
    "subtract_intervals",
    "total_minutes",
]
''',
        "timeslots/models.py": r'''
"""Interval models."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime


class TimeSlotError(ValueError):
    """Raised when an interval or window is invalid."""


@dataclass(frozen=True)
class Interval:
    start: datetime
    end: datetime
''',
        "timeslots/timeutil.py": r'''
"""Time parsing helpers."""

from __future__ import annotations

import datetime as _dt

from .models import Interval, TimeSlotError


def parse_ts(value):
    if not isinstance(value, str):
        raise TimeSlotError(f"invalid timestamp: {value!r}")
    try:
        return _dt.datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError as exc:
        raise TimeSlotError(f"invalid timestamp: {value!r}") from exc


def format_utc(value):
    if not isinstance(value, _dt.datetime) or value.tzinfo is None:
        raise TimeSlotError("format_utc requires an aware datetime")
    return value.astimezone(_dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_interval(value):
    if isinstance(value, Interval):
        start = value.start
        end = value.end
    elif isinstance(value, dict):
        start = parse_ts(value.get("start"))
        end = parse_ts(value.get("end"))
    else:
        raise TimeSlotError("expected Interval or dict")
    if start >= end:
        raise TimeSlotError("interval end must be after start")
    return Interval(start, end)
''',
        "timeslots/algebra.py": r'''
"""Interval algebra."""

from __future__ import annotations

from .models import Interval
from .timeutil import parse_interval


def _items(intervals):
    return [parse_interval(item) for item in intervals]


def merge_intervals(intervals):
    items = sorted(_items(intervals), key=lambda item: item.start)
    merged = []
    for item in items:
        if merged and item.start < merged[-1].end:
            merged[-1] = Interval(
                merged[-1].start, max(merged[-1].end, item.end)
            )
        else:
            merged.append(item)
    return merged


def intersect_intervals(left, right):
    left_items = _items(left)
    right_items = _items(right)
    result = []
    for a in left_items:
        for b in right_items:
            start = max(a.start, b.start)
            end = min(a.end, b.end)
            if start <= end:
                result.append(Interval(start, end))
    return result


def subtract_intervals(base, busy):
    busy_items = _items(busy)
    result = []
    for item in _items(base):
        pieces = [item]
        for block in busy_items:
            next_pieces = []
            for piece in pieces:
                if block.end <= piece.start or block.start >= piece.end:
                    next_pieces.append(piece)
                else:
                    if piece.start < block.start:
                        next_pieces.append(Interval(piece.start, block.start))
                    if block.end < piece.end:
                        next_pieces.append(Interval(block.end, piece.end))
            pieces = next_pieces
        result.extend(pieces)
    return result


def total_minutes(intervals):
    total = 0
    for item in _items(intervals):
        total += int((item.end - item.start).total_seconds()) // 60
    return total
''',
        "timeslots/availability.py": r'''
"""Free-slot search."""

from __future__ import annotations

from .algebra import intersect_intervals, subtract_intervals
from .models import Interval, TimeSlotError
from .timeutil import parse_ts


def free_slots(busy, window_start, window_end, min_duration_minutes=0):
    start = parse_ts(window_start)
    end = parse_ts(window_end)
    if end < start:
        raise TimeSlotError("window_end before window_start")
    window = Interval(start, end)
    free = subtract_intervals([window], busy)
    return free


def find_common_free(
    busy_lists, window_start, window_end, min_duration_minutes=0
):
    start = parse_ts(window_start)
    end = parse_ts(window_end)
    if end <= start:
        raise TimeSlotError("invalid window")
    if not busy_lists:
        return []
    common = free_slots(busy_lists[0], window_start, window_end, min_duration_minutes)
    for busy in busy_lists[1:]:
        common = intersect_intervals(
            common, free_slots(busy, window_start, window_end, min_duration_minutes)
        )
    return common
''',
        "timeslots/report.py": r'''
"""Daily reporting."""

from __future__ import annotations

from .models import TimeSlotError
from .timeutil import parse_interval


def partition_by_day(intervals, tz_offset_minutes=0):
    totals = {}
    for item in intervals:
        parsed = parse_interval(item)
        day = parsed.start.date().isoformat()
        minutes = int((parsed.end - parsed.start).total_seconds()) // 60
        totals[day] = totals.get(day, 0) + minutes
    return [
        {"date": day, "minutes": totals[day]} for day in sorted(totals)
    ]
''',
        "tests/test_timeslots.py": r'''
import unittest
from datetime import datetime, timezone

from timeslots import (
    Interval,
    TimeSlotError,
    find_common_free,
    format_utc,
    free_slots,
    intersect_intervals,
    merge_intervals,
    parse_interval,
    parse_ts,
    partition_by_day,
    subtract_intervals,
    total_minutes,
)


def utc(hour, minute=0, day=1):
    return datetime(2026, 1, day, hour, minute, tzinfo=timezone.utc)


def iv(start, end):
    return Interval(start, end)


class ParsingTests(unittest.TestCase):
    def test_parse_ts_strict_and_utc(self):
        parsed = parse_ts("2026-01-01T02:00:00+02:00")
        self.assertEqual(parsed, utc(0))
        self.assertEqual(format_utc(parsed), "2026-01-01T00:00:00Z")
        with self.assertRaises(TimeSlotError):
            parse_ts("2026-01-01T00:00:00")
        with self.assertRaises(TimeSlotError):
            parse_ts("bad")

    def test_parse_interval_normalizes_and_validates(self):
        parsed = parse_interval(
            {"start": "2026-01-01T02:00:00+02:00", "end": "2026-01-01T03:00:00+02:00"}
        )
        self.assertEqual(parsed, Interval(utc(0), utc(1)))
        with self.assertRaises(TimeSlotError):
            parse_interval({"start": "2026-01-01T00:00:00Z", "end": "2026-01-01T00:00:00Z"})
        with self.assertRaises(TimeSlotError):
            parse_interval({"start": "2026-01-01T01:00:00Z", "end": "2026-01-01T00:00:00Z"})
        with self.assertRaises(TimeSlotError):
            parse_interval("nope")

    def test_parse_interval_object_naive_and_zero_length(self):
        self.assertEqual(
            parse_interval(Interval(utc(1), utc(2))), Interval(utc(1), utc(2))
        )
        with self.assertRaises(TimeSlotError):
            parse_interval(
                Interval(datetime(2026, 1, 1, 0), datetime(2026, 1, 1, 1))
            )
        with self.assertRaises(TimeSlotError):
            parse_interval(Interval(utc(1), utc(1)))


class AlgebraTests(unittest.TestCase):
    def test_merge_overlapping_touching_and_nested(self):
        intervals = [
            iv(utc(11, 30), utc(12)),
            iv(utc(9), utc(10)),
            iv(utc(10), utc(11)),
            iv(utc(9, 30), utc(9, 45)),
        ]
        self.assertEqual(
            merge_intervals(intervals),
            [iv(utc(9), utc(11)), iv(utc(11, 30), utc(12))],
        )
        with self.assertRaises(TimeSlotError):
            merge_intervals([iv(utc(9), utc(10)), iv(utc(10), utc(9))])

    def test_intersect_sorted_and_omits_touching(self):
        left = [iv(utc(9), utc(11)), iv(utc(12), utc(13))]
        right = [iv(utc(10), utc(12)), iv(utc(11), utc(12)), iv(utc(12), utc(13))]
        self.assertEqual(
            intersect_intervals(left, right),
            [iv(utc(10), utc(11)), iv(utc(12), utc(13))],
        )
        self.assertEqual(
            intersect_intervals([iv(utc(9), utc(10))], [iv(utc(10), utc(11))]),
            [],
        )

    def test_subtract_splits_and_ignores_touching(self):
        base = [iv(utc(9), utc(12))]
        busy = [iv(utc(8), utc(9)), iv(utc(9, 30), utc(10)), iv(utc(12), utc(13))]
        self.assertEqual(
            subtract_intervals(base, busy),
            [iv(utc(9), utc(9, 30)), iv(utc(10), utc(12))],
        )
        self.assertEqual(
            subtract_intervals(base, [iv(utc(9), utc(12))]),
            [],
        )

    def test_total_minutes(self):
        self.assertEqual(total_minutes([iv(utc(9), utc(10, 30)), iv(utc(11), utc(11, 30))]), 120)
        self.assertEqual(total_minutes([]), 0)

    def test_merge_empty_and_multiple_busy_subtraction(self):
        self.assertEqual(merge_intervals([]), [])
        self.assertEqual(merge_intervals([iv(utc(9), utc(10))]), [iv(utc(9), utc(10))])
        self.assertEqual(
            subtract_intervals(
                [iv(utc(9), utc(17))],
                [iv(utc(10), utc(11)), iv(utc(12), utc(13))],
            ),
            [
                iv(utc(9), utc(10)),
                iv(utc(11), utc(12)),
                iv(utc(13), utc(17)),
            ],
        )


class AvailabilityTests(unittest.TestCase):
    def test_free_slots_window_and_busy_edges(self):
        busy = [iv(utc(8), utc(9)), iv(utc(10), utc(10, 30)), iv(utc(12), utc(13))]
        free = free_slots(
            busy,
            "2026-01-01T09:00:00Z",
            "2026-01-01T12:00:00Z",
        )
        self.assertEqual(
            free, [iv(utc(9), utc(10)), iv(utc(10, 30), utc(12))]
        )

    def test_free_slots_min_duration_inclusive(self):
        busy = [iv(utc(10), utc(10, 30))]
        free = free_slots(
            busy,
            "2026-01-01T09:00:00Z",
            "2026-01-01T12:00:00Z",
            min_duration_minutes=90,
        )
        self.assertEqual(free, [iv(utc(10, 30), utc(12))])
        free = free_slots(
            busy,
            "2026-01-01T09:00:00Z",
            "2026-01-01T12:00:00Z",
            min_duration_minutes=60,
        )
        self.assertEqual(
            free, [iv(utc(9), utc(10)), iv(utc(10, 30), utc(12))]
        )

    def test_free_slots_validation(self):
        with self.assertRaises(TimeSlotError):
            free_slots([], "2026-01-01T09:00:00Z", "2026-01-01T09:00:00Z")
        with self.assertRaises(TimeSlotError):
            free_slots([], "2026-01-01T10:00:00Z", "2026-01-01T09:00:00Z")
        with self.assertRaises(TimeSlotError):
            free_slots([], "2026-01-01T09:00:00Z", "2026-01-01T10:00:00Z", -1)
        with self.assertRaises(TimeSlotError):
            free_slots([], "2026-01-01T09:00:00Z", "2026-01-01T10:00:00Z", True)

    def test_find_common_free_and_empty_calendars(self):
        self.assertEqual(
            find_common_free(
                [],
                "2026-01-01T09:00:00Z",
                "2026-01-01T11:00:00Z",
            ),
            [iv(utc(9), utc(11))],
        )
        cal1 = [iv(utc(10), utc(11))]
        cal2 = [iv(utc(11), utc(12))]
        self.assertEqual(
            find_common_free(
                [cal1, cal2],
                "2026-01-01T09:00:00Z",
                "2026-01-01T12:00:00Z",
            ),
            [iv(utc(9), utc(10))],
        )

    def test_fully_busy_window_and_validation(self):
        self.assertEqual(
            free_slots(
                [iv(utc(8), utc(13))],
                "2026-01-01T09:00:00Z",
                "2026-01-01T12:00:00Z",
            ),
            [],
        )
        self.assertEqual(
            find_common_free(
                [[]],
                "2026-01-01T09:00:00Z",
                "2026-01-01T10:00:00Z",
            ),
            [iv(utc(9), utc(10))],
        )
        with self.assertRaises(TimeSlotError):
            find_common_free([], "2026-01-01T09:00:00Z", "2026-01-01T09:00:00Z")
        with self.assertRaises(TimeSlotError):
            find_common_free([], "2026-01-01T09:00:00Z", "2026-01-01T10:00:00Z", -1)


class ReportTests(unittest.TestCase):
    def test_partition_by_day_split_and_accumulate(self):
        intervals = [
            iv(utc(23, 30), utc(0, 30, day=2)),
            iv(utc(23, 45, day=1), utc(23, 55, day=1)),
        ]
        self.assertEqual(
            partition_by_day(intervals),
            [
                {"date": "2026-01-01", "minutes": 40},
                {"date": "2026-01-02", "minutes": 30},
            ],
        )

    def test_partition_by_day_offset(self):
        intervals = [iv(utc(23, 30), utc(0, 30, day=2))]
        self.assertEqual(
            partition_by_day(intervals, 120),
            [{"date": "2026-01-02", "minutes": 60}],
        )
        self.assertEqual(
            partition_by_day(intervals, -60),
            [{"date": "2026-01-01", "minutes": 60}],
        )
        self.assertEqual(partition_by_day([], 0), [])
        with self.assertRaises(TimeSlotError):
            partition_by_day(intervals, True)

    def test_partition_validation_and_multiday_interval(self):
        with self.assertRaises(TimeSlotError):
            partition_by_day([iv(utc(10), utc(9))])
        intervals = [iv(utc(23, day=1), utc(1, day=3))]
        self.assertEqual(
            partition_by_day(intervals),
            [
                {"date": "2026-01-01", "minutes": 60},
                {"date": "2026-01-02", "minutes": 1440},
                {"date": "2026-01-03", "minutes": 60},
            ],
        )


if __name__ == "__main__":
    unittest.main()
''',
    },
    "reference_files": {
        "timeslots/timeutil.py": r'''
"""Time parsing helpers."""

from __future__ import annotations

import datetime as _dt

from .models import Interval, TimeSlotError

UTC = _dt.timezone.utc


def parse_ts(value):
    if not isinstance(value, str):
        raise TimeSlotError(f"invalid timestamp: {value!r}")
    try:
        parsed = _dt.datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError as exc:
        raise TimeSlotError(f"invalid timestamp: {value!r}") from exc
    if parsed.tzinfo is None:
        raise TimeSlotError(f"timestamp must include timezone: {value!r}")
    return parsed.astimezone(UTC)


def format_utc(value):
    if not isinstance(value, _dt.datetime) or value.tzinfo is None:
        raise TimeSlotError("format_utc requires an aware datetime")
    return value.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_interval(value):
    if isinstance(value, Interval):
        start = value.start
        end = value.end
    elif isinstance(value, dict):
        if "start" not in value or "end" not in value:
            raise TimeSlotError("interval dict requires start and end")
        start = parse_ts(value["start"])
        end = parse_ts(value["end"])
    else:
        raise TimeSlotError("expected Interval or dict")
    if not isinstance(start, _dt.datetime) or not isinstance(end, _dt.datetime):
        raise TimeSlotError("interval endpoints must be datetimes")
    if start.tzinfo is None or end.tzinfo is None:
        raise TimeSlotError("interval endpoints must be timezone-aware")
    start = start.astimezone(UTC)
    end = end.astimezone(UTC)
    if start >= end:
        raise TimeSlotError("interval end must be after start")
    return Interval(start, end)
''',
        "timeslots/algebra.py": r'''
"""Interval algebra."""

from __future__ import annotations

from .models import Interval
from .timeutil import parse_interval


def _items(intervals):
    return [parse_interval(item) for item in intervals]


def merge_intervals(intervals):
    items = sorted(_items(intervals), key=lambda item: (item.start, item.end))
    merged = []
    for item in items:
        if merged and item.start <= merged[-1].end:
            merged[-1] = Interval(
                merged[-1].start, max(merged[-1].end, item.end)
            )
        else:
            merged.append(item)
    return merged


def intersect_intervals(left, right):
    left_items = merge_intervals(left)
    right_items = merge_intervals(right)
    result = []
    i = 0
    j = 0
    while i < len(left_items) and j < len(right_items):
        a = left_items[i]
        b = right_items[j]
        start = max(a.start, b.start)
        end = min(a.end, b.end)
        if start < end:
            result.append(Interval(start, end))
        if a.end <= b.end:
            i += 1
        else:
            j += 1
    return result


def subtract_intervals(base, busy):
    busy_items = merge_intervals(busy)
    result = []
    for item in _items(base):
        pieces = [item]
        for block in busy_items:
            next_pieces = []
            for piece in pieces:
                if block.end <= piece.start or block.start >= piece.end:
                    next_pieces.append(piece)
                else:
                    if piece.start < block.start:
                        next_pieces.append(Interval(piece.start, block.start))
                    if block.end < piece.end:
                        next_pieces.append(Interval(block.end, piece.end))
            pieces = next_pieces
        result.extend(pieces)
    result.sort(key=lambda item: (item.start, item.end))
    return result


def total_minutes(intervals):
    total_seconds = 0
    for item in _items(intervals):
        total_seconds += int((item.end - item.start).total_seconds())
    return total_seconds // 60
''',
        "timeslots/availability.py": r'''
"""Free-slot search."""

from __future__ import annotations

from .algebra import intersect_intervals, subtract_intervals
from .models import Interval, TimeSlotError
from .timeutil import parse_interval, parse_ts


def _is_int(value):
    return isinstance(value, int) and not isinstance(value, bool)


def _validate_min(min_duration_minutes):
    if not _is_int(min_duration_minutes) or min_duration_minutes < 0:
        raise TimeSlotError("min_duration_minutes must be a non-negative integer")


def _validate_window(window_start, window_end):
    start = parse_ts(window_start)
    end = parse_ts(window_end)
    if end <= start:
        raise TimeSlotError("window_end must be after window_start")
    return Interval(start, end)


def free_slots(busy, window_start, window_end, min_duration_minutes=0):
    _validate_min(min_duration_minutes)
    window = _validate_window(window_start, window_end)
    busy_items = [parse_interval(item) for item in busy]
    free = subtract_intervals([window], busy_items)
    threshold = min_duration_minutes * 60
    return [
        item
        for item in free
        if (item.end - item.start).total_seconds() >= threshold
    ]


def find_common_free(
    busy_lists, window_start, window_end, min_duration_minutes=0
):
    _validate_min(min_duration_minutes)
    window = _validate_window(window_start, window_end)
    calendars = list(busy_lists)
    if not calendars:
        common = [window]
    else:
        common = free_slots(calendars[0], window_start, window_end, 0)
        for busy in calendars[1:]:
            if not common:
                break
            common = intersect_intervals(
                common, free_slots(busy, window_start, window_end, 0)
            )
    threshold = min_duration_minutes * 60
    return [
        item
        for item in common
        if (item.end - item.start).total_seconds() >= threshold
    ]
''',
        "timeslots/report.py": r'''
"""Daily reporting."""

from __future__ import annotations

import datetime as _dt

from .models import TimeSlotError
from .timeutil import parse_interval

UTC = _dt.timezone.utc


def partition_by_day(intervals, tz_offset_minutes=0):
    if not isinstance(tz_offset_minutes, int) or isinstance(tz_offset_minutes, bool):
        raise TimeSlotError("tz_offset_minutes must be an integer")
    offset = _dt.timedelta(minutes=tz_offset_minutes)
    totals = {}
    for item in intervals:
        parsed = parse_interval(item)
        current = parsed.start + offset
        end = parsed.end + offset
        while current < end:
            next_midnight = _dt.datetime(
                current.year, current.month, current.day, tzinfo=UTC
            ) + _dt.timedelta(days=1)
            segment_end = min(end, next_midnight)
            key = current.date().isoformat()
            totals[key] = totals.get(key, 0.0) + (
                segment_end - current
            ).total_seconds()
            current = segment_end
    return [
        {"date": day, "minutes": int(totals[day] // 60)}
        for day in sorted(totals)
    ]
''',
    },
    "hidden_checks": {
        "timeslots_hidden.py": r'''
from datetime import datetime, timezone

from timeslots import (
    Interval,
    TimeSlotError,
    find_common_free,
    free_slots,
    intersect_intervals,
    merge_intervals,
    parse_interval,
    parse_ts,
    partition_by_day,
    subtract_intervals,
    total_minutes,
)

UTC = timezone.utc


def dt(day=1, hour=0, minute=0):
    return datetime(2026, 1, day, hour, minute, tzinfo=UTC)


def iv(start, end):
    return Interval(start, end)


def check_parse_strict_and_interval_validation():
    for bad in ["2026-01-01T00:00:00", "2026-01-01", "bad", 10]:
        try:
            parse_ts(bad)
        except TimeSlotError:
            continue
        raise AssertionError(f"expected error for {bad!r}")
    assert parse_ts("2026-01-01T02:00:00+02:00") == dt()
    for bad in [
        {"start": "2026-01-01T00:00:00", "end": "2026-01-01T01:00:00Z"},
        {"start": "2026-01-01T01:00:00Z", "end": "2026-01-01T01:00:00Z"},
        {"start": "2026-01-01T02:00:00Z", "end": "2026-01-01T01:00:00Z"},
        {"start": "2026-01-01T00:00:00Z"},
        {"start": "bad", "end": "2026-01-01T01:00:00Z"},
        Interval(datetime(2026, 1, 1), dt(1)),
        "junk",
    ]:
        try:
            parse_interval(bad)
        except TimeSlotError:
            continue
        raise AssertionError(f"expected interval error for {bad!r}")
    return "strict timestamps and interval validation"


def check_merge_touching_offsets_and_unsorted():
    intervals = [
        iv(dt(1, 12), dt(1, 13)),
        iv(dt(1, 10, 30), dt(1, 11)),
        {"start": "2026-01-01T11:00:00+01:00", "end": "2026-01-01T12:30:00+01:00"},
        iv(dt(1, 9), dt(1, 10)),
    ]
    merged = merge_intervals(intervals)
    assert merged == [
        iv(dt(1, 9), dt(1, 11, 30)),
        iv(dt(1, 12), dt(1, 13)),
    ], merged
    return "touching merge and offset normalization"


def check_intersect_and_subtract_edges():
    assert intersect_intervals(
        [iv(dt(1, 9), dt(1, 12))],
        [iv(dt(1, 10), dt(1, 11)), iv(dt(1, 11), dt(1, 13))],
    ) == [iv(dt(1, 10), dt(1, 12))]
    assert intersect_intervals(
        [iv(dt(1, 9), dt(1, 10))], [iv(dt(1, 10), dt(1, 11))]
    ) == []
    base = [iv(dt(1, 9), dt(1, 17))]
    busy = [
        iv(dt(1, 8), dt(1, 9)),
        iv(dt(1, 10), dt(1, 11)),
        iv(dt(1, 12), dt(1, 13)),
        iv(dt(1, 17), dt(1, 18)),
    ]
    assert subtract_intervals(base, busy) == [
        iv(dt(1, 9), dt(1, 10)),
        iv(dt(1, 11), dt(1, 12)),
        iv(dt(1, 13), dt(1, 17)),
    ]
    assert subtract_intervals(base, [iv(dt(1, 8), dt(1, 18))]) == []
    assert subtract_intervals([], busy) == []
    return "intersections and subtraction boundaries"


def check_total_minutes_aggregate():
    assert total_minutes([iv(dt(1, 9), dt(1, 9, 45)), iv(dt(1, 10), dt(1, 10, 45))]) == 90
    assert total_minutes([iv(dt(1, 9), dt(1, 9, 30))]) == 30
    assert total_minutes([]) == 0
    return "aggregate minute floor"


def check_free_slots_clamping_min_and_validation():
    busy = [
        iv(dt(1, 8), dt(1, 10)),
        iv(dt(1, 11), dt(1, 11, 30)),
        iv(dt(1, 12), dt(1, 13)),
    ]
    free = free_slots(busy, "2026-01-01T09:00:00Z", "2026-01-01T12:00:00Z", 30)
    assert free == [
        iv(dt(1, 10), dt(1, 11)),
        iv(dt(1, 11, 30), dt(1, 12)),
    ], free
    assert free_slots(busy, "2026-01-01T09:00:00Z", "2026-01-01T12:00:00Z", 90) == []
    assert free_slots([iv(dt(1, 8), dt(1, 14))], "2026-01-01T09:00:00Z", "2026-01-01T12:00:00Z") == []
    for args in [
        ([], "2026-01-01T09:00:00Z", "2026-01-01T09:00:00Z", 0),
        ([], "2026-01-01T10:00:00Z", "2026-01-01T09:00:00Z", 0),
        ([], "2026-01-01T09:00:00Z", "2026-01-01T09:00:00+02:00", 0),
        ([], "2026-01-01T09:00:00Z", "2026-01-01T10:00:00Z", -1),
        ([], "2026-01-01T09:00:00Z", "2026-01-01T10:00:00Z", True),
        ([], "2026-01-01T09:00:00", "2026-01-01T10:00:00Z", 0),
    ]:
        try:
            free_slots(*args)
        except TimeSlotError:
            continue
        raise AssertionError(f"expected error for {args}")
    return "busy clamping, inclusive min duration, validation"


def check_find_common_free_three_calendars_and_empty():
    assert find_common_free([], "2026-01-01T09:00:00Z", "2026-01-01T11:00:00Z", 120) == [iv(dt(1, 9), dt(1, 11))]
    assert find_common_free([], "2026-01-01T09:00:00Z", "2026-01-01T11:00:00Z", 121) == []
    cals = [
        [iv(dt(1, 10), dt(1, 11))],
        [iv(dt(1, 10, 30), dt(1, 12))],
        [iv(dt(1, 9), dt(1, 10, 15))],
    ]
    assert find_common_free(cals, "2026-01-01T09:00:00Z", "2026-01-01T13:00:00Z") == [
        iv(dt(1, 12), dt(1, 13))
    ]
    assert find_common_free(cals, "2026-01-01T09:00:00Z", "2026-01-01T13:00:00Z", 60) == [
        iv(dt(1, 12), dt(1, 13))
    ]
    assert find_common_free(cals, "2026-01-01T09:00:00Z", "2026-01-01T13:00:00Z", 61) == []
    return "three-calendar intersection"


def check_partition_by_day_multi_split_and_offsets():
    intervals = [
        iv(dt(1, 23), dt(2, 1)),
        iv(dt(2, 23, 30), dt(3, 0, 30)),
        iv(dt(1, 0), dt(1, 0, 45)),
    ]
    assert partition_by_day(intervals) == [
        {"date": "2026-01-01", "minutes": 45 + 60},
        {"date": "2026-01-02", "minutes": 60 + 30},
        {"date": "2026-01-03", "minutes": 30},
    ], partition_by_day(intervals)
    assert partition_by_day([iv(dt(1, 23), dt(2, 1))], 90) == [
        {"date": "2026-01-02", "minutes": 120}
    ]
    assert partition_by_day([iv(dt(1, 23), dt(2, 1))], -90) == [
        {"date": "2026-01-01", "minutes": 120}
    ]
    for bad in [True, 1.5, "60"]:
        try:
            partition_by_day([], bad)
        except TimeSlotError:
            continue
        raise AssertionError(f"expected error for offset {bad!r}")
    return "multi-day splitting and offsets"


def check_algebra_validation_and_unsorted_results():
    assert subtract_intervals(
        [iv(dt(1, 10), dt(1, 12)), iv(dt(1, 9), dt(1, 10))],
        [iv(dt(1, 10), dt(1, 11))],
    ) == [iv(dt(1, 9), dt(1, 10)), iv(dt(1, 11), dt(1, 12))]
    assert merge_intervals([iv(dt(1, 1), dt(1, 2)), iv(dt(1, 1), dt(1, 2))]) == [
        iv(dt(1, 1), dt(1, 2))
    ]
    assert intersect_intervals(
        [iv(dt(1, 9), dt(1, 12)), iv(dt(1, 9), dt(1, 11))],
        [iv(dt(1, 10), dt(1, 11))],
    ) == [iv(dt(1, 10), dt(1, 11))]
    for bad in [
        [iv(dt(1, 2), dt(1, 1))],
        [Interval(datetime(2026, 1, 1), dt(1))],
        [{"start": "2026-01-01T00:00:00Z"}],
    ]:
        for func in (merge_intervals, subtract_intervals):
            try:
                if func is merge_intervals:
                    func(bad)
                else:
                    func([iv(dt(1, 9), dt(1, 10))], bad)
            except TimeSlotError:
                continue
            raise AssertionError(f"expected error for {bad!r}")
    return "unsorted normalized results and errors"


def check_availability_inclusive_min_and_invalid_windows():
    assert free_slots([], "2026-01-01T09:00:00Z", "2026-01-01T11:00:00Z", 120) == [
        iv(dt(1, 9), dt(1, 11))
    ]
    assert free_slots([], "2026-01-01T09:00:00Z", "2026-01-01T11:00:00Z", 121) == []
    assert free_slots(
        [iv(dt(1, 10), dt(1, 11))],
        "2026-01-01T09:00:00Z",
        "2026-01-01T12:00:00Z",
        60,
    ) == [iv(dt(1, 9), dt(1, 10)), iv(dt(1, 11), dt(1, 12))]
    assert find_common_free(
        [[iv(dt(1, 10), dt(1, 11))]], "2026-01-01T10:00:00Z", "2026-01-01T11:00:00Z"
    ) == []
    bad_windows = [
        ("bad", "2026-01-01T10:00:00Z"),
        ("2026-01-01T09:00:00", "2026-01-01T10:00:00Z"),
        ("2026-01-01T10:00:00Z", "2026-01-01T10:00:00Z"),
        ("2026-01-01T10:00:00Z", "2026-01-01T09:00:00Z"),
    ]
    for start, end in bad_windows:
        try:
            free_slots([], start, end)
        except TimeSlotError:
            continue
        raise AssertionError(f"expected error for {(start, end)!r}")
    return "inclusive min duration and window validation"
''',
    },
}

from .expansions import scheduler_timeslots_expansion as _expansion  # noqa: E402

REPO["extensions"] = [_expansion.EXTENSION]
