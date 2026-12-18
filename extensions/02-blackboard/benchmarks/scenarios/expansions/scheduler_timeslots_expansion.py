"""Scheduler timeslots expansion: priority booking with buffers."""

BOOKING_REFERENCE = r'''
"""Deterministic appointment booking into free intervals."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import timedelta

from .algebra import merge_intervals, subtract_intervals
from .models import Interval, TimeSlotError
from .timeutil import format_utc, parse_interval, parse_ts


@dataclass(frozen=True)
class BookingRequest:
    booking_id: str
    duration_minutes: int
    priority: int = 0
    earliest_start: str | None = None
    latest_end: str | None = None


def _is_int(value):
    return isinstance(value, int) and not isinstance(value, bool)


def _validate_requests(requests):
    if not isinstance(requests, (list, tuple)):
        raise TimeSlotError("requests must be a list or tuple")
    seen = set()
    for request in requests:
        if not isinstance(request, BookingRequest):
            raise TimeSlotError("each request must be a BookingRequest")
        if not isinstance(request.booking_id, str) or not request.booking_id.strip():
            raise TimeSlotError("booking_id must be a non-empty string")
        if request.booking_id in seen:
            raise TimeSlotError(f"duplicate booking_id: {request.booking_id}")
        seen.add(request.booking_id)
        if not _is_int(request.duration_minutes) or request.duration_minutes <= 0:
            raise TimeSlotError("duration_minutes must be a positive integer")
        if not _is_int(request.priority):
            raise TimeSlotError("priority must be an integer")
        earliest = None
        latest = None
        if request.earliest_start is not None:
            earliest = parse_ts(request.earliest_start)
        if request.latest_end is not None:
            latest = parse_ts(request.latest_end)
        if earliest is not None and latest is not None and earliest >= latest:
            raise TimeSlotError("earliest_start must be before latest_end")
    return requests


def book_slots(free, requests, *, buffer_minutes=0):
    if not _is_int(buffer_minutes) or buffer_minutes < 0:
        raise TimeSlotError("buffer_minutes must be a non-negative integer")
    free_current = merge_intervals(free)
    checked = _validate_requests(requests)
    processing = sorted(
        enumerate(checked),
        key=lambda pair: (-pair[1].priority, pair[0]),
    )
    booked = []
    unbooked = []
    for _, request in processing:
        duration = timedelta(minutes=request.duration_minutes)
        earliest = (
            parse_ts(request.earliest_start)
            if request.earliest_start is not None
            else None
        )
        latest = (
            parse_ts(request.latest_end)
            if request.latest_end is not None
            else None
        )
        chosen = None
        for interval in free_current:
            candidate = interval.start
            if earliest is not None and earliest > candidate:
                candidate = earliest
            end = candidate + duration
            if end > interval.end:
                continue
            if latest is not None and end > latest:
                continue
            chosen = (candidate, end)
            break
        if chosen is None:
            unbooked.append(request.booking_id)
            continue
        start, end = chosen
        booked.append(
            {
                "booking_id": request.booking_id,
                "start": format_utc(start),
                "end": format_utc(end),
                "priority": request.priority,
            }
        )
        if buffer_minutes:
            padded = [
                Interval(
                    start - timedelta(minutes=buffer_minutes),
                    end + timedelta(minutes=buffer_minutes),
                )
            ]
            free_current = subtract_intervals(free_current, padded)
        else:
            free_current = subtract_intervals(free_current, [Interval(start, end)])
    booked.sort(key=lambda row: (row["start"], row["booking_id"]))
    return {
        "booked": booked,
        "unbooked": sorted(unbooked),
        "free_after": [
            {"start": format_utc(interval.start), "end": format_utc(interval.end)}
            for interval in free_current
        ],
    }
'''

