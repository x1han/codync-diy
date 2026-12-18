"""Scheduler jobqueue expansion: worker leases and run analytics."""

LEASES_REFERENCE = r'''
"""Worker leases with expiry, renewal, reclaim, and ownership checks."""

from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import timedelta, timezone

from .models import JobError
from .timeutil import parse_ts


@dataclass(frozen=True)
class Lease:
    job_id: str
    worker_id: str
    acquired_at: str
    expires_at: str


def _is_int(value):
    return isinstance(value, int) and not isinstance(value, bool)


def _utc(value):
    return parse_ts(value).astimezone(timezone.utc)


def _fmt(value):
    return value.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _validate_id(name, value):
    if not isinstance(value, str) or not value.strip():
        raise JobError(f"{name} must be a non-empty string")


def _validate_ttl(ttl_seconds):
    if not _is_int(ttl_seconds) or ttl_seconds <= 0:
        raise JobError("ttl_seconds must be a positive integer")


class LeaseManager:
    def __init__(self):
        self._leases = {}

    def acquire(self, job_id, worker_id, now_iso, ttl_seconds):
        _validate_id("job_id", job_id)
        _validate_id("worker_id", worker_id)
        _validate_ttl(ttl_seconds)
        now = _utc(now_iso)
        if job_id in self._leases:
            raise JobError(f"job already has a lease: {job_id}")
        expires = now + timedelta(seconds=ttl_seconds)
        lease = Lease(
            job_id=job_id,
            worker_id=worker_id,
            acquired_at=_fmt(now),
            expires_at=_fmt(expires),
        )
        self._leases[job_id] = lease
        return lease

    def renew(self, job_id, worker_id, now_iso, ttl_seconds):
        _validate_id("job_id", job_id)
        _validate_id("worker_id", worker_id)
        _validate_ttl(ttl_seconds)
        lease = self._leases.get(job_id)
        if lease is None:
            raise JobError(f"unknown lease: {job_id}")
        if lease.worker_id != worker_id:
            raise JobError("lease belongs to a different worker")
        now = _utc(now_iso)
        if now >= _utc(lease.expires_at):
            raise JobError("lease has already expired")
        renewed = replace(
            lease,
            expires_at=_fmt(now + timedelta(seconds=ttl_seconds)),
        )
        self._leases[job_id] = renewed
        return renewed

    def release(self, job_id, worker_id):
        _validate_id("job_id", job_id)
        _validate_id("worker_id", worker_id)
        lease = self._leases.get(job_id)
        if lease is None:
            raise JobError(f"unknown lease: {job_id}")
        if lease.worker_id != worker_id:
            raise JobError("lease belongs to a different worker")
        return self._leases.pop(job_id)

    def expired(self, now_iso):
        now = _utc(now_iso)
        return sorted(
            job_id
            for job_id, lease in self._leases.items()
            if _utc(lease.expires_at) <= now
        )

    def reclaim(self, now_iso):
        now = _utc(now_iso)
        reclaimed = []
        for job_id in list(self._leases):
            lease = self._leases[job_id]
            if _utc(lease.expires_at) <= now:
                reclaimed.append(lease)
                del self._leases[job_id]
        reclaimed.sort(key=lambda lease: lease.job_id)
        return reclaimed

    def active(self, now_iso):
        now = _utc(now_iso)
        leases = [
            lease
            for lease in self._leases.values()
            if _utc(lease.expires_at) > now
        ]
        leases.sort(key=lambda lease: lease.job_id)
        return leases
'''

