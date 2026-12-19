"""Scenario 1 repository: audit journal, hash chain, reports, CSV export."""

REPO = {
    "name": "audit",
    "package": "audit",
    "task_id": "medium-inventory-audit",
    "title": "Fix audit journal, hash chain, daily reports, and CSV export",
    "objective": (
        "Fix the audit package. timeutil.parse_ts accepts only timezone-aware ISO timestamps (Z or +/-HH:MM "
        "offset) and raises AuditError for naive/invalid values; canonical_ts converts an aware datetime to "
        "UTC formatted YYYY-MM-DDTHH:MM:SSZ; parse_date is strict YYYY-MM-DD and raises AuditError; utc_date "
        "returns the date of a timestamp after normalization to UTC. AuditJournal.append validates an Event "
        "as a whole before mutating: positive non-bool integer seq strictly greater than the previous seq, "
        "valid aware ts, non-empty actor/action/target strings, non-bool integer amount_cents, and a dict "
        "meta; errors raise AuditError without mutation. events_between(start_ts, end_ts, actor=None, "
        "action=None) validates aware timestamps and raises AuditError when start > end, filters "
        "inclusively on both timestamp endpoints by UTC instant and optionally exact actor/action, returns a "
        "new list sorted by (utc instant, seq). latest_by_target returns target -> event with maximum "
        "(utc instant, seq). hashchain: event_hash(prev_hash, event) is SHA-256 hex of canonical JSON "
        "(sort_keys, compact separators, keys prev/seq/ts/actor/action/target/amount_cents/meta) where ts "
        "is canonical_ts(parse_ts(event.ts)); build_chain returns records with event, prev_hash, hash "
        "starting from GENESIS_HASH (64 zeros); verify_chain returns valid/broken_at/checked where it "
        "checks hash recomputation, prev_hash linkage, and strictly increasing seq, reporting the first "
        "broken index (checked = number successfully verified). reports.summarize_by_actor returns actor -> "
        "count and signed net_cents; daily_totals(events, start_date, end_date) uses strict dates and UTC "
        "event dates with inclusive date bounds, raising AuditError for start > end and returning sorted "
        "date rows only for dates with events; top_targets(events, n=3) validates positive non-bool n, "
        "aggregates signed net_cents per target, sorts by (-abs(net_cents), target) and returns up to n "
        "targets. export.to_csv writes header seq,ts,actor,action,target,amount_cents,meta with meta as "
        "compact sorted-key JSON, standard CSV quoting, LF newlines, and trailing newline. "
        "Do not modify any file under tests/."
    ),
    "files": {
        ".gitignore": r'''
__pycache__/
*.pyc
.pytest_cache/
''',
        "README.md": r'''
# audit

Append-only audit journal, canonical hash chain, reporting, and CSV export.

Acceptance command: `python3 -m unittest discover -s tests`
''',
        "audit/__init__.py": r'''
from .export import to_csv
from .hashchain import GENESIS_HASH, build_chain, event_hash, verify_chain
from .journal import AuditJournal
from .models import AuditError, Event
from .reports import daily_totals, summarize_by_actor, top_targets
from .timeutil import canonical_ts, parse_date, parse_ts, utc_date

__all__ = [
    "AuditError",
    "AuditJournal",
    "Event",
    "GENESIS_HASH",
    "build_chain",
    "canonical_ts",
    "daily_totals",
    "event_hash",
    "parse_date",
    "parse_ts",
    "summarize_by_actor",
    "to_csv",
    "top_targets",
    "utc_date",
    "verify_chain",
]
''',
        "audit/models.py": r'''
"""Audit data models."""

from __future__ import annotations

from dataclasses import dataclass, field


class AuditError(ValueError):
    """Raised when an audit operation is invalid."""


@dataclass(frozen=True)
class Event:
    seq: int
    ts: str
    actor: str
    action: str
    target: str
    amount_cents: int = 0
    meta: dict = field(default_factory=dict)
''',
        "audit/timeutil.py": r'''
"""Timestamp and date helpers."""

from __future__ import annotations

import datetime as _dt

from .models import AuditError


def parse_ts(value):
    if not isinstance(value, str):
        raise AuditError(f"invalid timestamp: {value!r}")
    try:
        return _dt.datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError as exc:
        raise AuditError(f"invalid timestamp: {value!r}") from exc


def canonical_ts(value):
    return value.astimezone(_dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_date(value):
    if isinstance(value, _dt.date) and not isinstance(value, _dt.datetime):
        return value
    try:
        return _dt.date.fromisoformat(value)
    except (TypeError, ValueError) as exc:
        raise AuditError(f"invalid date: {value!r}") from exc


def utc_date(ts):
    return parse_date(str(ts)[:10])
''',
        "audit/journal.py": r'''
"""Append-only audit journal."""

from __future__ import annotations

from .models import AuditError, Event
from .timeutil import parse_ts


class AuditJournal:
    def __init__(self):
        self._events = []

    @property
    def events(self):
        return self._events

    def append(self, event):
        # Prototype appends then performs a couple of checks.
        self._events.append(event)
        if not isinstance(event, Event):
            raise AuditError("expected Event")
        if event.seq < 1:
            raise AuditError("seq must be positive")
        return event

    def events_between(self, start_ts, end_ts, actor=None, action=None):
        parse_ts(start_ts)
        parse_ts(end_ts)
        return [
            event
            for event in self._events
            if (actor is None or event.actor == actor)
            and (action is None or event.action == action)
        ]

    def latest_by_target(self):
        latest = {}
        for event in self._events:
            current = latest.get(event.target)
            if current is None or event.seq > current.seq:
                latest[event.target] = event
        return latest
''',
        "audit/hashchain.py": r'''
"""Hash chain over journal events."""

from __future__ import annotations

import hashlib

from .models import AuditError

GENESIS_HASH = "0" * 64


def event_hash(prev_hash, event):
    raw = f"{prev_hash}:{event.seq}:{event.ts}:{event.actor}"
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def build_chain(events):
    chain = []
    prev_hash = GENESIS_HASH
    for event in events:
        digest = event_hash(prev_hash, event)
        chain.append(
            {"seq": event.seq, "event": event, "prev_hash": prev_hash, "hash": digest}
        )
        prev_hash = digest
    return chain


def verify_chain(records):
    prev_hash = GENESIS_HASH
    for index, record in enumerate(records):
        if record.get("prev_hash") != prev_hash:
            return {"valid": False, "broken_at": index, "checked": index}
        prev_hash = record.get("hash")
    return {"valid": True, "broken_at": None, "checked": len(records)}
''',
        "audit/reports.py": r'''
"""Audit aggregation helpers."""

from __future__ import annotations

from .timeutil import parse_date, utc_date


def summarize_by_actor(events):
    result = {}
    for event in events:
        entry = result.setdefault(event.actor, {"count": 0, "net_cents": 0})
        entry["count"] += 1
        entry["net_cents"] += event.amount_cents
    return dict(sorted(result.items()))


def daily_totals(events, start_date, end_date):
    parse_date(start_date)
    parse_date(end_date)
    totals = {}
    for event in events:
        day = str(event.ts)[:10]
        totals[day] = totals.get(day, 0) + event.amount_cents
    return [{"date": day, "net_cents": totals[day]} for day in sorted(totals)]


def top_targets(events, n=3):
    totals = {}
    for event in events:
        totals[event.target] = totals.get(event.target, 0) + event.amount_cents
    ranked = sorted(totals.items(), key=lambda pair: -pair[1])
    return [{"target": target, "net_cents": value} for target, value in ranked[:n]]
''',
        "audit/export.py": r'''
"""Audit CSV export."""

from __future__ import annotations

import json


def to_csv(events):
    lines = ["seq,ts,actor,action,target,amount_cents,meta"]
    for event in events:
        meta = json.dumps(event.meta, sort_keys=True, separators=(",", ":"))
        lines.append(
            f"{event.seq},{event.ts},{event.actor},{event.action},{event.target},"
            f"{event.amount_cents},{meta}"
        )
    return "\n".join(lines) + "\n"
''',
        "tests/test_audit.py": r'''
import unittest
from datetime import datetime

from audit import (
    AuditError,
    AuditJournal,
    Event,
    GENESIS_HASH,
    build_chain,
    canonical_ts,
    daily_totals,
    event_hash,
    parse_date,
    parse_ts,
    summarize_by_actor,
    to_csv,
    top_targets,
    utc_date,
    verify_chain,
)


def make_event(seq=1, ts="2026-01-01T10:00:00Z", actor="alice", action="post", target="acct", amount=100, meta=None):
    return Event(seq, ts, actor, action, target, amount, meta or {})


class TimeutilTests(unittest.TestCase):
    def test_parse_ts_requires_timezone_and_canonicalizes(self):
        self.assertEqual(
            canonical_ts(parse_ts("2026-01-01T02:00:00+02:00")),
            "2026-01-01T00:00:00Z",
        )
        self.assertEqual(
            canonical_ts(parse_ts("2026-01-01T00:00:00Z")),
            "2026-01-01T00:00:00Z",
        )
        with self.assertRaises(AuditError):
            parse_ts("2026-01-01T00:00:00")
        with self.assertRaises(AuditError):
            parse_ts("not-a-timestamp")

    def test_parse_date_strict_and_utc_date_offset(self):
        self.assertEqual(parse_date("2026-01-01").isoformat(), "2026-01-01")
        with self.assertRaises(AuditError):
            parse_date("2026-1-1")
        self.assertEqual(utc_date("2026-01-02T01:00:00+02:00").isoformat(), "2026-01-01")
        self.assertEqual(utc_date("2026-01-01T23:00:00-02:00").isoformat(), "2026-01-02")

    def test_canonical_ts_and_invalid_types(self):
        self.assertEqual(
            canonical_ts(parse_ts("2026-06-01T12:00:00+02:00")),
            "2026-06-01T10:00:00Z",
        )
        with self.assertRaises(AuditError):
            canonical_ts(datetime(2026, 1, 1))
        with self.assertRaises(AuditError):
            parse_ts(None)
        with self.assertRaises(AuditError):
            parse_date(None)


class JournalTests(unittest.TestCase):
    def test_append_validates_atomically(self):
        journal = AuditJournal()
        good = make_event()
        journal.append(good)
        bad_events = [
            make_event(seq=0),
            make_event(seq=2, ts="2026-01-01T00:00:00"),
            make_event(seq=2, actor=""),
            make_event(seq=2, action=" "),
            make_event(seq=2, target=""),
            make_event(seq=2, amount=True),
            Event(2, "2026-01-01T11:00:00Z", "a", "b", "c", 1, "not-a-dict"),
            {"seq": 2},
        ]
        for bad in bad_events:
            with self.assertRaises(AuditError):
                journal.append(bad)
        self.assertEqual(journal.events, [good])

    def test_append_requires_strictly_increasing_seq(self):
        journal = AuditJournal()
        journal.append(make_event(seq=1))
        journal.append(make_event(seq=3))
        with self.assertRaises(AuditError):
            journal.append(make_event(seq=3))
        with self.assertRaises(AuditError):
            journal.append(make_event(seq=2))
        self.assertEqual([e.seq for e in journal.events], [1, 3])

    def test_events_between_inclusive_and_filtered(self):
        journal = AuditJournal()
        e1 = make_event(1, "2026-01-01T10:00:00Z", actor="alice", action="post")
        e2 = make_event(2, "2026-01-01T12:10:00+02:00", actor="bob", action="post")
        e3 = make_event(3, "2026-01-01T10:20:00Z", actor="alice", action="refund")
        for event in (e1, e2, e3):
            journal.append(event)
        self.assertEqual(
            journal.events_between(
                "2026-01-01T10:00:00Z", "2026-01-01T10:10:00Z"
            ),
            [e1, e2],
        )
        self.assertEqual(
            journal.events_between(
                "2026-01-01T00:00:00Z", "2026-01-02T00:00:00Z", actor="alice"
            ),
            [e1, e3],
        )
        self.assertEqual(
            journal.events_between(
                "2026-01-01T00:00:00Z", "2026-01-02T00:00:00Z", action="refund"
            ),
            [e3],
        )
        with self.assertRaises(AuditError):
            journal.events_between("2026-01-02T00:00:00Z", "2026-01-01T00:00:00Z")
        returned = journal.events_between("2026-01-01T00:00:00Z", "2026-01-02T00:00:00Z")
        returned.clear()
        self.assertEqual(len(journal.events), 3)

    def test_latest_by_target_uses_utc_instant_then_seq(self):
        journal = AuditJournal()
        first = make_event(1, "2026-01-01T10:00:00Z", target="a")
        second = make_event(2, "2026-01-01T12:00:00+02:00", target="a")
        third = make_event(3, "2026-01-01T10:00:00Z", target="a", amount=5)
        other = make_event(4, "2026-01-01T09:00:00Z", target="b")
        for event in (first, second, third, other):
            journal.append(event)
        latest = journal.latest_by_target()
        self.assertIs(latest["a"], third)
        self.assertIs(latest["b"], other)

    def test_events_between_chronological_with_ties_and_empty(self):
        journal = AuditJournal()
        late = make_event(1, "2026-01-01T10:20:00Z", action="a")
        early = make_event(2, "2026-01-01T10:00:00Z", action="b")
        tie = make_event(3, "2026-01-01T10:00:00Z", action="c")
        for event in (late, early, tie):
            journal.append(event)
        self.assertEqual(
            journal.events_between("2026-01-01T10:00:00Z", "2026-01-01T10:20:00Z"),
            [early, tie, late],
        )
        self.assertEqual(
            journal.events_between("2026-01-02T00:00:00Z", "2026-01-03T00:00:00Z"),
            [],
        )
        events = journal.events
        events.clear()
        self.assertEqual(len(journal.events), 3)


class HashChainTests(unittest.TestCase):
    def test_build_and_verify_valid_chain(self):
        events = [
            make_event(1, "2026-01-01T10:00:00Z"),
            make_event(2, "2026-01-01T11:00:00Z", amount=50),
        ]
        chain = build_chain(events)
        self.assertEqual(chain[0]["prev_hash"], GENESIS_HASH)
        self.assertEqual(chain[1]["prev_hash"], chain[0]["hash"])
        self.assertEqual(
            verify_chain(chain), {"valid": True, "broken_at": None, "checked": 2}
        )
        self.assertEqual(
            verify_chain([]), {"valid": True, "broken_at": None, "checked": 0}
        )

    def test_verify_detects_tampering_and_sequence_gap(self):
        events = [
            make_event(1, "2026-01-01T10:00:00Z"),
            make_event(2, "2026-01-01T11:00:00Z", amount=50),
        ]
        chain = build_chain(events)
        tampered = [dict(chain[0]), dict(chain[1])]
        tampered[1]["event"] = make_event(2, "2026-01-01T11:00:00Z", amount=999)
        self.assertEqual(
            verify_chain(tampered), {"valid": False, "broken_at": 1, "checked": 1}
        )
        broken_hash = [dict(chain[0]), dict(chain[1])]
        broken_hash[0]["hash"] = "f" * 64
        self.assertEqual(
            verify_chain(broken_hash), {"valid": False, "broken_at": 0, "checked": 0}
        )
        gap = [
            dict(chain[0]),
            dict(chain[1], event=make_event(3, "2026-01-01T11:00:00Z", amount=50)),
        ]
        self.assertFalse(verify_chain(gap)["valid"])

    def test_event_hash_canonical_timestamp_and_meta(self):
        e1 = make_event(1, "2026-01-01T02:00:00+02:00", meta={"b": 2, "a": 1})
        e2 = make_event(1, "2026-01-01T00:00:00Z", meta={"a": 1, "b": 2})
        self.assertEqual(event_hash(GENESIS_HASH, e1), event_hash(GENESIS_HASH, e2))
        e3 = make_event(1, "2026-01-01T00:00:00Z", meta={"a": 1, "b": 3})
        self.assertNotEqual(event_hash(GENESIS_HASH, e2), event_hash(GENESIS_HASH, e3))


class ReportTests(unittest.TestCase):
    def setUp(self):
        self.events = [
            make_event(1, "2026-01-01T10:00:00Z", actor="alice", target="a", amount=100),
            make_event(2, "2026-01-01T11:00:00Z", actor="bob", target="b", amount=-40),
            make_event(3, "2026-01-02T01:00:00+02:00", actor="alice", target="a", amount=-10),
            make_event(4, "2026-01-02T00:00:00Z", actor="bob", target="c", amount=10),
        ]

    def test_summarize_by_actor(self):
        self.assertEqual(
            summarize_by_actor(self.events),
            {
                "alice": {"count": 2, "net_cents": 90},
                "bob": {"count": 2, "net_cents": -30},
            },
        )
        self.assertEqual(summarize_by_actor([]), {})

    def test_daily_totals_inclusive_and_utc_normalized(self):
        self.assertEqual(
            daily_totals(self.events, "2026-01-01", "2026-01-02"),
            [
                {"date": "2026-01-01", "net_cents": 50},
                {"date": "2026-01-02", "net_cents": 10},
            ],
        )
        self.assertEqual(
            daily_totals(self.events, "2026-01-01", "2026-01-01"),
            [{"date": "2026-01-01", "net_cents": 50}],
        )
        self.assertEqual(daily_totals(self.events, "2026-02-01", "2026-02-02"), [])
        with self.assertRaises(AuditError):
            daily_totals(self.events, "2026-01-02", "2026-01-01")
        with self.assertRaises(AuditError):
            daily_totals(self.events, "2026-1-1", "2026-01-02")

    def test_top_targets_ordering_and_validation(self):
        events = [
            make_event(1, target="b", amount=100),
            make_event(2, target="a", amount=-100),
            make_event(3, target="c", amount=25),
            make_event(4, target="d", amount=-60),
        ]
        self.assertEqual(
            top_targets(events, 2),
            [{"target": "a", "net_cents": -100}, {"target": "b", "net_cents": 100}],
        )
        self.assertEqual(top_targets(events, 10)[2], {"target": "d", "net_cents": -60})
        self.assertEqual(top_targets([], 3), [])
        for bad_n in (0, -1, True):
            with self.assertRaises(AuditError):
                top_targets(events, bad_n)


class ExportTests(unittest.TestCase):
    def test_to_csv_quotes_and_canonical_meta(self):
        events = [
            make_event(
                1,
                "2026-01-01T00:00:00Z",
                actor="Alice, Jr.",
                action="post",
                target="acct",
                amount=100,
                meta={"b": "x,y", "a": 1},
            )
        ]
        expected = (
            "seq,ts,actor,action,target,amount_cents,meta\n"
            '1,2026-01-01T00:00:00Z,"Alice, Jr.",post,acct,100,'
            '"{""a"":1,""b"":""x,y""}"\n'
        )
        self.assertEqual(to_csv(events), expected)
        self.assertEqual(to_csv([]), "seq,ts,actor,action,target,amount_cents,meta\n")

    def test_to_csv_quoted_meta_and_negative_amount(self):
        events = [
            make_event(
                7,
                "2026-02-01T00:00:00Z",
                actor="bob",
                action="adjust",
                target="x",
                amount=-25,
                meta={"z": "q,w", "a": [1, 2]},
            )
        ]
        expected = (
            "seq,ts,actor,action,target,amount_cents,meta\n"
            '7,2026-02-01T00:00:00Z,bob,adjust,x,-25,'
            '"{""a"":[1,2],""z"":""q,w""}"\n'
        )
        self.assertEqual(to_csv(events), expected)


if __name__ == "__main__":
    unittest.main()
''',
    },
    "reference_files": {
        "audit/timeutil.py": r'''
"""Timestamp and date helpers."""

from __future__ import annotations

import datetime as _dt

from .models import AuditError


def parse_ts(value):
    if not isinstance(value, str):
        raise AuditError(f"invalid timestamp: {value!r}")
    try:
        parsed = _dt.datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError as exc:
        raise AuditError(f"invalid timestamp: {value!r}") from exc
    if parsed.tzinfo is None:
        raise AuditError(f"timestamp must include timezone: {value!r}")
    return parsed


def canonical_ts(value):
    dt = parse_ts(value) if isinstance(value, str) else value
    if not isinstance(dt, _dt.datetime) or dt.tzinfo is None:
        raise AuditError("canonical_ts requires an aware datetime")
    return dt.astimezone(_dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_date(value):
    if isinstance(value, _dt.date) and not isinstance(value, _dt.datetime):
        return value
    if not isinstance(value, str) or len(value) != 10:
        raise AuditError(f"invalid date: {value!r}")
    try:
        parsed = _dt.date.fromisoformat(value)
    except ValueError as exc:
        raise AuditError(f"invalid date: {value!r}") from exc
    if parsed.isoformat() != value:
        raise AuditError(f"invalid date: {value!r}")
    return parsed


def utc_date(ts):
    return parse_ts(ts).astimezone(_dt.timezone.utc).date()
''',
        "audit/journal.py": r'''
"""Append-only audit journal."""

from __future__ import annotations

from .models import AuditError, Event
from .timeutil import parse_ts


def _is_int(value):
    return isinstance(value, int) and not isinstance(value, bool)


class AuditJournal:
    def __init__(self):
        self._events = []

    @property
    def events(self):
        return list(self._events)

    def _validate(self, event):
        if not isinstance(event, Event):
            raise AuditError("expected Event")
        if not _is_int(event.seq) or event.seq < 1:
            raise AuditError("seq must be a positive integer")
        if self._events and event.seq <= self._events[-1].seq:
            raise AuditError("seq must be strictly increasing")
        parse_ts(event.ts)
        for field_name in ("actor", "action", "target"):
            value = getattr(event, field_name)
            if not isinstance(value, str) or not value.strip():
                raise AuditError(f"{field_name} must be a non-empty string")
        if not _is_int(event.amount_cents):
            raise AuditError("amount_cents must be an integer")
        if not isinstance(event.meta, dict):
            raise AuditError("meta must be a dict")

    def append(self, event):
        self._validate(event)
        self._events.append(event)
        return event

    def events_between(self, start_ts, end_ts, actor=None, action=None):
        start = parse_ts(start_ts)
        end = parse_ts(end_ts)
        if start > end:
            raise AuditError("start_ts must not be after end_ts")
        selected = []
        for event in self._events:
            instant = parse_ts(event.ts)
            if instant < start or instant > end:
                continue
            if actor is not None and event.actor != actor:
                continue
            if action is not None and event.action != action:
                continue
            selected.append((instant, event.seq, event))
        selected.sort(key=lambda item: (item[0], item[1]))
        return [event for _, _, event in selected]

    def latest_by_target(self):
        latest = {}
        latest_key = {}
        for event in self._events:
            key = (parse_ts(event.ts), event.seq)
            current = latest_key.get(event.target)
            if current is None or key > current:
                latest[event.target] = event
                latest_key[event.target] = key
        return latest
''',
        "audit/hashchain.py": r'''
"""Hash chain over journal events."""

from __future__ import annotations

import hashlib
import json

from .models import AuditError, Event
from .timeutil import canonical_ts, parse_ts

GENESIS_HASH = "0" * 64


def event_hash(prev_hash, event):
    if not isinstance(event, Event):
        raise AuditError("expected Event")
    payload = {
        "prev": prev_hash,
        "seq": event.seq,
        "ts": canonical_ts(parse_ts(event.ts)),
        "actor": event.actor,
        "action": event.action,
        "target": event.target,
        "amount_cents": event.amount_cents,
        "meta": event.meta,
    }
    raw = json.dumps(
        payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False
    )
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def build_chain(events):
    chain = []
    prev_hash = GENESIS_HASH
    for event in events:
        digest = event_hash(prev_hash, event)
        chain.append(
            {"seq": event.seq, "event": event, "prev_hash": prev_hash, "hash": digest}
        )
        prev_hash = digest
    return chain


def verify_chain(records):
    prev_hash = GENESIS_HASH
    prev_seq = None
    checked = 0
    for index, record in enumerate(records):
        if not isinstance(record, dict):
            return {"valid": False, "broken_at": index, "checked": checked}
        event = record.get("event")
        if record.get("prev_hash") != prev_hash:
            return {"valid": False, "broken_at": index, "checked": checked}
        if not isinstance(event, Event):
            return {"valid": False, "broken_at": index, "checked": checked}
        if record.get("seq") != event.seq:
            return {"valid": False, "broken_at": index, "checked": checked}
        if prev_seq is not None and event.seq <= prev_seq:
            return {"valid": False, "broken_at": index, "checked": checked}
        if record.get("hash") != event_hash(prev_hash, event):
            return {"valid": False, "broken_at": index, "checked": checked}
        prev_hash = record["hash"]
        prev_seq = event.seq
        checked += 1
    return {"valid": True, "broken_at": None, "checked": checked}
''',
        "audit/reports.py": r'''
"""Audit aggregation helpers."""

from __future__ import annotations

from .models import AuditError
from .timeutil import parse_date, utc_date


def _is_int(value):
    return isinstance(value, int) and not isinstance(value, bool)


def summarize_by_actor(events):
    result = {}
    for event in events:
        entry = result.setdefault(event.actor, {"count": 0, "net_cents": 0})
        entry["count"] += 1
        entry["net_cents"] += event.amount_cents
    return dict(sorted(result.items()))


def daily_totals(events, start_date, end_date):
    start = parse_date(start_date)
    end = parse_date(end_date)
    if start > end:
        raise AuditError("start_date must not be after end_date")
    totals = {}
    for event in events:
        day = utc_date(event.ts)
        if start <= day <= end:
            key = day.isoformat()
            totals[key] = totals.get(key, 0) + event.amount_cents
    return [{"date": day, "net_cents": totals[day]} for day in sorted(totals)]


def top_targets(events, n=3):
    if not _is_int(n) or n < 1:
        raise AuditError("n must be a positive integer")
    totals = {}
    for event in events:
        totals[event.target] = totals.get(event.target, 0) + event.amount_cents
    ranked = sorted(totals.items(), key=lambda pair: (-abs(pair[1]), pair[0]))
    return [{"target": target, "net_cents": value} for target, value in ranked[:n]]
''',
        "audit/export.py": r'''
"""Audit CSV export."""

from __future__ import annotations

import csv
import io
import json


def to_csv(events):
    columns = ["seq", "ts", "actor", "action", "target", "amount_cents", "meta"]
    buffer = io.StringIO(newline="")
    writer = csv.writer(buffer, lineterminator="\n")
    writer.writerow(columns)
    for event in events:
        meta = json.dumps(
            event.meta, sort_keys=True, separators=(",", ":"), ensure_ascii=False
        )
        writer.writerow(
            [
                event.seq,
                event.ts,
                event.actor,
                event.action,
                event.target,
                event.amount_cents,
                meta,
            ]
        )
    return buffer.getvalue()
''',
    },
    "hidden_checks": {
        "audit_hidden.py": r'''
from audit import (
    AuditError,
    AuditJournal,
    Event,
    GENESIS_HASH,
    build_chain,
    canonical_ts,
    daily_totals,
    event_hash,
    parse_date,
    parse_ts,
    summarize_by_actor,
    to_csv,
    top_targets,
    utc_date,
    verify_chain,
)


def ev(seq, ts="2026-01-01T10:00:00Z", actor="a", action="x", target="t", amount=1, meta=None):
    return Event(seq, ts, actor, action, target, amount, {} if meta is None else meta)


def check_timeutil_edges():
    assert parse_ts("2026-01-01T00:00:00Z").utcoffset().total_seconds() == 0
    assert canonical_ts(parse_ts("2025-12-31T23:30:00-01:00")) == "2026-01-01T00:30:00Z"
    for bad in ["2026-01-01T00:00:00", "2026-13-01T00:00:00Z", "", 123, "2026-01-01"]:
        try:
            parse_ts(bad)
        except AuditError:
            continue
        raise AssertionError(f"expected AuditError for {bad!r}")
    assert utc_date("2026-01-01T23:59:59-02:00").isoformat() == "2026-01-02"
    for bad in ["2026-1-1", "2026-02-30", "20260101"]:
        try:
            parse_date(bad)
        except AuditError:
            continue
        raise AssertionError(f"expected AuditError for {bad!r}")
    return "aware timestamps and UTC dates"


def check_journal_append_validation_and_immutability():
    journal = AuditJournal()
    journal.append(ev(1))
    bad = [
        ev(1),
        Event(0, "2026-01-01T10:00:00Z", "a", "x", "t", 1, {}),
        Event(2, "2026-01-01T10:00:00Z", "", "x", "t", 1, {}),
        Event(2, "2026-01-01T10:00:00Z", "a", "", "t", 1, {}),
        Event(2, "2026-01-01T10:00:00Z", "a", "x", "", 1, {}),
        Event(2, "2026-01-01T10:00:00Z", "a", "x", "t", True, {}),
        Event(2, "2026-01-01T10:00:00Z", "a", "x", "t", 1.5, {}),
        Event(2, "2026-01-01T10:00:00Z", "a", "x", "t", 1, []),
        Event(True, "2026-01-01T10:00:00Z", "a", "x", "t", 1, {}),
    ]
    snapshot = journal.events
    for event in bad:
        try:
            journal.append(event)
        except AuditError:
            continue
        raise AssertionError(f"expected rejection for {event!r}")
    assert journal.events == snapshot
    returned = journal.events
    returned.clear()
    assert len(journal.events) == 1
    return "append validates atomically"


def check_events_between_offsets_order_and_endpoints():
    journal = AuditJournal()
    first = ev(1, "2026-01-01T10:30:00Z", actor="a")
    second = ev(2, "2026-01-01T10:00:00Z", actor="b")
    third = ev(3, "2026-01-01T09:59:59Z", actor="a")
    fourth = ev(4, "2026-01-01T12:10:00+02:00", actor="a")
    for event in (first, second, third, fourth):
        journal.append(event)
    got = journal.events_between("2026-01-01T12:00:00+02:00", "2026-01-01T10:30:00Z")
    assert got == [second, fourth, first], got
    assert journal.events_between("2026-01-01T12:10:00+02:00", "2026-01-01T12:10:00+02:00") == [fourth]
    try:
        journal.events_between("2026-01-01T10:00:00Z", "2026-01-01T10:00:00+01:00")
    except AuditError:
        pass
    else:
        raise AssertionError("start after end accepted")
    return "inclusive instant bounds and ordering"


def check_latest_by_target_equal_instants():
    journal = AuditJournal()
    a = ev(1, "2026-01-01T10:00:00Z", target="x")
    b = ev(2, "2026-01-01T12:00:00+02:00", target="x")
    c = ev(3, "2026-01-01T11:00:00Z", target="x")
    for event in (a, b, c):
        journal.append(event)
    assert journal.latest_by_target()["x"] is c
    assert journal.latest_by_target()["x"] is not a
    return "tie-break by seq after UTC normalization"


def check_hash_chain_canonical_and_tamper_detection():
    e1 = ev(1, "2026-01-01T02:00:00+02:00", meta={"z": "q", "a": "b"})
    e2 = ev(2, "2026-01-01T03:00:00+02:00", amount=-5, meta={"nested": {"b": 2, "a": 1}})
    assert event_hash(GENESIS_HASH, e1) == event_hash(
        GENESIS_HASH, ev(1, "2026-01-01T00:00:00Z", meta={"a": "b", "z": "q"})
    )
    chain = build_chain([e1, e2])
    assert verify_chain(chain) == {"valid": True, "broken_at": None, "checked": 2}
    assert len(chain[0]["hash"]) == 64 and chain[0]["prev_hash"] == GENESIS_HASH
    tampered_event = list(chain)
    tampered_event[0] = dict(chain[0], event=ev(1, "2026-01-01T00:00:00Z", actor="mallory", meta={"a": "b", "z": "q"}))
    assert verify_chain(tampered_event) == {"valid": False, "broken_at": 0, "checked": 0}
    tampered_meta = list(chain)
    tampered_meta[1] = dict(chain[1], event=ev(2, "2026-01-01T03:00:00+02:00", amount=-5, meta={"nested": {"a": 1, "b": 2}, "extra": 1}))
    assert verify_chain(tampered_meta) == {"valid": False, "broken_at": 1, "checked": 1}
    bad_seq = [dict(chain[0]), dict(chain[1], seq=1)]
    assert verify_chain(bad_seq)["valid"] is False
    return "canonical hash, meta ordering, tamper detection"


def check_daily_totals_boundaries_and_validation():
    events = [
        ev(1, "2026-01-01T23:30:00-01:00", amount=10),
        ev(2, "2026-01-02T00:30:00+01:00", amount=20),
        ev(3, "2026-01-02T23:59:59Z", amount=-5),
    ]
    rows = daily_totals(events, "2026-01-02", "2026-01-02")
    assert rows == [{"date": "2026-01-02", "net_cents": 5}], rows
    assert daily_totals(events, "2026-01-03", "2026-01-03") == []
    try:
        daily_totals(events, "2026-01-03", "2026-01-02")
    except AuditError:
        pass
    else:
        raise AssertionError("invalid range accepted")
    try:
        daily_totals(events, "2026-1-2", "2026-01-02")
    except AuditError:
        pass
    else:
        raise AssertionError("invalid date accepted")
    return "UTC date bucketing and inclusive bounds"


def check_top_targets_ties_and_empty():
    events = [
        ev(1, target="b", amount=-50),
        ev(2, target="a", amount=50),
        ev(3, target="c", amount=-120),
        ev(4, target="d", amount=120),
    ]
    assert top_targets(events, 2) == [
        {"target": "c", "net_cents": -120},
        {"target": "d", "net_cents": 120},
    ]
    assert top_targets(events, 5)[2:] == [
        {"target": "a", "net_cents": 50},
        {"target": "b", "net_cents": -50},
    ]
    assert top_targets([], 3) == []
    for bad in [0, -1, True, 1.5]:
        try:
            top_targets(events, bad)
        except AuditError:
            continue
        raise AssertionError(f"expected error for n={bad!r}")
    return "abs tie-break and n validation"


def check_csv_export_quotes_newlines_and_meta():
    import csv
    import io

    events = [
        Event(1, "2026-01-01T00:00:00Z", 'a,"b"', "act", "t", -5, {"k": 'v,\n"w"', "z": [1, 2]}),
    ]
    text = to_csv(events)
    assert text.endswith("\n") and "\r" not in text
    assert text.splitlines()[0] == "seq,ts,actor,action,target,amount_cents,meta"
    rows = list(csv.reader(io.StringIO(text)))
    assert len(rows) == 2, rows
    assert rows[1][0] == "1" and rows[1][2] == 'a,"b"' and rows[1][5] == "-5", rows[1]
    assert rows[1][6] == '{"k":"v,\\n\\"w\\"","z":[1,2]}', rows[1][6]
    assert '"a,""b"""' in text
    return "CSV quoting and canonical meta"
''',
    },
}

from .expansions import inventory_audit_expansion as _expansion  # noqa: E402

REPO["extensions"] = [_expansion.EXTENSION]