BOOKING_BUGGY = (
    BOOKING_REFERENCE
    .replace(
        "        if request.booking_id in seen:\n            raise TimeSlotError(f\"duplicate booking_id: {request.booking_id}\")\n",
        "",
    )
    .replace(
        "        if earliest is not None and latest is not None and earliest >= latest:\n            raise TimeSlotError(\"earliest_start must be before latest_end\")\n",
        "",
    )
    .replace(
        "    if not _is_int(buffer_minutes) or buffer_minutes < 0:\n        raise TimeSlotError(\"buffer_minutes must be a non-negative integer\")\n",
        "    if not _is_int(buffer_minutes):\n        raise TimeSlotError(\"buffer_minutes must be an integer\")\n",
    )
    .replace(
        "    processing = sorted(\n        enumerate(checked),\n        key=lambda pair: (-pair[1].priority, pair[0]),\n    )",
        "    processing = list(enumerate(checked))",
    )
    .replace(
        "        for interval in free_current:",
        "        for interval in reversed(free_current):",
    )
    .replace(
        "            if earliest is not None and earliest > candidate:\n                candidate = earliest\n",
        "",
    )
    .replace(
        "            if latest is not None and end > latest:",
        "            if latest is not None and end >= latest:",
    )
    .replace(
        "        if buffer_minutes:\n            padded = [\n                Interval(\n                    start - timedelta(minutes=buffer_minutes),\n                    end + timedelta(minutes=buffer_minutes),\n                )\n            ]\n            free_current = subtract_intervals(free_current, padded)\n        else:\n            free_current = subtract_intervals(free_current, [Interval(start, end)])",
        "        free_current = subtract_intervals(free_current, [Interval(start, end)])",
    )
)