ANALYTICS_REFERENCE = r'''
"""Summaries for finished job runs."""

from __future__ import annotations

from .models import JobError
from .timeutil import parse_ts


def _is_int(value):
    return isinstance(value, int) and not isinstance(value, bool)


def _half_up(numerator, denominator):
    return (2 * numerator + denominator) // (2 * denominator)


def percentile(values, p):
    if not _is_int(p) or not 1 <= p <= 100:
        raise JobError("percentile must be an integer in 1..100")
    if not isinstance(values, (list, tuple)):
        raise JobError("values must be a list or tuple")
    if not values:
        return None
    ordered = sorted(values)
    index = (p * len(ordered) + 99) // 100 - 1
    return ordered[index]


def summarize_runs(runs):
    if not isinstance(runs, (list, tuple)):
        raise JobError("runs must be a list or tuple")
    seen = set()
    records = []
    for run in runs:
        if not isinstance(run, dict):
            raise JobError("each run must be a dict")
        job_id = run.get("job_id")
        if not isinstance(job_id, str) or not job_id.strip():
            raise JobError("job_id must be a non-empty string")
        if job_id in seen:
            raise JobError(f"duplicate job_id: {job_id}")
        seen.add(job_id)
        started = parse_ts(run.get("started_at"))
        finished = parse_ts(run.get("finished_at"))
        if finished < started:
            raise JobError("finished_at cannot precede started_at")
        deadline = None
        if run.get("deadline") is not None:
            deadline = parse_ts(run.get("deadline"))
        attempts = run.get("attempts", 1)
        if not _is_int(attempts) or attempts < 1:
            raise JobError("attempts must be a positive integer")
        duration = int((finished - started).total_seconds())
        late = deadline is not None and finished > deadline
        records.append(
            {
                "job_id": job_id,
                "duration": duration,
                "late": late,
                "attempts": attempts,
            }
        )
    durations = [record["duration"] for record in records]
    late_ids = sorted(record["job_id"] for record in records if record["late"])
    return {
        "total": len(records),
        "on_time": len(records) - len(late_ids),
        "late": len(late_ids),
        "late_job_ids": late_ids,
        "retry_attempts": sum(record["attempts"] - 1 for record in records),
        "mean_duration_seconds": _half_up(sum(durations), len(durations))
        if durations
        else 0,
        "p50_duration_seconds": percentile(durations, 50),
        "p95_duration_seconds": percentile(durations, 95),
        "min_duration_seconds": min(durations) if durations else None,
        "max_duration_seconds": max(durations) if durations else None,
    }
'''

LEASES_BUGGY = (
    LEASES_REFERENCE
    .replace(
        "        if job_id in self._leases:\n            raise JobError(f\"job already has a lease: {job_id}\")\n",
        "",
    )
    .replace(
        "        if now >= _utc(lease.expires_at):\n            raise JobError(\"lease has already expired\")\n",
        "        if now > _utc(lease.expires_at):\n            raise JobError(\"lease has already expired\")\n",
    )
    .replace(
        "        if lease.worker_id != worker_id:\n            raise JobError(\"lease belongs to a different worker\")\n        return self._leases.pop(job_id)",
        "        return self._leases.pop(job_id)",
    )
    .replace(
        "            if _utc(lease.expires_at) <= now",
        "            if _utc(lease.expires_at) < now",
    )
    .replace(
        "            if _utc(lease.expires_at) <= now:\n                reclaimed.append(lease)",
        "            if _utc(lease.expires_at) < now:\n                reclaimed.append(lease)",
    )
    .replace(
        "def _validate_ttl(ttl_seconds):\n    if not _is_int(ttl_seconds) or ttl_seconds <= 0:\n        raise JobError(\"ttl_seconds must be a positive integer\")\n",
        "def _validate_ttl(ttl_seconds):\n    return None\n",
    )
)

ANALYTICS_BUGGY = (
    ANALYTICS_REFERENCE
    .replace(
        "    index = (p * len(ordered) + 99) // 100 - 1",
        "    index = (p * len(ordered)) // 100 - 1",
    )
    .replace(
        "        \"mean_duration_seconds\": _half_up(sum(durations), len(durations))\n        if durations\n        else 0,",
        "        \"mean_duration_seconds\": sum(durations) // len(durations)\n        if durations\n        else 0,",
    )
    .replace(
        "        late = deadline is not None and finished > deadline",
        "        late = deadline is not None and finished >= deadline",
    )
    .replace(
        "        \"retry_attempts\": sum(record[\"attempts\"] - 1 for record in records),",
        "        \"retry_attempts\": sum(record[\"attempts\"] for record in records),",
    )
)

