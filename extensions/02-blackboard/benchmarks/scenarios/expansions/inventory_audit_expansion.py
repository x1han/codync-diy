"""Audit scenario expansion: archive verification and retention policy."""

ARCHIVE_REFERENCE = r'''
"""Canonical audit archives with digest verification and restore."""

from __future__ import annotations

import copy
import hashlib
import json

from .models import AuditError, Event
from .timeutil import canonical_ts, parse_ts


def _is_int(value):
    return isinstance(value, int) and not isinstance(value, bool)


def _validate_event(event):
    if not isinstance(event, Event):
        raise AuditError("archive entries must be Event instances")
    if not _is_int(event.seq) or event.seq <= 0:
        raise AuditError("event seq must be a positive integer")
    canonical = canonical_ts(parse_ts(event.ts))
    for name, value in (
        ("actor", event.actor),
        ("action", event.action),
        ("target", event.target),
    ):
        if not isinstance(value, str) or not value.strip():
            raise AuditError(f"{name} must be a non-empty string")
    if not _is_int(event.amount_cents):
        raise AuditError("amount_cents must be an integer")
    if not isinstance(event.meta, dict):
        raise AuditError("meta must be a dict")
    return canonical


def _canonical_event(event):
    return {
        "seq": event.seq,
        "ts": canonical_ts(parse_ts(event.ts)),
        "actor": event.actor,
        "action": event.action,
        "target": event.target,
        "amount_cents": event.amount_cents,
        "meta": copy.deepcopy(event.meta),
    }


def _canonical_json(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _digest(payload):
    return hashlib.sha256(_canonical_json(payload).encode("utf-8")).hexdigest()


def build_archive(events, created_at):
    if not isinstance(events, (list, tuple)):
        raise AuditError("events must be a list or tuple")
    created = canonical_ts(parse_ts(created_at))
    previous_seq = 0
    canonical_events = []
    for event in events:
        _validate_event(event)
        if event.seq <= previous_seq:
            raise AuditError("event seq values must be strictly increasing")
        previous_seq = event.seq
        canonical_events.append(_canonical_event(event))
    payload = {
        "version": 1,
        "created_at": created,
        "count": len(canonical_events),
        "events": canonical_events,
    }
    return {**payload, "digest": _digest(payload)}


def archive_bytes(archive):
    result = verify_archive(archive)
    if not result["valid"]:
        raise AuditError(f"invalid archive: {result['reason']}")
    return (_canonical_json(archive) + "\n").encode("utf-8")


def verify_archive(data):
    if isinstance(data, (bytes, bytearray)):
        try:
            data = bytes(data).decode("utf-8")
        except UnicodeDecodeError:
            return {"valid": False, "reason": "invalid-json", "count": 0}
    if isinstance(data, str):
        try:
            data = json.loads(data)
        except json.JSONDecodeError:
            return {"valid": False, "reason": "invalid-json", "count": 0}
    if not isinstance(data, dict):
        return {"valid": False, "reason": "invalid-shape", "count": 0}
    required = ("version", "created_at", "count", "events", "digest")
    if any(key not in data for key in required):
        return {"valid": False, "reason": "invalid-shape", "count": 0}
    if data.get("version") != 1:
        return {"valid": False, "reason": "unsupported-version", "count": 0}
    events = data.get("events")
    if not isinstance(events, list):
        return {"valid": False, "reason": "invalid-shape", "count": 0}
    if not _is_int(data.get("count")) or data.get("count") != len(events):
        return {"valid": False, "reason": "count-mismatch", "count": len(events)}
    try:
        created = canonical_ts(parse_ts(data.get("created_at")))
    except AuditError:
        return {"valid": False, "reason": "invalid-created-at", "count": len(events)}
    if created != data.get("created_at"):
        return {"valid": False, "reason": "invalid-created-at", "count": len(events)}
    previous_seq = 0
    try:
        for raw in events:
            if not isinstance(raw, dict):
                return {"valid": False, "reason": "invalid-event", "count": len(events)}
            event = Event(
                seq=raw.get("seq"),
                ts=raw.get("ts"),
                actor=raw.get("actor"),
                action=raw.get("action"),
                target=raw.get("target"),
                amount_cents=raw.get("amount_cents"),
                meta=raw.get("meta"),
            )
            _validate_event(event)
            if _canonical_event(event) != raw:
                return {"valid": False, "reason": "invalid-event", "count": len(events)}
            if event.seq <= previous_seq:
                return {"valid": False, "reason": "non-increasing-seq", "count": len(events)}
            previous_seq = event.seq
    except AuditError:
        return {"valid": False, "reason": "invalid-event", "count": len(events)}
    payload = {
        "version": data["version"],
        "created_at": data["created_at"],
        "count": data["count"],
        "events": events,
    }
    if data.get("digest") != _digest(payload):
        return {"valid": False, "reason": "digest-mismatch", "count": len(events)}
    return {"valid": True, "reason": None, "count": len(events)}


def restore_events(data):
    result = verify_archive(data)
    if not result["valid"]:
        raise AuditError(f"invalid archive: {result['reason']}")
    parsed = json.loads(data) if isinstance(data, (str, bytes, bytearray)) else data
    return [
        Event(
            seq=raw["seq"],
            ts=raw["ts"],
            actor=raw["actor"],
            action=raw["action"],
            target=raw["target"],
            amount_cents=raw["amount_cents"],
            meta=copy.deepcopy(raw["meta"]),
        )
        for raw in parsed["events"]
    ]
'''