TESTS = r'''

from timeslots.booking import BookingRequest, book_slots


def _free(*pairs):
    result = []
    for index, (start, end) in enumerate(pairs):
        result.append({"start": start, "end": end})
    return result


class TimeslotsExpansionTests(unittest.TestCase):
    def test_booking_validation_and_duplicates(self):
        free = _free(("2026-01-01T09:00:00Z", "2026-01-01T10:00:00Z"))
        with self.assertRaises(TimeSlotError):
            book_slots(free, "bad")
        with self.assertRaises(TimeSlotError):
            book_slots(free, [object()])
        with self.assertRaises(TimeSlotError):
            book_slots(free, [BookingRequest("", 30)])
        with self.assertRaises(TimeSlotError):
            book_slots(free, [BookingRequest("a", 0)])
        with self.assertRaises(TimeSlotError):
            book_slots(free, [BookingRequest("a", 30, priority=True)])
        with self.assertRaises(TimeSlotError):
            book_slots(free, [BookingRequest("a", 30), BookingRequest("a", 30)])
        with self.assertRaises(TimeSlotError):
            book_slots(free, [BookingRequest("a", 30, earliest_start="2026-01-01T10:00:00Z", latest_end="2026-01-01T10:00:00Z")])
        with self.assertRaises(TimeSlotError):
            book_slots(free, [], buffer_minutes=-1)
        with self.assertRaises(TimeSlotError):
            book_slots(free, [], buffer_minutes=True)
        with self.assertRaises(TimeSlotError):
            book_slots([{"start": "2026-01-01T10:00:00Z", "end": "2026-01-01T09:00:00Z"}], [])

    def test_booking_priority_and_earliest_fit(self):
        free = _free(
            ("2026-01-01T09:00:00Z", "2026-01-01T09:20:00Z"),
            ("2026-01-01T10:00:00Z", "2026-01-01T12:00:00Z"),
        )
        result = book_slots(
            free,
            [
                BookingRequest("low", 60, priority=1),
                BookingRequest("high", 30, priority=5),
                BookingRequest("mid", 30, priority=3),
            ],
        )
        self.assertEqual(
            [(r["booking_id"], r["start"], r["end"]) for r in result["booked"]],
            [
                ("high", "2026-01-01T10:00:00Z", "2026-01-01T10:30:00Z"),
                ("mid", "2026-01-01T10:30:00Z", "2026-01-01T11:00:00Z"),
                ("low", "2026-01-01T11:00:00Z", "2026-01-01T12:00:00Z"),
            ],
        )
        self.assertEqual(result["unbooked"], [])
        self.assertEqual(result["free_after"], [{"start": "2026-01-01T09:00:00Z", "end": "2026-01-01T09:20:00Z"}])

    def test_booking_buffer_blocks_neighboring_slots(self):
        free = _free(("2026-01-01T09:00:00Z", "2026-01-01T11:00:00Z"))
        result = book_slots(
            free,
            [
                BookingRequest("a", 30),
                BookingRequest("b", 30),
                BookingRequest("c", 30),
            ],
            buffer_minutes=15,
        )
        self.assertEqual(
            [(r["booking_id"], r["start"], r["end"]) for r in result["booked"]],
            [
                ("a", "2026-01-01T09:00:00Z", "2026-01-01T09:30:00Z"),
                ("b", "2026-01-01T09:45:00Z", "2026-01-01T10:15:00Z"),
                ("c", "2026-01-01T10:30:00Z", "2026-01-01T11:00:00Z"),
            ],
        )
        self.assertEqual(result["unbooked"], [])
        self.assertEqual(result["free_after"], [])

    def test_booking_earliest_latest_constraints(self):
        free = _free(("2026-01-01T09:00:00Z", "2026-01-01T12:00:00Z"))
        result = book_slots(
            free,
            [
                BookingRequest("late", 30, earliest_start="2026-01-01T10:30:00Z"),
                BookingRequest("early", 30, earliest_start="2026-01-01T09:00:00Z", latest_end="2026-01-01T09:30:00Z"),
                BookingRequest("miss", 30, latest_end="2026-01-01T09:00:00Z"),
            ],
        )
        self.assertEqual(
            [(r["booking_id"], r["start"], r["end"]) for r in result["booked"]],
            [
                ("early", "2026-01-01T09:00:00Z", "2026-01-01T09:30:00Z"),
                ("late", "2026-01-01T10:30:00Z", "2026-01-01T11:00:00Z"),
            ],
        )
        self.assertEqual(result["unbooked"], ["miss"])

    def test_booking_empty_and_offset_normalization(self):
        empty = book_slots([], [])
        self.assertEqual(empty, {"booked": [], "unbooked": [], "free_after": []})
        free = _free(("2026-01-01T11:00:00+02:00", "2026-01-01T12:00:00+02:00"))
        result = book_slots(
            free,
            [BookingRequest("a", 30, earliest_start="2026-01-01T11:10:00+02:00")],
        )
        self.assertEqual(
            result["booked"],
            [{"booking_id": "a", "start": "2026-01-01T09:10:00Z", "end": "2026-01-01T09:40:00Z", "priority": 0}],
        )
        self.assertEqual(
            result["free_after"],
            [
                {"start": "2026-01-01T09:00:00Z", "end": "2026-01-01T09:10:00Z"},
                {"start": "2026-01-01T09:40:00Z", "end": "2026-01-01T10:00:00Z"},
            ],
        )

    def test_booking_skips_short_gaps_and_uses_earliest_interval(self):
        free = _free(
            ("2026-01-01T09:00:00Z", "2026-01-01T09:20:00Z"),
            ("2026-01-01T10:00:00Z", "2026-01-01T11:30:00Z"),
        )
        result = book_slots(
            free,
            [
                BookingRequest("b", 60),
                BookingRequest("a", 20, earliest_start="2026-01-01T09:15:00Z"),
                BookingRequest("c", 10, earliest_start="2026-01-01T09:05:00Z"),
            ],
            buffer_minutes=5,
        )
        self.assertEqual(
            [(r["booking_id"], r["start"], r["end"]) for r in result["booked"]],
            [
                ("c", "2026-01-01T09:05:00Z", "2026-01-01T09:15:00Z"),
                ("b", "2026-01-01T10:00:00Z", "2026-01-01T11:00:00Z"),
                ("a", "2026-01-01T11:05:00Z", "2026-01-01T11:25:00Z"),
            ],
        )
        self.assertEqual(result["unbooked"], [])

    def test_booking_latest_boundary_and_earliest_interval_choice(self):
        free = _free(
            ("2026-01-01T09:00:00Z", "2026-01-01T10:00:00Z"),
            ("2026-01-01T11:00:00Z", "2026-01-01T12:00:00Z"),
        )
        result = book_slots(
            free,
            [BookingRequest("a", 30), BookingRequest("b", 30, latest_end="2026-01-01T10:00:00Z")],
        )
        self.assertEqual([(r["booking_id"], r["start"]) for r in result["booked"]], [
            ("a", "2026-01-01T09:00:00Z"),
            ("b", "2026-01-01T09:30:00Z"),
        ])
        result2 = book_slots(
            free,
            [BookingRequest("x", 60, latest_end="2026-01-01T09:00:00Z")],
        )
        self.assertEqual(result2["unbooked"], ["x"])

    def test_booking_equal_priority_preserves_input_order(self):
        free = _free(("2026-01-01T09:00:00Z", "2026-01-01T10:00:00Z"))
        result = book_slots(
            free,
            [BookingRequest("z", 30, priority=2), BookingRequest("a", 30, priority=2)],
        )
        self.assertEqual([r["booking_id"] for r in result["booked"]], ["z", "a"])
'''