TESTS = r'''

from jobqueue.analytics import percentile, summarize_runs
from jobqueue.leases import Lease, LeaseManager


class JobQueueExpansionTests(unittest.TestCase):
    def test_lease_acquire_validation_and_duplicate(self):
        manager = LeaseManager()
        with self.assertRaises(JobError):
            manager.acquire("", "w1", "2026-01-01T00:00:00Z", 10)
        with self.assertRaises(JobError):
            manager.acquire("j1", "", "2026-01-01T00:00:00Z", 10)
        with self.assertRaises(JobError):
            manager.acquire("j1", "w1", "2026-01-01T00:00:00Z", 0)
        with self.assertRaises(JobError):
            manager.acquire("j1", "w1", "2026-01-01T00:00:00Z", True)
        lease = manager.acquire("j1", "w1", "2026-01-01T02:00:00+02:00", 30)
        self.assertEqual(lease, Lease("j1", "w1", "2026-01-01T00:00:00Z", "2026-01-01T00:00:30Z"))
        with self.assertRaises(JobError):
            manager.acquire("j1", "w2", "2026-01-01T00:00:10Z", 30)

    def test_lease_renew_owner_and_expiry_boundary(self):
        manager = LeaseManager()
        manager.acquire("j1", "w1", "2026-01-01T00:00:00Z", 10)
        with self.assertRaises(JobError):
            manager.renew("j1", "w2", "2026-01-01T00:00:05Z", 10)
        with self.assertRaises(JobError):
            manager.renew("missing", "w1", "2026-01-01T00:00:05Z", 10)
        renewed = manager.renew("j1", "w1", "2026-01-01T00:00:09Z", 20)
        self.assertEqual(renewed.acquired_at, "2026-01-01T00:00:00Z")
        self.assertEqual(renewed.expires_at, "2026-01-01T00:00:29Z")
        with self.assertRaises(JobError):
            manager.renew("j1", "w1", "2026-01-01T00:00:29Z", 20)
        with self.assertRaises(JobError):
            manager.renew("j1", "w1", "2026-01-01T00:00:30Z", 20)

    def test_lease_release_and_ownership(self):
        manager = LeaseManager()
        manager.acquire("j1", "w1", "2026-01-01T00:00:00Z", 10)
        with self.assertRaises(JobError):
            manager.release("j1", "w2")
        with self.assertRaises(JobError):
            manager.release("missing", "w1")
        lease = manager.release("j1", "w1")
        self.assertEqual(lease.job_id, "j1")
        self.assertEqual(manager.active("2026-01-01T00:00:01Z"), [])

    def test_lease_expired_reclaim_and_active_ordering(self):
        manager = LeaseManager()
        manager.acquire("b", "w1", "2026-01-01T00:00:00Z", 10)
        manager.acquire("a", "w2", "2026-01-01T00:00:00Z", 5)
        self.assertEqual(manager.expired("2026-01-01T00:00:04Z"), [])
        self.assertEqual(manager.expired("2026-01-01T00:00:05Z"), ["a"])
        self.assertEqual([l.job_id for l in manager.active("2026-01-01T00:00:05Z")], ["b"])
        reclaimed = manager.reclaim("2026-01-01T00:00:10Z")
        self.assertEqual([l.job_id for l in reclaimed], ["a", "b"])
        self.assertEqual(manager.active("2026-01-01T00:00:10Z"), [])
        self.assertEqual(manager.expired("2026-01-01T00:00:10Z"), [])
        with self.assertRaises(JobError):
            manager.release("a", "w2")

    def test_run_summary_validation(self):
        with self.assertRaises(JobError):
            summarize_runs("bad")
        with self.assertRaises(JobError):
            summarize_runs([{"job_id": "a", "started_at": "2026-01-01T00:01:00Z", "finished_at": "2026-01-01T00:00:00Z"}])
        with self.assertRaises(JobError):
            summarize_runs([{"job_id": "", "started_at": "2026-01-01T00:00:00Z", "finished_at": "2026-01-01T00:00:00Z"}])
        with self.assertRaises(JobError):
            summarize_runs([
                {"job_id": "a", "started_at": "2026-01-01T00:00:00Z", "finished_at": "2026-01-01T00:00:00Z"},
                {"job_id": "a", "started_at": "2026-01-01T00:00:00Z", "finished_at": "2026-01-01T00:00:00Z"},
            ])
        with self.assertRaises(JobError):
            summarize_runs([{"job_id": "a", "started_at": "2026-01-01T00:00:00Z", "finished_at": "2026-01-01T00:00:01Z", "attempts": 0}])
        with self.assertRaises(JobError):
            summarize_runs([{"job_id": "a", "started_at": "2026-01-01T00:00:00", "finished_at": "2026-01-01T00:00:01Z"}])

    def test_run_summary_late_boundaries_and_retries(self):
        runs = [
            {"job_id": "a", "started_at": "2026-01-01T00:00:00Z", "finished_at": "2026-01-01T00:01:00Z", "deadline": "2026-01-01T00:01:00Z", "attempts": 1},
            {"job_id": "b", "started_at": "2026-01-01T00:00:00Z", "finished_at": "2026-01-01T00:02:00Z", "deadline": "2026-01-01T02:02:00+02:00", "attempts": 2},
            {"job_id": "c", "started_at": "2026-01-01T00:00:00Z", "finished_at": "2026-01-01T00:03:00Z", "deadline": "2026-01-01T00:02:59+00:00", "attempts": 4},
        ]
        result = summarize_runs(runs)
        self.assertEqual(result["total"], 3)
        self.assertEqual(result["on_time"], 2)
        self.assertEqual(result["late"], 1)
        self.assertEqual(result["late_job_ids"], ["c"])
        self.assertEqual(result["retry_attempts"], 0 + 1 + 3)

    def test_run_summary_durations_and_percentiles(self):
        empty = summarize_runs([])
        self.assertEqual(empty["total"], 0)
        self.assertEqual(empty["mean_duration_seconds"], 0)
        self.assertIsNone(empty["p50_duration_seconds"])
        self.assertIsNone(empty["min_duration_seconds"])
        runs = [
            {"job_id": "a", "started_at": "2026-01-01T00:00:00Z", "finished_at": "2026-01-01T00:00:01Z"},
            {"job_id": "b", "started_at": "2026-01-01T00:00:00Z", "finished_at": "2026-01-01T00:00:02Z"},
            {"job_id": "c", "started_at": "2026-01-01T00:00:00Z", "finished_at": "2026-01-01T00:00:10Z"},
            {"job_id": "d", "started_at": "2026-01-01T00:00:00Z", "finished_at": "2026-01-01T00:00:20Z"},
        ]
        result = summarize_runs(runs)
        self.assertEqual(result["mean_duration_seconds"], 8)
        self.assertEqual(result["p50_duration_seconds"], 2)
        self.assertEqual(result["p95_duration_seconds"], 20)
        self.assertEqual(result["min_duration_seconds"], 1)
        self.assertEqual(result["max_duration_seconds"], 20)

    def test_percentile_validation_and_nearest_rank(self):
        self.assertIsNone(percentile([], 50))
        values = [1, 2, 3, 4]
        self.assertEqual(percentile(values, 1), 1)
        self.assertEqual(percentile(values, 25), 1)
        self.assertEqual(percentile(values, 50), 2)
        self.assertEqual(percentile(values, 75), 3)
        self.assertEqual(percentile(values, 95), 4)
        self.assertEqual(percentile(values, 100), 4)
        for bad in [0, 101, True, 50.0, "50"]:
            with self.assertRaises(JobError):
                percentile(values, bad)

    def test_run_summary_deadline_offsets_and_mean_half_up(self):
        runs = [
            {"job_id": "x", "started_at": "2026-01-01T00:00:00Z", "finished_at": "2026-01-01T00:00:01Z", "deadline": "2026-01-01T02:00:00+02:00"},
            {"job_id": "y", "started_at": "2026-01-01T00:00:00Z", "finished_at": "2026-01-01T00:00:02Z"},
        ]
        result = summarize_runs(runs)
        self.assertEqual(result["late_job_ids"], ["x"])
        self.assertEqual(result["mean_duration_seconds"], 2)
'''