RETENTION_REFERENCE = r'''
"""Retention policy evaluation."""

from __future__ import annotations

from datetime import timedelta

from .models import AuditError, Event
from .timeutil import parse_date, parse_ts, utc_date


def _is_int(value):
    return isinstance(value, int) and not isinstance(value, bool)


def evaluate_retention(events, rules, as_of):
    as_of_date = parse_date(as_of)
    if not isinstance(rules, dict):
        raise AuditError("rules must be a dict")
    cleaned = {}
    for action, days in rules.items():
        if not isinstance(action, str) or not action.strip():
            raise AuditError("rule actions must be non-empty strings")
        if not _is_int(days) or days < 0:
            raise AuditError("retain_days must be a non-negative integer")
        cleaned[action] = days
    if not isinstance(events, (list, tuple)):
        raise AuditError("events must be a list or tuple")
    checked = []
    for event in events:
        if not isinstance(event, Event):
            raise AuditError("events must be Event instances")
        parse_ts(event.ts)
        checked.append(event)
    cutoffs = {
        action: (as_of_date - timedelta(days=days)).isoformat()
        for action, days in sorted(cleaned.items())
    }
    expired = []
    retained = []
    for event in checked:
        if event.action in cleaned:
            days = cleaned[event.action]
        elif "*" in cleaned:
            days = cleaned["*"]
        else:
            retained.append(event)
            continue
        cutoff = as_of_date - timedelta(days=days)
        if utc_date(event.ts) < cutoff:
            expired.append(event)
        else:
            retained.append(event)
    return {
        "expired": expired,
        "retained": retained,
        "cutoffs": cutoffs,
        "expired_count": len(expired),
        "retained_count": len(retained),
    }
'''

ARCHIVE_BUGGY = (
    ARCHIVE_REFERENCE
    .replace(
        "        \"ts\": canonical_ts(parse_ts(event.ts)),",
        "        \"ts\": event.ts,",
    )
    .replace(
        "    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(\",\", \":\"))",
        "    return json.dumps(value, sort_keys=True)",
    )
    .replace(
        "        if event.seq <= previous_seq:\n            raise AuditError(\"event seq values must be strictly increasing\")\n",
        "",
    )
    .replace(
        "            if event.seq <= previous_seq:\n                return {\"valid\": False, \"reason\": \"non-increasing-seq\", \"count\": len(events)}\n",
        "",
    )
    .replace(
        "def restore_events(data):\n    result = verify_archive(data)\n    if not result[\"valid\"]:\n        raise AuditError(f\"invalid archive: {result['reason']}\")\n",
        "def restore_events(data):\n",
    )
)

RETENTION_BUGGY = (
    RETENTION_REFERENCE
    .replace(
        "        if not _is_int(days) or days < 0:\n            raise AuditError(\"retain_days must be a non-negative integer\")\n",
        "",
    )
    .replace(
        "        elif \"*\" in cleaned:\n            days = cleaned[\"*\"]\n        else:\n            retained.append(event)\n            continue",
        "        elif \"*\" in cleaned:\n            days = cleaned[\"*\"]\n        else:\n            days = 0",
    )
    .replace(
        "        if utc_date(event.ts) < cutoff:",
        "        if parse_date(event.ts[:10]) <= cutoff:",
    )
)