HIDDEN = r'''

from timeslots.booking import BookingRequest, book_slots


def _free(*pairs):
    return [{"start": start, "end": end} for start, end in pairs]


def check_booking_validation_atomic_and_types():
    free = _free(("2026-01-01T09:00:00Z", "2026-01-01T10:00:00Z"))
    bad_calls = [
        (free, "bad", {}),
        (free, [object()], {}),
        (free, [BookingRequest("", 30)], {}),
        (free, [BookingRequest("a", 0)], {}),
        (free, [BookingRequest("a", 30.0)], {}),
        (free, [BookingRequest("a", 30, priority=False)], {}),
        (free, [BookingRequest("a", 30), BookingRequest("a", 10)], {}),
        (free, [BookingRequest("a", 30, earliest_start="2026-01-01T10:00:00Z", latest_end="2026-01-01T10:00:00Z")], {}),
        (free, [BookingRequest("a", 30, earliest_start="2026-01-01T10:00:00Z", latest_end="2026-01-01T09:00:00Z")], {}),
        (free, [], {"buffer_minutes": -1}),
        (free, [], {"buffer_minutes": True}),
        ([{"start": "2026-01-01T10:00:00Z", "end": "2026-01-01T09:00:00Z"}], [], {}),
    ]
    for free_arg, req_arg, kwargs in bad_calls:
        try:
            book_slots(free_arg, req_arg, **kwargs)
        except TimeSlotError:
            continue
        raise AssertionError(f"expected validation failure for {req_arg!r}/{kwargs!r}")
    return "booking validation"


def check_booking_priority_and_interval_selection():
    free = _free(
        ("2026-01-01T09:00:00Z", "2026-01-01T10:00:00Z"),
        ("2026-01-01T11:00:00Z", "2026-01-01T12:00:00Z"),
    )
    result = book_slots(
        free,
        [
            BookingRequest("late", 30, earliest_start="2026-01-01T11:15:00Z"),
            BookingRequest("low", 30, priority=1),
            BookingRequest("high", 30, priority=9),
        ],
    )
    assert [(r["booking_id"], r["start"], r["end"]) for r in result["booked"]] == [
        ("high", "2026-01-01T09:00:00Z", "2026-01-01T09:30:00Z"),
        ("low", "2026-01-01T09:30:00Z", "2026-01-01T10:00:00Z"),
        ("late", "2026-01-01T11:15:00Z", "2026-01-01T11:45:00Z"),
    ], result
    assert result["unbooked"] == []
    return "booking priority and interval selection"


def check_booking_buffer_free_after_and_unbooked():
    free = _free(("2026-01-01T09:00:00Z", "2026-01-01T10:30:00Z"))
    result = book_slots(
        free,
        [
            BookingRequest("a", 30),
            BookingRequest("b", 30),
            BookingRequest("c", 30),
        ],
        buffer_minutes=10,
    )
    assert [(r["booking_id"], r["start"], r["end"]) for r in result["booked"]] == [
        ("a", "2026-01-01T09:00:00Z", "2026-01-01T09:30:00Z"),
        ("b", "2026-01-01T09:40:00Z", "2026-01-01T10:10:00Z"),
    ], result
    assert result["unbooked"] == ["c"], result
    assert result["free_after"] == [
        {"start": "2026-01-01T10:20:00Z", "end": "2026-01-01T10:30:00Z"}
    ], result
    free2 = _free(("2026-01-01T09:00:00Z", "2026-01-01T10:00:00Z"))
    result2 = book_slots(free2, [BookingRequest("a", 20)], buffer_minutes=15)
    assert result2["free_after"] == [
        {"start": "2026-01-01T09:35:00Z", "end": "2026-01-01T10:00:00Z"}
    ], result2
    return "buffer and free_after"


def check_booking_latest_earliest_boundaries():
    free = _free(("2026-01-01T09:00:00Z", "2026-01-01T10:00:00Z"))
    result = book_slots(
        free,
        [
            BookingRequest("fit", 30, earliest_start="2026-01-01T09:10:00Z", latest_end="2026-01-01T09:40:00Z"),
            BookingRequest("miss", 60, earliest_start="2026-01-01T09:40:00Z", latest_end="2026-01-01T09:41:00Z"),
        ],
    )
    assert [(r["booking_id"], r["start"], r["end"]) for r in result["booked"]] == [
        ("fit", "2026-01-01T09:10:00Z", "2026-01-01T09:40:00Z")
    ], result
    assert result["unbooked"] == ["miss"], result
    result2 = book_slots(
        free,
        [BookingRequest("equal", 30, latest_end="2026-01-01T09:30:00Z")],
    )
    assert result2["booked"][0]["end"] == "2026-01-01T09:30:00Z", result2
    return "latest and earliest boundaries"


def check_booking_offsets_and_free_after_residual():
    free = _free(
        ("2026-01-01T11:00:00+02:00", "2026-01-01T12:00:00+02:00"),
        ("2026-01-01T10:30:00Z", "2026-01-01T10:40:00Z"),
    )
    result = book_slots(
        free,
        [BookingRequest("a", 20, earliest_start="2026-01-01T11:10:00+02:00")],
        buffer_minutes=5,
    )
    assert result["booked"] == [
        {"booking_id": "a", "start": "2026-01-01T09:10:00Z", "end": "2026-01-01T09:30:00Z", "priority": 0}
    ], result
    assert result["free_after"] == [
        {"start": "2026-01-01T09:00:00Z", "end": "2026-01-01T09:05:00Z"},
        {"start": "2026-01-01T09:35:00Z", "end": "2026-01-01T10:00:00Z"},
        {"start": "2026-01-01T10:30:00Z", "end": "2026-01-01T10:40:00Z"},
    ], result
    return "offset normalization and residual slots"


def check_booking_empty_and_short_gap_skipping():
    assert book_slots([], []) == {"booked": [], "unbooked": [], "free_after": []}
    free = _free(
        ("2026-01-01T09:00:00Z", "2026-01-01T09:20:00Z"),
        ("2026-01-01T09:30:00Z", "2026-01-01T09:50:00Z"),
        ("2026-01-01T10:00:00Z", "2026-01-01T11:00:00Z"),
    )
    result = book_slots(
        free,
        [BookingRequest("a", 25), BookingRequest("b", 10, earliest_start="2026-01-01T09:35:00Z")],
    )
    assert [(r["booking_id"], r["start"], r["end"]) for r in result["booked"]] == [
        ("b", "2026-01-01T09:35:00Z", "2026-01-01T09:45:00Z"),
        ("a", "2026-01-01T10:00:00Z", "2026-01-01T10:25:00Z"),
    ], result
    return "empty input and short gap skipping"
'''

EXTENSION = {
    "files": {
        "timeslots/booking.py": BOOKING_BUGGY,
    },
    "reference_files": {
        "timeslots/booking.py": BOOKING_REFERENCE,
    },
    "tests": TESTS,
    "hidden_checks": {"timeslots_hidden.py": HIDDEN},
    "objective": (
        "booking.BookingRequest/booking.book_slots validates free intervals, buffer_minutes non-bool non-negative "
        "int, requests list/tuple with unique non-empty booking_id, positive non-bool duration_minutes, non-bool int "
        "priority, aware earliest_start/latest_end with earliest < latest when both; processes by priority descending "
        "then input order, chooses earliest fitting start in sorted free intervals with start >= earliest_start and "
        "end <= latest_end (inclusive bound) and end <= interval end, returns booked sorted by start/id with "
        "booking_id/start/end/priority canonical UTC, sorted unbooked ids, and free_after starting from merged free "
        "intervals subtracting each booking expanded by buffer_minutes on both sides."
    ),
}