HIDDEN = r'''

from jobqueue.analytics import percentile, summarize_runs
from jobqueue.leases import LeaseManager


def check_lease_validation_duplicate_and_ttl():
    manager = LeaseManager()
    for args in [
        ("", "w", "2026-01-01T00:00:00Z", 5),
        ("j", "", "2026-01-01T00:00:00Z", 5),
        ("j", "w", "2026-01-01T00:00:00", 5),
        ("j", "w", "2026-01-01T00:00:00Z", 0),
        ("j", "w", "2026-01-01T00:00:00Z", -1),
        ("j", "w", "2026-01-01T00:00:00Z", False),
    ]:
        try:
            manager.acquire(*args)
        except JobError:
            continue
        raise AssertionError(f"expected acquire rejection for {args!r}")
    manager.acquire("j", "w", "2026-01-01T00:00:00Z", 5)
    try:
        manager.acquire("j", "w2", "2026-01-01T00:00:01Z", 5)
    except JobError:
        pass
    else:
        raise AssertionError("duplicate lease accepted")
    return "lease validation and duplicate"


def check_lease_renew_boundary_ownership_and_expired_set():
    manager = LeaseManager()
    manager.acquire("j", "w1", "2026-01-01T00:00:00Z", 10)
    try:
        manager.renew("j", "w2", "2026-01-01T00:00:01Z", 10)
    except JobError:
        pass
    else:
        raise AssertionError("renew by wrong worker accepted")
    try:
        manager.renew("j", "w1", "2026-01-01T00:00:10Z", 10)
    except JobError:
        pass
    else:
        raise AssertionError("renew at expiry accepted")
    assert manager.expired("2026-01-01T00:00:09Z") == []
    assert manager.expired("2026-01-01T00:00:10Z") == ["j"]
    return "renew and expired boundary"


def check_lease_release_reclaim_and_active_ordering():
    manager = LeaseManager()
    manager.acquire("b", "w1", "2026-01-01T00:00:00Z", 20)
    manager.acquire("a", "w2", "2026-01-01T00:00:00Z", 5)
    manager.acquire("c", "w3", "2026-01-01T00:00:00Z", 10)
    try:
        manager.release("a", "w1")
    except JobError:
        pass
    else:
        raise AssertionError("release by wrong worker accepted")
    assert [l.job_id for l in manager.active("2026-01-01T00:00:05Z")] == ["b", "c"]
    reclaimed = manager.reclaim("2026-01-01T00:00:10Z")
    assert [l.job_id for l in reclaimed] == ["a", "c"]
    assert [l.job_id for l in manager.active("2026-01-01T00:00:10Z")] == ["b"]
    assert manager.release("b", "w1").job_id == "b"
    assert manager.active("2026-01-01T00:00:10Z") == []
    return "reclaim and active ordering"


def check_run_summary_validation_and_empty():
    bad_runs = [
        "x",
        [None],
        [{"job_id": "a", "started_at": "2026-01-01T00:00:00Z", "finished_at": "2025-12-31T23:59:59Z"}],
        [{"job_id": "a", "started_at": "2026-01-01T00:00:00Z", "finished_at": "2026-01-01T00:00:01Z", "attempts": True}],
        [{"job_id": "a", "started_at": "2026-01-01T00:00:00Z", "finished_at": "2026-01-01T00:00:01Z", "deadline": "2026-01-01T00:00:00"}],
        [
            {"job_id": "a", "started_at": "2026-01-01T00:00:00Z", "finished_at": "2026-01-01T00:00:01Z"},
            {"job_id": "a", "started_at": "2026-01-01T00:00:00Z", "finished_at": "2026-01-01T00:00:01Z"},
        ],
    ]
    for runs in bad_runs:
        try:
            summarize_runs(runs)
        except JobError:
            continue
        raise AssertionError(f"expected validation failure for {runs!r}")
    empty = summarize_runs([])
    assert empty == {
        "total": 0,
        "on_time": 0,
        "late": 0,
        "late_job_ids": [],
        "retry_attempts": 0,
        "mean_duration_seconds": 0,
        "p50_duration_seconds": None,
        "p95_duration_seconds": None,
        "min_duration_seconds": None,
        "max_duration_seconds": None,
    }, empty
    return "run validation and empty summary"


def check_run_summary_deadline_timezones_and_late_boundary():
    runs = [
        {"job_id": "a", "started_at": "2026-01-01T00:00:00Z", "finished_at": "2026-01-01T00:01:00Z", "deadline": "2026-01-01T00:01:00Z", "attempts": 1},
        {"job_id": "b", "started_at": "2026-01-01T00:00:00Z", "finished_at": "2026-01-01T00:02:00Z", "deadline": "2026-01-01T02:02:00+02:00", "attempts": 2},
        {"job_id": "c", "started_at": "2026-01-01T00:00:00Z", "finished_at": "2026-01-01T00:03:00Z", "deadline": "2026-01-01T02:02:59+02:00", "attempts": 4},
    ]
    result = summarize_runs(runs)
    assert result["late_job_ids"] == ["c"], result
    assert result["on_time"] == 2 and result["late"] == 1, result
    assert result["retry_attempts"] == 4, result
    return "deadline offsets and strict lateness"


def check_run_summary_percentile_mean_and_ordering():
    assert percentile([10], 1) == 10 and percentile([10], 100) == 10
    assert percentile([1, 2, 3, 4, 5], 50) == 3
    assert percentile([1, 2, 3, 4], 95) == 4
    assert percentile([5, 1, 3], 1) == 1
    for bad in [0, 101, False, 2.5, None]:
        try:
            percentile([1], bad)
        except JobError:
            continue
        raise AssertionError(f"expected percentile rejection for {bad!r}")
    runs = [
        {"job_id": "a", "started_at": "2026-01-01T00:00:00Z", "finished_at": "2026-01-01T00:00:01Z", "attempts": 1},
        {"job_id": "b", "started_at": "2026-01-01T00:00:00Z", "finished_at": "2026-01-01T00:00:02Z", "attempts": 2},
        {"job_id": "c", "started_at": "2026-01-01T00:00:00Z", "finished_at": "2026-01-01T00:00:10Z", "attempts": 1},
        {"job_id": "d", "started_at": "2026-01-01T00:00:00Z", "finished_at": "2026-01-01T00:00:20Z", "attempts": 5},
    ]
    result = summarize_runs(runs)
    assert result["mean_duration_seconds"] == 8, result
    assert result["p50_duration_seconds"] == 2, result
    assert result["p95_duration_seconds"] == 20, result
    assert result["min_duration_seconds"] == 1 and result["max_duration_seconds"] == 20
    assert result["retry_attempts"] == 5, result
    return "percentile, half-up mean and ordering"
'''