TESTS = r'''

from audit.archive import archive_bytes, build_archive, restore_events, verify_archive
from audit.retention import evaluate_retention


class AuditExpansionTests(unittest.TestCase):
    def test_archive_build_canonical_digest_and_ts(self):
        events = [
            Event(1, "2026-01-01T12:00:00+02:00", "alice", "post", "acct", 100, {"b": 1, "a": "é"}),
            Event(2, "2026-01-01T10:05:00Z", "bob", "edit", "acct", -20),
        ]
        archive = build_archive(events, "2026-01-02T00:00:00Z")
        self.assertEqual(archive["version"], 1)
        self.assertEqual(archive["count"], 2)
        self.assertEqual([e["ts"] for e in archive["events"]], [
            "2026-01-01T10:00:00Z",
            "2026-01-01T10:05:00Z",
        ])
        import hashlib
        import json
        payload = {k: archive[k] for k in ("version", "created_at", "count", "events")}
        expected = hashlib.sha256(
            json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
        ).hexdigest()
        self.assertEqual(archive["digest"], expected)
        result = verify_archive(archive)
        self.assertEqual(result, {"valid": True, "reason": None, "count": 2})
        raw = archive_bytes(archive)
        self.assertTrue(raw.endswith(b"\n"))
        self.assertEqual(verify_archive(raw), {"valid": True, "reason": None, "count": 2})

    def test_archive_validation_and_errors(self):
        with self.assertRaises(AuditError):
            build_archive([Event(1, "2026-01-01T10:00:00", "a", "x", "t")], "2026-01-02T00:00:00Z")
        with self.assertRaises(AuditError):
            build_archive([Event(0, "2026-01-01T10:00:00Z", "a", "x", "t")], "2026-01-02T00:00:00Z")
        with self.assertRaises(AuditError):
            build_archive([Event(2, "2026-01-01T10:00:00Z", "a", "x", "t"), Event(1, "2026-01-01T10:00:00Z", "a", "x", "t")], "2026-01-02T00:00:00Z")
        with self.assertRaises(AuditError):
            build_archive([Event(1, "2026-01-01T10:00:00Z", "a", "x", "t", meta=[])], "2026-01-02T00:00:00Z")
        with self.assertRaises(AuditError):
            build_archive("bad", "2026-01-02T00:00:00Z")

    def test_archive_tamper_detection_and_restore(self):
        archive = build_archive(
            [Event(1, "2026-01-01T10:00:00Z", "a", "x", "t", 10), Event(2, "2026-01-01T10:01:00Z", "b", "y", "u", 20)],
            "2026-01-02T00:00:00Z",
        )
        restored = restore_events(archive)
        self.assertEqual([e.seq for e in restored], [1, 2])
        self.assertEqual(restored[0].meta, {})
        tampered = dict(archive)
        tampered["events"] = [dict(archive["events"][0]), dict(archive["events"][1])]
        tampered["events"][1]["actor"] = "mallory"
        self.assertEqual(verify_archive(tampered)["reason"], "digest-mismatch")
        with self.assertRaises(AuditError):
            restore_events(tampered)
        reordered = dict(archive)
        reordered["events"] = [archive["events"][1], archive["events"][0]]
        self.assertFalse(verify_archive(reordered)["valid"])
        bad_count = dict(archive)
        bad_count["count"] = 5
        self.assertEqual(verify_archive(bad_count)["reason"], "count-mismatch")
        self.assertEqual(verify_archive("{not json")["reason"], "invalid-json")
        self.assertEqual(verify_archive([])["reason"], "invalid-shape")

    def test_archive_str_and_bad_created_at(self):
        archive = build_archive([], "2026-01-01T00:00:00Z")
        self.assertEqual(archive["count"], 0)
        self.assertEqual(archive["events"], [])
        self.assertEqual(verify_archive(archive)["valid"], True)
        bad = dict(archive)
        bad["created_at"] = "2026-01-01 00:00:00"
        self.assertFalse(verify_archive(bad)["valid"])

    def test_retention_boundaries_rules_and_utc_dates(self):
        events = [
            Event(1, "2026-01-01T23:30:00-02:00", "a", "post", "t"),  # UTC 2026-01-02
            Event(2, "2026-01-11T00:00:00Z", "a", "post", "t"),
            Event(3, "2026-01-10T23:59:59Z", "a", "post", "t"),
            Event(4, "2026-01-10T00:00:00Z", "a", "other", "t"),
            Event(5, "2026-01-10T00:00:00Z", "a", "unknown", "t"),
            Event(6, "2025-12-31T23:59:59Z", "a", "post", "t"),
        ]
        result = evaluate_retention(events, {"post": 10, "other": 0}, "2026-01-11")
        self.assertEqual(result["cutoffs"], {"other": "2026-01-11", "post": "2026-01-01"})
        self.assertEqual([e.seq for e in result["expired"]], [4, 6])
        self.assertEqual([e.seq for e in result["retained"]], [1, 2, 3, 5])
        self.assertEqual(result["expired_count"], 2)
        self.assertEqual(result["retained_count"], 4)

    def test_retention_validation_and_wildcard(self):
        events = [
            Event(1, "2026-01-01T00:00:00Z", "a", "post", "t"),
            Event(2, "2026-01-05T00:00:00Z", "a", "edit", "t"),
        ]
        result = evaluate_retention(events, {"*": 3}, "2026-01-05")
        self.assertEqual([e.seq for e in result["expired"]], [1])
        self.assertEqual([e.seq for e in result["retained"]], [2])
        self.assertEqual(evaluate_retention(events, {}, "2026-01-05")["retained"], events)
        with self.assertRaises(AuditError):
            evaluate_retention(events, {"post": -1}, "2026-01-05")
        with self.assertRaises(AuditError):
            evaluate_retention(events, {"post": True}, "2026-01-05")
        with self.assertRaises(AuditError):
            evaluate_retention(events, {"": 1}, "2026-01-05")
        with self.assertRaises(AuditError):
            evaluate_retention(events, [], "2026-01-05")
        with self.assertRaises(AuditError):
            evaluate_retention([Event(1, "2026-01-01T00:00:00", "a", "post", "t")], {}, "2026-01-05")
'''

