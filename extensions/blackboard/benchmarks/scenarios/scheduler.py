"""Scenario 2: scheduler style multi-repo workload."""

from . import scheduler_jobqueue, scheduler_recurrence, scheduler_timeslots

SCENARIO = {
    "id": "scheduler",
    "title": "Scheduling and calendar operations across three repositories",
    "description": (
        "Recurrence expansion (daily/weekly/monthly, week buckets, month-end clamping, UTC "
        "normalization), dependency job scheduler (ordering, DAG cycles, retries, cancellation), "
        "and interval algebra (merge, intersect, subtract, free slots, per-day reports)."
    ),
    "repos": {
        "recurrence": scheduler_recurrence.REPO,
        "jobqueue": scheduler_jobqueue.REPO,
        "timeslots": scheduler_timeslots.REPO,
    },
}
