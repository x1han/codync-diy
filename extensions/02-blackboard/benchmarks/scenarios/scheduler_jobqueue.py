"""Scenario 2 repository: job queue scheduler with DAG dependencies."""

REPO = {
    "name": "jobqueue",
    "package": "jobqueue",
    "task_id": "medium-scheduler-jobqueue",
    "title": "Fix job scheduler ordering, DAG validation, retries, and cancellation",
    "objective": (
        "Fix the jobqueue package. timeutil.parse_ts accepts only timezone-aware ISO timestamps (Z or "
        "+/-HH:MM) and raises JobError for naive/invalid values. Job fields: non-empty string id, integer "
        "non-bool priority (higher is more urgent), depends_on collection of unique non-empty dependency ids "
        "(no self-dependency), optional timezone-aware deadline and available_at, and integer non-bool "
        "max_attempts >= 1. Scheduler.add validates the job atomically (unique id, all dependencies already "
        "registered, valid fields) without mutating on error; creation sequence increments only on success. "
        "Scheduler.load(jobs) validates the entire batch (duplicates, unknown/self/cyclic dependencies, field "
        "validation) and replaces scheduler contents atomically on success; on error existing contents are "
        "unchanged. Ordering: higher priority first; ties by earliest deadline with any deadline before jobs "
        "without a deadline; then creation sequence ascending; then id lexicographically. A job is runnable "
        "when state is pending, every dependency state is done, and it is on/after available_at (inclusive; "
        "no available_at means immediately). runnable(now_iso) returns sorted runnable Job objects without "
        "mutation; next_job(now_iso) returns the first runnable Job or None; claim(now_iso, capacity=1) "
        "validates non-bool non-negative capacity, transitions up to capacity runnable jobs to running in "
        "order, increments attempts for each, and returns them (capacity 0 returns []). complete(job_id) "
        "requires running and marks done. fail(job_id, now_iso, retry_delay_seconds=0) requires running, "
        "validates non-bool non-negative delay, returns job to pending with available_at = now + delay when "
        "attempts < max_attempts, otherwise marks failed; returns the new state string. cancel(job_id) "
        "cancels pending or running jobs and raises JobError for unknown or terminal (done/failed/cancelled) "
        "jobs. blocked() returns sorted pending job ids that can never run because a direct or transitive "
        "dependency is failed or cancelled. stats() returns counts for pending/running/done/failed/cancelled "
        "(all keys present). dag.validate_graph raises JobError on duplicate ids, unknown deps, self deps, or "
        "cycles; dag.topological_order(jobs, key_fn=None) returns a deterministic Kahn ordering, choosing "
        "ready jobs by key_fn (default stable id order). Scheduler.topological_order() uses job_sort_key. "
        "Do not modify any file under tests/."
    ),
    "files": {
        ".gitignore": r'''
__pycache__/
*.pyc
.pytest_cache/
''',
        "README.md": r'''
# jobqueue

Deterministic dependency-aware job scheduler with retries and cancellation.

Acceptance command: `python3 -m unittest discover -s tests`
''',
        "jobqueue/__init__.py": r'''
from .dag import topological_order, validate_graph
from .models import Job, JobError
from .ordering import job_sort_key
from .scheduler import Scheduler
from .timeutil import parse_ts

__all__ = [
    "Job",
    "JobError",
    "Scheduler",
    "job_sort_key",
    "parse_ts",
    "topological_order",
    "validate_graph",
]
''',
        "jobqueue/models.py": r'''
"""Job models."""

from __future__ import annotations

from dataclasses import dataclass


class JobError(ValueError):
    """Raised when a job or scheduler operation is invalid."""


@dataclass(frozen=True)
class Job:
    id: str
    priority: int = 0
    depends_on: tuple = ()
    deadline: str | None = None
    available_at: str | None = None
    max_attempts: int = 1
''',
        "jobqueue/timeutil.py": r'''
"""Timestamp helpers."""

from __future__ import annotations

import datetime as _dt

from .models import JobError


def parse_ts(value):
    if not isinstance(value, str):
        raise JobError(f"invalid timestamp: {value!r}")
    try:
        return _dt.datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError as exc:
        raise JobError(f"invalid timestamp: {value!r}") from exc
''',
        "jobqueue/ordering.py": r'''
"""Job ordering helpers."""

from __future__ import annotations

from .models import JobError
from .timeutil import parse_ts


def job_sort_key(job):
    if not isinstance(job, Job):
        raise JobError("expected Job")
    priority = -job.priority
    deadline = 0 if job.deadline is not None else 1
    return (priority, deadline, job.id)
''',
        "jobqueue/dag.py": r'''
"""DAG validation and ordering."""

from __future__ import annotations

from .models import Job, JobError


def validate_graph(jobs):
    jobs = list(jobs)
    seen = set()
    for job in jobs:
        if not isinstance(job, Job):
            raise JobError("expected Job")
        if not isinstance(job.id, str) or not job.id.strip():
            raise JobError("job id must be non-empty")
        if job.id in seen:
            raise JobError(f"duplicate job id: {job.id}")
        seen.add(job.id)
    for job in jobs:
        for dep in job.depends_on:
            if dep == job.id:
                raise JobError("job cannot depend on itself")
    return jobs


def topological_order(jobs, key_fn=None):
    jobs = validate_graph(jobs)
    return [job.id for job in jobs]
''',
        "jobqueue/scheduler.py": r'''
"""Scheduler state machine."""

from __future__ import annotations

from .dag import topological_order, validate_graph
from .models import Job, JobError
from .ordering import job_sort_key
from .timeutil import parse_ts

STATES = ("pending", "running", "done", "failed", "cancelled")


class Scheduler:
    def __init__(self):
        self._jobs = {}
        self._order = []
        self._states = {}
        self._attempts = {}
        self._available = {}
        self._seq = 0

    def jobs(self):
        return [self._jobs[job_id] for job_id in self._order]

    def get(self, job_id):
        if job_id not in self._jobs:
            raise JobError(f"unknown job: {job_id}")
        return self._jobs[job_id]

    def state(self, job_id):
        if job_id not in self._jobs:
            raise JobError(f"unknown job: {job_id}")
        return self._states[job_id]

    def add(self, job):
        if not isinstance(job, Job):
            raise JobError("expected Job")
        if job.id in self._jobs:
            raise JobError("duplicate job id")
        for dep in job.depends_on:
            if dep not in self._jobs:
                raise JobError(f"unknown dependency: {dep}")
        self._jobs[job.id] = job
        self._order.append(job.id)
        self._states[job.id] = "pending"
        self._attempts[job.id] = 0
        self._available[job.id] = job.available_at
        self._seq += 1
        return job

    def load(self, jobs):
        loaded = []
        for job in jobs:
            self._jobs[job.id] = job
            self._order.append(job.id)
            self._states[job.id] = "pending"
            self._attempts[job.id] = 0
            self._available[job.id] = job.available_at
            loaded.append(job)
        return loaded

    def runnable(self, now_iso):
        now = parse_ts(now_iso)
        result = []
        for job_id in self._order:
            if self._states[job_id] != "pending":
                continue
            job = self._jobs[job_id]
            if job.available_at is not None and parse_ts(job.available_at) > now:
                continue
            result.append(job)
        return result

    def next_job(self, now_iso):
        runnable = self.runnable(now_iso)
        return runnable[0] if runnable else None

    def claim(self, now_iso, capacity=1):
        if capacity <= 0:
            return []
        selected = self.runnable(now_iso)[:capacity]
        for job in selected:
            self._states[job.id] = "running"
            self._attempts[job.id] += 1
        return selected

    def complete(self, job_id):
        if self._states.get(job_id) != "running":
            raise JobError("job is not running")
        self._states[job_id] = "done"
        return "done"

    def fail(self, job_id, now_iso, retry_delay_seconds=0):
        if self._states.get(job_id) != "running":
            raise JobError("job is not running")
        self._states[job_id] = "pending"
        return "pending"

    def cancel(self, job_id):
        if job_id not in self._jobs:
            raise JobError("unknown job")
        self._states[job_id] = "cancelled"
        return "cancelled"

    def blocked(self):
        return []

    def stats(self):
        counts = {state: 0 for state in STATES}
        for state in self._states.values():
            counts[state] += 1
        return counts

    def topological_order(self):
        return topological_order(self.jobs(), job_sort_key)
''',
        "tests/test_jobqueue.py": r'''
import unittest

from jobqueue import (
    Job,
    JobError,
    Scheduler,
    job_sort_key,
    parse_ts,
    topological_order,
    validate_graph,
)


class ValidationTests(unittest.TestCase):
    def test_parse_ts_requires_timezone(self):
        self.assertEqual(parse_ts("2026-01-01T02:00:00+02:00").hour, 2)
        with self.assertRaises(JobError):
            parse_ts("2026-01-01T00:00:00")
        with self.assertRaises(JobError):
            parse_ts("bad")

    def test_add_validation_and_atomicity(self):
        scheduler = Scheduler()
        job = Job("a")
        self.assertIs(scheduler.add(job), job)
        with self.assertRaises(JobError):
            scheduler.add(Job("a"))
        for bad in [
            Job("", priority=0),
            Job("b", priority=True),
            Job("b", priority=1.5),
            Job("b", max_attempts=0),
            Job("b", max_attempts=True),
            Job("b", depends_on=("missing",)),
            Job("b", depends_on=("b",)),
            Job("b", deadline="2026-01-01T00:00:00"),
            Job("b", available_at="bad"),
        ]:
            with self.assertRaises(JobError):
                scheduler.add(bad)
        self.assertEqual([j.id for j in scheduler.jobs()], ["a"])

    def test_validate_graph_duplicates_unknown_self_and_cycles(self):
        validate_graph([Job("a"), Job("b", depends_on=("a",))])
        bad_graphs = [
            [Job("a"), Job("a")],
            [Job("a", depends_on=("missing",))],
            [Job("a", depends_on=("a",))],
            [Job("a", depends_on=("b",)), Job("b", depends_on=("a",))],
        ]
        for graph in bad_graphs:
            with self.assertRaises(JobError):
                validate_graph(graph)

    def test_load_validates_atomically_and_replaces(self):
        scheduler = Scheduler()
        scheduler.add(Job("old"))
        bad = [Job("a", depends_on=("b",)), Job("b", depends_on=("a",))]
        with self.assertRaises(JobError):
            scheduler.load(bad)
        self.assertEqual([j.id for j in scheduler.jobs()], ["old"])
        loaded = scheduler.load(
            [Job("a", priority=1), Job("b", depends_on=("a",))]
        )
        self.assertEqual([j.id for j in loaded], ["a", "b"])
        self.assertEqual([j.id for j in scheduler.jobs()], ["a", "b"])
        self.assertEqual(scheduler.state("a"), "pending")


class OrderingTests(unittest.TestCase):
    def test_sort_key_priority_deadline_seq_id(self):
        scheduler = Scheduler()
        jobs = [
            Job("low-late", priority=1, deadline="2026-01-05T00:00:00Z"),
            Job("high-none", priority=5),
            Job("high-early", priority=5, deadline="2026-01-01T00:00:00Z"),
            Job("high-early-b", priority=5, deadline="2026-01-01T02:00:00+02:00"),
            Job("high-a", priority=5, deadline="2026-01-02T00:00:00Z"),
        ]
        for job in jobs:
            scheduler.add(job)
        self.assertEqual(
            [job.id for job in scheduler.runnable("2026-01-01T00:00:00Z")],
            ["high-early", "high-early-b", "high-a", "high-none", "low-late"],
        )
        early = job_sort_key(
            Job("x", priority=2, deadline="2026-01-01T00:00:00Z")
        )
        late = job_sort_key(Job("y", priority=2))
        self.assertEqual(early[0], -2)
        self.assertEqual(early[2], "x")
        self.assertLess(early[1], late[1])

    def test_topological_order_is_deterministic(self):
        jobs = [
            Job("c", priority=1, depends_on=("a",)),
            Job("a", priority=1),
            Job("b", priority=5, depends_on=("a",)),
            Job("d", priority=9),
        ]
        order = topological_order(jobs, job_sort_key)
        self.assertEqual(order, ["d", "a", "b", "c"])


class SchedulingTests(unittest.TestCase):
    def test_runnable_respects_dependencies_and_capacity(self):
        scheduler = Scheduler()
        scheduler.add(Job("root", priority=1))
        scheduler.add(Job("child", priority=9, depends_on=("root",)))
        self.assertEqual(scheduler.next_job("2026-01-01T00:00:00Z").id, "root")
        self.assertEqual(
            [job.id for job in scheduler.claim("2026-01-01T00:00:00Z", 5)], ["root"]
        )
        self.assertEqual(scheduler.state("root"), "running")
        self.assertEqual(scheduler.state("child"), "pending")
        self.assertEqual(scheduler.claim("2026-01-01T00:00:00Z"), [])
        scheduler.complete("root")
        self.assertEqual(scheduler.state("root"), "done")
        claimed = scheduler.claim("2026-01-01T00:00:00Z", 2)
        self.assertEqual([job.id for job in claimed], ["child"])
        self.assertEqual(scheduler.state("child"), "running")
        self.assertEqual(scheduler.complete("child"), "done")
        with self.assertRaises(JobError):
            scheduler.complete("child")

    def test_available_at_boundary_and_capacity_validation(self):
        scheduler = Scheduler()
        scheduler.add(Job("later", available_at="2026-01-02T00:00:00Z"))
        self.assertEqual(scheduler.runnable("2026-01-01T23:59:59Z"), [])
        self.assertEqual(
            [job.id for job in scheduler.claim("2026-01-02T00:00:00Z", 1)], ["later"]
        )
        self.assertEqual(scheduler.claim("2026-01-02T00:00:00Z", 0), [])
        for bad in (-1, True, 1.5):
            with self.assertRaises(JobError):
                scheduler.claim("2026-01-02T00:00:00Z", bad)

    def test_retry_until_max_attempts_and_failure_state(self):
        scheduler = Scheduler()
        scheduler.add(Job("j", max_attempts=2))
        scheduler.claim("2026-01-01T00:00:00Z")
        self.assertEqual(scheduler.fail("j", "2026-01-01T00:00:10Z", 60), "pending")
        self.assertEqual(scheduler.state("j"), "pending")
        self.assertEqual(scheduler.runnable("2026-01-01T00:00:59Z"), [])
        claimed = scheduler.claim("2026-01-01T00:01:10Z")
        self.assertEqual([job.id for job in claimed], ["j"])
        self.assertEqual(scheduler.fail("j", "2026-01-01T00:02:00Z"), "failed")
        self.assertEqual(scheduler.state("j"), "failed")
        self.assertEqual(scheduler.runnable("2026-01-01T03:00:00Z"), [])

    def test_fail_complete_cancel_require_valid_state(self):
        scheduler = Scheduler()
        scheduler.add(Job("a"))
        scheduler.add(Job("b"))
        scheduler.add(Job("c"))
        with self.assertRaises(JobError):
            scheduler.complete("a")
        with self.assertRaises(JobError):
            scheduler.fail("a", "2026-01-01T00:00:00Z")
        scheduler.claim("2026-01-01T00:00:00Z", 3)
        scheduler.complete("a")
        scheduler.fail("b", "2026-01-01T00:00:00Z")
        scheduler.cancel("c")
        for job_id, method in [
            ("a", scheduler.cancel),
            ("b", scheduler.cancel),
            ("c", scheduler.cancel),
        ]:
            with self.assertRaises(JobError):
                method(job_id)
        with self.assertRaises(JobError):
            scheduler.cancel("missing")

    def test_blocked_transitive_and_stats(self):
        scheduler = Scheduler()
        scheduler.add(Job("a"))
        scheduler.add(Job("b", depends_on=("a",)))
        scheduler.add(Job("c", depends_on=("b",)))
        scheduler.add(Job("d"))
        scheduler.claim("2026-01-01T00:00:00Z", 1)
        scheduler.fail("a", "2026-01-01T00:00:00Z")
        self.assertEqual(scheduler.blocked(), ["b", "c"])
        self.assertEqual(
            scheduler.stats(),
            {"pending": 3, "running": 0, "done": 0, "failed": 1, "cancelled": 0},
        )
        self.assertEqual(scheduler.topological_order(), ["a", "b", "c", "d"])

    def test_add_multiple_dependencies_and_duplicate_dep_rejected(self):
        scheduler = Scheduler()
        scheduler.add(Job("a"))
        scheduler.add(Job("b"))
        scheduler.add(Job("c", depends_on=("a", "b")))
        with self.assertRaises(JobError):
            scheduler.add(Job("d", depends_on=("a", "a")))
        self.assertEqual(
            [job.id for job in scheduler.claim("2026-01-01T00:00:00Z", 2)],
            ["a", "b"],
        )
        self.assertEqual(scheduler.runnable("2026-01-01T00:00:00Z"), [])
        scheduler.complete("a")
        scheduler.complete("b")
        self.assertEqual(
            [job.id for job in scheduler.claim("2026-01-01T00:00:00Z", 2)],
            ["c"],
        )

    def test_load_empty_and_topological_default_order(self):
        scheduler = Scheduler()
        scheduler.load([])
        self.assertEqual(scheduler.jobs(), [])
        self.assertEqual(scheduler.stats()["pending"], 0)
        scheduler.load([Job("b", priority=1), Job("a", priority=1)])
        self.assertEqual([j.id for j in scheduler.jobs()], ["b", "a"])
        self.assertEqual(scheduler.topological_order(), ["a", "b"])
        self.assertEqual(topological_order([]), [])

    def test_fail_retry_zero_delay_and_delay_validation(self):
        scheduler = Scheduler()
        scheduler.add(Job("j", max_attempts=2))
        scheduler.claim("2026-01-01T00:00:00Z")
        self.assertEqual(scheduler.fail("j", "2026-01-01T00:00:05Z", 0), "pending")
        self.assertEqual(
            [job.id for job in scheduler.claim("2026-01-01T00:00:05Z")], ["j"]
        )
        for bad_delay in (-1, True, 1.5):
            with self.assertRaises(JobError):
                scheduler.fail("j", "2026-01-01T00:00:06Z", bad_delay)
        self.assertEqual(scheduler.state("j"), "running")
        self.assertEqual(scheduler.fail("j", "2026-01-01T00:00:06Z", 0), "failed")

    def test_unknown_job_errors_and_initial_stats(self):
        scheduler = Scheduler()
        self.assertEqual(
            scheduler.stats(),
            {"pending": 0, "running": 0, "done": 0, "failed": 0, "cancelled": 0},
        )
        for method in (
            lambda: scheduler.get("x"),
            lambda: scheduler.state("x"),
            lambda: scheduler.complete("x"),
            lambda: scheduler.fail("x", "2026-01-01T00:00:00Z"),
            lambda: scheduler.cancel("x"),
        ):
            with self.assertRaises(JobError):
                method()
        scheduler.add(Job("x"))
        self.assertEqual(scheduler.get("x").id, "x")
        self.assertEqual(scheduler.state("x"), "pending")
        self.assertEqual(scheduler.stats()["pending"], 1)


if __name__ == "__main__":
    unittest.main()
''',
    },
    "reference_files": {
        "jobqueue/timeutil.py": r'''
"""Timestamp helpers."""

from __future__ import annotations

import datetime as _dt

from .models import JobError


def parse_ts(value):
    if not isinstance(value, str):
        raise JobError(f"invalid timestamp: {value!r}")
    try:
        parsed = _dt.datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError as exc:
        raise JobError(f"invalid timestamp: {value!r}") from exc
    if parsed.tzinfo is None:
        raise JobError(f"timestamp must include timezone: {value!r}")
    return parsed
''',
        "jobqueue/ordering.py": r'''
"""Job ordering helpers."""

from __future__ import annotations

import datetime as _dt

from .models import Job, JobError
from .timeutil import parse_ts

_FAR_FUTURE = _dt.datetime.max.replace(tzinfo=_dt.timezone.utc)


def job_sort_key(job):
    if not isinstance(job, Job):
        raise JobError("expected Job")
    if not isinstance(job.priority, int) or isinstance(job.priority, bool):
        raise JobError("priority must be an integer")
    if job.deadline is not None:
        deadline_key = (0, parse_ts(job.deadline))
    else:
        deadline_key = (1, _FAR_FUTURE)
    return (-job.priority, deadline_key, job.id)
''',
        "jobqueue/dag.py": r'''
"""DAG validation and ordering."""

from __future__ import annotations

import heapq

from .models import Job, JobError


def _deps(job):
    deps = job.depends_on
    if isinstance(deps, (str, bytes)) or not isinstance(deps, (list, tuple, set)):
        raise JobError("depends_on must be a collection of ids")
    normalized = []
    seen = set()
    for dep in deps:
        if not isinstance(dep, str) or not dep.strip():
            raise JobError("dependency id must be non-empty")
        if dep in seen:
            raise JobError("duplicate dependency")
        seen.add(dep)
        normalized.append(dep)
    return tuple(normalized)


def validate_graph(jobs):
    job_list = list(jobs)
    by_id = {}
    deps_map = {}
    for job in job_list:
        if not isinstance(job, Job):
            raise JobError("expected Job")
        if not isinstance(job.id, str) or not job.id.strip():
            raise JobError("job id must be non-empty")
        if job.id in by_id:
            raise JobError(f"duplicate job id: {job.id}")
        by_id[job.id] = job
        deps = _deps(job)
        if job.id in deps:
            raise JobError("job cannot depend on itself")
        deps_map[job.id] = deps
    for job_id, deps in deps_map.items():
        for dep in deps:
            if dep not in by_id:
                raise JobError(f"unknown dependency: {dep}")
    # Cycle detection with Kahn's algorithm.
    indegree = {job_id: len(deps) for job_id, deps in deps_map.items()}
    children = {job_id: [] for job_id in by_id}
    for job_id, deps in deps_map.items():
        for dep in deps:
            children[dep].append(job_id)
    ready = [job_id for job_id, degree in indegree.items() if degree == 0]
    visited = 0
    while ready:
        job_id = ready.pop()
        visited += 1
        for child in children[job_id]:
            indegree[child] -= 1
            if indegree[child] == 0:
                ready.append(child)
    if visited != len(by_id):
        raise JobError("dependency cycle detected")
    return job_list


def topological_order(jobs, key_fn=None):
    job_list = validate_graph(jobs)
    if key_fn is None:
        key_fn = lambda job: job.id  # noqa: E731
    by_id = {job.id: job for job in job_list}
    deps_map = {job.id: _deps(job) for job in job_list}
    indegree = {job_id: len(deps) for job_id, deps in deps_map.items()}
    children = {job_id: [] for job_id in by_id}
    for job_id, deps in deps_map.items():
        for dep in deps:
            children[dep].append(job_id)
    heap = []
    for job in job_list:
        if indegree[job.id] == 0:
            heapq.heappush(heap, (key_fn(job), job.id))
    order = []
    while heap:
        _, job_id = heapq.heappop(heap)
        order.append(job_id)
        for child in children[job_id]:
            indegree[child] -= 1
            if indegree[child] == 0:
                heapq.heappush(heap, (key_fn(by_id[child]), child))
    if len(order) != len(by_id):
        raise JobError("dependency cycle detected")
    return order
''',
        "jobqueue/scheduler.py": r'''
"""Scheduler state machine."""

from __future__ import annotations

import datetime as _dt

from .dag import _deps, topological_order, validate_graph
from .models import Job, JobError
from .ordering import job_sort_key
from .timeutil import parse_ts

STATES = ("pending", "running", "done", "failed", "cancelled")


def _is_int(value):
    return isinstance(value, int) and not isinstance(value, bool)


class Scheduler:
    def __init__(self):
        self._jobs = {}
        self._order = []
        self._states = {}
        self._attempts = {}
        self._available = {}
        self._seq = {}
        self._seq_counter = 0

    def jobs(self):
        return [self._jobs[job_id] for job_id in self._order]

    def get(self, job_id):
        if job_id not in self._jobs:
            raise JobError(f"unknown job: {job_id}")
        return self._jobs[job_id]

    def state(self, job_id):
        if job_id not in self._jobs:
            raise JobError(f"unknown job: {job_id}")
        return self._states[job_id]

    def _validate_fields(self, job):
        if not isinstance(job, Job):
            raise JobError("expected Job")
        if not isinstance(job.id, str) or not job.id.strip():
            raise JobError("job id must be non-empty")
        if not _is_int(job.priority):
            raise JobError("priority must be an integer")
        if not _is_int(job.max_attempts) or job.max_attempts < 1:
            raise JobError("max_attempts must be a positive integer")
        deps = _deps(job)
        if job.id in deps:
            raise JobError("job cannot depend on itself")
        if job.deadline is not None:
            parse_ts(job.deadline)
        available = None
        if job.available_at is not None:
            available = parse_ts(job.available_at).astimezone(_dt.timezone.utc)
        return deps, available

    def add(self, job):
        deps, available = self._validate_fields(job)
        if job.id in self._jobs:
            raise JobError("duplicate job id")
        for dep in deps:
            if dep not in self._jobs:
                raise JobError(f"unknown dependency: {dep}")
        self._seq_counter += 1
        self._jobs[job.id] = job
        self._order.append(job.id)
        self._states[job.id] = "pending"
        self._attempts[job.id] = 0
        self._available[job.id] = available
        self._seq[job.id] = self._seq_counter
        return job

    def load(self, jobs):
        job_list = validate_graph(jobs)
        prepared = []
        for index, job in enumerate(job_list, start=1):
            _, available = self._validate_fields(job)
            prepared.append((index, job, available))
        self._jobs = {}
        self._order = []
        self._states = {}
        self._attempts = {}
        self._available = {}
        self._seq = {}
        self._seq_counter = 0
        for index, job, available in prepared:
            self._seq_counter = index
            self._jobs[job.id] = job
            self._order.append(job.id)
            self._states[job.id] = "pending"
            self._attempts[job.id] = 0
            self._available[job.id] = available
            self._seq[job.id] = index
        return [job for _, job, _ in prepared]

    def _runnable_ids(self, now_iso):
        now = parse_ts(now_iso).astimezone(_dt.timezone.utc)
        result = []
        for job_id in self._order:
            if self._states[job_id] != "pending":
                continue
            job = self._jobs[job_id]
            if any(self._states[dep] != "done" for dep in _deps(job)):
                continue
            available = self._available[job_id]
            if available is not None and available > now:
                continue
            result.append(job)
        result.sort(
            key=lambda job: (
                job_sort_key(job)[:2],
                self._seq[job.id],
                job.id,
            )
        )
        return result

    def runnable(self, now_iso):
        return list(self._runnable_ids(now_iso))

    def next_job(self, now_iso):
        runnable = self._runnable_ids(now_iso)
        return runnable[0] if runnable else None

    def claim(self, now_iso, capacity=1):
        if not _is_int(capacity) or capacity < 0:
            raise JobError("capacity must be a non-negative integer")
        if capacity == 0:
            return []
        selected = self._runnable_ids(now_iso)[:capacity]
        for job in selected:
            self._states[job.id] = "running"
            self._attempts[job.id] += 1
        return selected

    def complete(self, job_id):
        if self._states.get(job_id) != "running":
            raise JobError("job is not running")
        self._states[job_id] = "done"
        return "done"

    def fail(self, job_id, now_iso, retry_delay_seconds=0):
        if self._states.get(job_id) != "running":
            raise JobError("job is not running")
        if not _is_int(retry_delay_seconds) or retry_delay_seconds < 0:
            raise JobError("retry delay must be a non-negative integer")
        now = parse_ts(now_iso).astimezone(_dt.timezone.utc)
        job = self._jobs[job_id]
        if self._attempts[job_id] < job.max_attempts:
            self._states[job_id] = "pending"
            self._available[job_id] = now + _dt.timedelta(
                seconds=retry_delay_seconds
            )
            return "pending"
        self._states[job_id] = "failed"
        return "failed"

    def cancel(self, job_id):
        if job_id not in self._jobs:
            raise JobError("unknown job")
        if self._states[job_id] not in ("pending", "running"):
            raise JobError("job cannot be cancelled in its current state")
        self._states[job_id] = "cancelled"
        return "cancelled"

    def blocked(self):
        memo = {}

        def is_blocked(job_id):
            if job_id in memo:
                return memo[job_id]
            memo[job_id] = False
            deps = _deps(self._jobs[job_id])
            for dep in deps:
                dep_state = self._states[dep]
                if dep_state in ("failed", "cancelled") or is_blocked(dep):
                    memo[job_id] = True
                    return True
            return False

        blocked = []
        for job_id in self._order:
            if self._states[job_id] != "pending":
                continue
            if is_blocked(job_id):
                blocked.append(job_id)
        return sorted(blocked)

    def stats(self):
        counts = {state: 0 for state in STATES}
        for state in self._states.values():
            counts[state] += 1
        return counts

    def topological_order(self):
        return topological_order(self.jobs(), job_sort_key)
''',
    },
    "hidden_checks": {
        "jobqueue_hidden.py": r'''
from jobqueue import (
    Job,
    JobError,
    Scheduler,
    job_sort_key,
    parse_ts,
    topological_order,
    validate_graph,
)


def check_parse_ts_and_job_field_validation():
    for bad in ["2026-01-01T00:00:00", "2026-01-01", 10, "bad"]:
        try:
            parse_ts(bad)
        except JobError:
            continue
        raise AssertionError(f"expected error for {bad!r}")
    scheduler = Scheduler()
    bad_jobs = [
        Job("x", depends_on=("a", "a")),
        Job("x", depends_on="a"),
        Job("x", max_attempts=0),
        Job("x", priority=False),
        Job("x", deadline="2026-01-01T00:00:00"),
        Job("x", available_at="2026-01-01"),
    ]
    for job in bad_jobs:
        try:
            scheduler.add(job)
        except JobError:
            continue
        raise AssertionError(f"expected rejection for {job!r}")
    assert scheduler.jobs() == []
    return "strict field validation"


def check_load_cycle_and_atomic_replace():
    scheduler = Scheduler()
    scheduler.add(Job("keep"))
    cycles = [
        [Job("a", depends_on=("b",)), Job("b", depends_on=("a",))],
        [Job("a", depends_on=("b",)), Job("b", depends_on=("c",)), Job("c", depends_on=("a",))],
        [Job("a", depends_on=("missing",))],
        [Job("a"), Job("a")],
    ]
    for graph in cycles:
        try:
            scheduler.load(graph)
        except JobError:
            pass
        else:
            raise AssertionError(f"expected rejection for {graph}")
    assert [j.id for j in scheduler.jobs()] == ["keep"]
    assert scheduler.state("keep") == "pending"
    result = scheduler.load([Job("n1", priority=1), Job("n2", depends_on=("n1",))])
    assert [j.id for j in result] == ["n1", "n2"]
    assert [j.id for j in scheduler.jobs()] == ["n1", "n2"]
    return "atomic load and cycle detection"


def check_ordering_deadline_offset_and_seq_ties():
    scheduler = Scheduler()
    scheduler.add(Job("a", priority=2, deadline="2026-01-01T02:00:00+02:00"))
    scheduler.add(Job("b", priority=2, deadline="2026-01-01T00:00:00Z"))
    scheduler.add(Job("c", priority=2, deadline="2026-01-01T01:00:00Z"))
    scheduler.add(Job("d", priority=2))
    scheduler.add(Job("e", priority=3))
    assert [j.id for j in scheduler.runnable("2026-01-01T00:00:00Z")] == [
        "e",
        "a",
        "b",
        "c",
        "d",
    ]
    scheduler2 = Scheduler()
    scheduler2.add(Job("z", priority=1, deadline="2026-01-01T00:00:00Z"))
    scheduler2.add(Job("y", priority=1, deadline="2026-01-01T00:00:00Z"))
    assert [j.id for j in scheduler2.runnable("2026-01-01T00:00:00Z")] == ["z", "y"]
    return "priority, deadline normalization, creation seq"


def check_claim_capacity_atomic_and_available_boundary():
    scheduler = Scheduler()
    scheduler.add(Job("a", available_at="2026-01-01T00:00:00Z"))
    scheduler.add(Job("b", available_at="2026-01-01T00:00:01Z"))
    assert [j.id for j in scheduler.claim("2026-01-01T00:00:00.999999Z", 5)] == ["a"]
    assert scheduler.state("a") == "running" and scheduler.state("b") == "pending"
    assert [j.id for j in scheduler.claim("2026-01-01T00:00:01Z", 1)] == ["b"]
    assert [j.id for j in scheduler.runnable("2026-01-01T00:00:01Z")] == []
    for bad in [-1, True, 1.0, "1"]:
        try:
            scheduler.claim("2026-01-01T00:00:01Z", bad)
        except JobError:
            continue
        raise AssertionError(f"expected error for capacity {bad!r}")
    return "claim capacity and inclusive available_at"


def check_retry_delay_boundary_and_max_attempts():
    scheduler = Scheduler()
    scheduler.add(Job("j", max_attempts=2))
    assert [j.id for j in scheduler.claim("2026-01-01T00:00:00Z")] == ["j"]
    assert scheduler.fail("j", "2026-01-01T00:00:05Z", 10) == "pending"
    assert scheduler.runnable("2026-01-01T00:00:14Z") == []
    assert [j.id for j in scheduler.claim("2026-01-01T00:00:15Z")] == ["j"]
    assert scheduler.fail("j", "2026-01-01T00:00:16Z", 10) == "failed"
    assert scheduler.state("j") == "failed"
    assert scheduler.claim("2026-01-01T09:00:00Z") == []
    for bad_delay in [-1, True, 1.5]:
        scheduler2 = Scheduler()
        scheduler2.add(Job("k", max_attempts=1))
        scheduler2.claim("2026-01-01T00:00:00Z")
        try:
            scheduler2.fail("k", "2026-01-01T00:00:00Z", bad_delay)
        except JobError:
            continue
        raise AssertionError(f"expected delay error for {bad_delay!r}")
    return "retry delay inclusive and attempt exhaustion"


def check_cancel_and_transitive_blocked():
    scheduler = Scheduler()
    scheduler.add(Job("a"))
    scheduler.add(Job("b", depends_on=("a",)))
    scheduler.add(Job("c", depends_on=("b",)))
    scheduler.add(Job("d"))
    scheduler.add(Job("e", depends_on=("d",)))
    scheduler.claim("2026-01-01T00:00:00Z", 2)
    assert scheduler.cancel("a") == "cancelled"
    assert scheduler.cancel("d") == "cancelled"
    assert scheduler.blocked() == ["b", "c", "e"]
    for job_id in ("a", "d", "missing"):
        try:
            scheduler.cancel(job_id)
        except JobError:
            continue
        raise AssertionError(f"cancel should fail for {job_id}"
        )
    return "cancel state guards and transitive blocked"


def check_topological_order_and_cycle_rejection():
    jobs = [
        Job("a", priority=1, depends_on=("c",)),
        Job("b", priority=5),
        Job("c", priority=5),
        Job("d", priority=2, depends_on=("a",)),
    ]
    assert topological_order(jobs, job_sort_key) == ["b", "c", "a", "d"]
    assert topological_order(jobs) == ["b", "c", "a", "d"]
    scheduler = Scheduler()
    scheduler.add(Job("a", priority=1, depends_on=("b",))) if False else None
    try:
        validate_graph([Job("a", depends_on=("a",))])
    except JobError:
        pass
    else:
        raise AssertionError("self cycle accepted")
    return "deterministic Kahn order"


def check_stats_after_mixed_transitions():
    scheduler = Scheduler()
    for job_id in ("a", "b", "c", "d"):
        scheduler.add(Job(job_id))
    scheduler.claim("2026-01-01T00:00:00Z", 4)
    scheduler.complete("a")
    scheduler.fail("b", "2026-01-01T00:00:00Z")
    scheduler.cancel("c")
    assert scheduler.stats() == {
        "pending": 0,
        "running": 1,
        "done": 1,
        "failed": 1,
        "cancelled": 1,
    }, scheduler.stats()
    return "state counts"
''',
    },
}

from .expansions import scheduler_jobqueue_expansion as _expansion  # noqa: E402

REPO["extensions"] = [_expansion.EXTENSION]