HIDDEN = r'''

from audit.archive import archive_bytes, build_archive, restore_events, verify_archive
from audit.retention import evaluate_retention


def check_archive_digest_canonical_and_ts_normalization():
    import hashlib
    import json
    archive = build_archive(
        [
            Event(1, "2026-01-01T00:30:00+02:00", "a", "post", "t", 10, {"z": "ü", "a": [1, 2]}),
            Event(3, "2026-01-01T01:00:00Z", "b", "edit", "t", -5),
        ],
        "2026-01-02T03:04:05+01:00",
    )
    assert archive["created_at"] == "2026-01-02T02:04:05Z", archive
    assert [e["ts"] for e in archive["events"]] == [
        "2025-12-31T22:30:00Z",
        "2026-01-01T01:00:00Z",
    ], archive
    payload = {k: archive[k] for k in ("version", "created_at", "count", "events")}
    expected = hashlib.sha256(
        json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()
    assert archive["digest"] == expected, archive
    assert verify_archive(archive_bytes(archive)) == {"valid": True, "reason": None, "count": 2}
    return "archive digest and timestamp normalization"


def check_archive_validation_atomic_and_seq():
    for events in [
        [Event(1, "2026-01-01T00:00:00Z", "a", "post", "t"), Event(1, "2026-01-01T00:00:00Z", "a", "post", "t")],
        [Event(3, "2026-01-01T00:00:00Z", "a", "post", "t"), Event(2, "2026-01-01T00:00:00Z", "a", "post", "t")],
        [Event(1, "2026-01-01T00:00:00Z", "a", "post", "t", True)],
        [Event(1, "2026-01-01T00:00:00Z", "a", "post", "t", 1, {"k": object()})],
    ]:
        try:
            build_archive(events, "2026-01-02T00:00:00Z")
        except (AuditError, TypeError):
            continue
        raise AssertionError(f"expected archive validation failure for {events!r}")
    return "archive sequence and field validation"


def check_archive_tamper_reorder_count_and_restore():
    archive = build_archive(
        [Event(1, "2026-01-01T00:00:00Z", "a", "post", "t", 1), Event(2, "2026-01-01T00:01:00Z", "b", "post", "t", 2)],
        "2026-01-02T00:00:00Z",
    )
    reordered = dict(archive)
    reordered["events"] = [archive["events"][1], archive["events"][0]]
    assert verify_archive(reordered)["valid"] is False
    assert verify_archive(reordered)["reason"] in ("non-increasing-seq", "digest-mismatch")
    tampered = dict(archive)
    tampered["events"] = [dict(archive["events"][0]), dict(archive["events"][1])]
    tampered["events"][0]["meta"] = {"injected": True}
    assert verify_archive(tampered) == {"valid": False, "reason": "digest-mismatch", "count": 2}
    try:
        restore_events(tampered)
    except AuditError:
        pass
    else:
        raise AssertionError("restore accepted tampered archive")
    raw = archive_bytes(archive)
    restored = restore_events(raw)
    assert [e.seq for e in restored] == [1, 2]
    assert verify_archive(b"not-json")["reason"] == "invalid-json"
    assert verify_archive({"version": 1})["reason"] == "invalid-shape"
    return "tamper, reorder, count and restore"


def check_retention_utc_boundary_and_missing_rules():
    events = [
        Event(1, "2026-01-01T23:30:00-02:00", "a", "post", "t"),  # UTC Jan 2
        Event(2, "2026-01-11T00:00:00Z", "a", "post", "t"),
        Event(3, "2026-01-01T00:00:00Z", "a", "post", "t"),  # exactly cutoff
        Event(4, "2026-01-10T00:00:00Z", "a", "other", "t"),
        Event(5, "2026-01-10T00:00:00Z", "a", "unknown", "t"),
        Event(6, "2025-12-31T23:59:59Z", "a", "post", "t"),
    ]
    result = evaluate_retention(events, {"post": 10, "other": 0}, "2026-01-11")
    assert result["cutoffs"] == {"other": "2026-01-11", "post": "2026-01-01"}, result
    assert [e.seq for e in result["expired"]] == [4, 6], result
    assert [e.seq for e in result["retained"]] == [1, 2, 3, 5], result
    return "retention UTC dates and boundaries"


def check_retention_validation_wildcard_and_order():
    events = [
        Event(1, "2026-01-01T00:00:00Z", "a", "post", "t"),
        Event(2, "2026-01-05T00:00:00Z", "a", "edit", "t"),
        Event(3, "2026-01-05T00:00:00Z", "a", "post", "t"),
    ]
    assert [e.seq for e in evaluate_retention(events, {"*": 3}, "2026-01-05")["expired"]] == [1]
    assert [e.seq for e in evaluate_retention(events, {"*": 3}, "2026-01-05")["retained"]] == [2, 3]
    assert [e.seq for e in evaluate_retention(events, {"post": 0}, "2026-01-05")["expired"]] == [1]
    assert [e.seq for e in evaluate_retention(events, {"post": 0}, "2026-01-05")["retained"]] == [2, 3]
    assert [e.seq for e in evaluate_retention(events, {}, "2026-01-05")["retained"]] == [1, 2, 3]
    for rules in [{"post": -1}, {"post": True}, {"": 1}, [], None]:
        try:
            evaluate_retention(events, rules, "2026-01-05")
        except AuditError:
            continue
        raise AssertionError(f"expected invalid rules {rules!r}")
    try:
        evaluate_retention(events, {}, "bad-date")
    except AuditError:
        pass
    else:
        raise AssertionError("bad as_of accepted")
    return "retention validation and wildcard"
'''