EXTENSION = {
    "files": {
        "jobqueue/leases.py": LEASES_BUGGY,
        "jobqueue/analytics.py": ANALYTICS_BUGGY,
    },
    "reference_files": {
        "jobqueue/leases.py": LEASES_REFERENCE,
        "jobqueue/analytics.py": ANALYTICS_REFERENCE,
    },
    "tests": TESTS,
    "hidden_checks": {"jobqueue_hidden.py": HIDDEN},
    "objective": (
        "leases.LeaseManager validates non-empty job/worker ids, positive non-bool ttl, aware timestamps, stores "
        "Lease(job_id, worker_id, acquired_at, expires_at) in canonical UTC Z; acquire rejects duplicate job lease; "
        "renew requires existing owner lease with now strictly before expires_at and resets expires_at=now+ttl "
        "preserving acquired_at; release requires owner and removes; expired returns sorted job ids with "
        "expires_at <= now; reclaim removes expired leases and returns them sorted by job_id; active returns sorted "
        "leases with expires_at > now. analytics.percentile validates sorted input list and p non-bool int 1..100, "
        "returns None for empty, and uses nearest-rank ceil(p*n/100); summarize_runs validates unique non-empty job_id, "
        "aware started/finished with finished >= started, optional aware deadline, positive non-bool attempts, "
        "computes integer duration seconds, strict lateness finished > deadline, on-time/late/late_job_ids, "
        "retry_attempts=sum(attempts-1), half-up mean, p50/p95, min/max."
    ),
}