EXTENSION = {
    "files": {
        "audit/archive.py": ARCHIVE_BUGGY,
        "audit/retention.py": RETENTION_BUGGY,
    },
    "reference_files": {
        "audit/archive.py": ARCHIVE_REFERENCE,
        "audit/retention.py": RETENTION_REFERENCE,
    },
    "tests": TESTS,
    "hidden_checks": {"audit_hidden.py": HIDDEN},
    "objective": (
        "archive.build_archive validates Event rows (positive strictly increasing int seq, aware ts canonicalized "
        "to UTC, non-empty actor/action/target, int amount, dict meta), canonicalizes ts/created_at to UTC, computes "
        "SHA-256 hex digest over canonical compact sorted-key ensure_ascii=False JSON of version/created_at/count/events, "
        "archive_bytes returns canonical JSON plus LF, verify_archive accepts dict/str/bytes and returns valid/reason/count "
        "with reasons invalid-json/invalid-shape/unsupported-version/count-mismatch/invalid-created-at/invalid-event/"
        "non-increasing-seq/digest-mismatch, and restore_events verifies before returning deep-copied Events; "
        "retention.evaluate_retention validates rule actions non-empty and retain_days non-negative non-bool ints, "
        "validates Event timestamps, uses '*' default when action missing, retains actions without rule, computes "
        "cutoff=as_of-retain_days and expires events whose UTC date is strictly before cutoff, preserving order and "
        "returning expired/retained/cutoffs/expired_count/retained_count."
    ),
}
