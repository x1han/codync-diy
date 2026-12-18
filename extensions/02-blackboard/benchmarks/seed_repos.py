"""Create two deterministic scratch repositories for the dual-repo benchmark.

Each repository has a small multi-file Python package and a pre-written failing
test suite that is frozen for the task (`tests/**`).
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
from pathlib import Path

FIXED_DATE = "2026-01-01T00:00:00Z"

LEDGER_FILES = {
    ".gitignore": "__pycache__/\n*.pyc\n.pytest_cache/\n",
    "README.md": """# ledger

Small double-entry ledger library used as a benchmark repository.

Acceptance command: `python3 -m unittest discover -s tests`
""",
    "ledger/__init__.py": """from .models import Entry, LedgerError, Posting
from .reports import account_balances, trial_balance
from .store import Ledger

__all__ = [
    "Entry",
    "Ledger",
    "LedgerError",
    "Posting",
    "account_balances",
    "trial_balance",
]
""",
    "ledger/models.py": '''"""Core ledger data models."""

from __future__ import annotations

from dataclasses import dataclass


class LedgerError(ValueError):
    """Raised when a ledger entry violates double-entry rules."""


@dataclass(frozen=True)
class Posting:
    account: str
    amount: int


@dataclass(frozen=True)
class Entry:
    date: str
    description: str
    postings: list[Posting]

    def total(self) -> int:
        return sum(posting.amount for posting in self.postings)

    def is_balanced(self) -> bool:
        return self.total() == 0
''',
    "ledger/store.py": '''"""In-memory ledger store."""

from __future__ import annotations

from .models import Entry, LedgerError


class Ledger:
    def __init__(self, entries=None):
        self.entries = list(entries or [])

    def post(self, entry: Entry) -> Entry:
        # Existing prototype: append first, validate later (or never).
        self.entries.append(entry)
        return entry

    def entries_for(self, account=None, start=None, end=None):
        # Existing prototype: returns the backing list without filtering.
        return self.entries
''',
    "ledger/reports.py": '''"""Read-only report helpers over a Ledger."""

from __future__ import annotations

from .models import LedgerError


def account_balances(ledger):
    balances = {}
    for entry in ledger.entries:
        for posting in entry.postings:
            balances[posting.account] = balances.get(posting.account, 0) + abs(
                posting.amount
            )
    return balances


def trial_balance(ledger):
    return [
        (account, amount)
        for account, amount in sorted(account_balances(ledger).items())
    ]
''',
    "tests/test_ledger.py": '''import unittest

from ledger import (
    Entry,
    Ledger,
    LedgerError,
    Posting,
    account_balances,
    trial_balance,
)


def make_entry(date, description, *postings):
    return Entry(date, description, list(postings))


class LedgerTests(unittest.TestCase):
    def setUp(self):
        self.ledger = Ledger()
        self.e1 = make_entry(
            "2026-01-01", "owner investment", Posting("cash", 100), Posting("equity", -100)
        )
        self.e2 = make_entry(
            "2026-01-02", "lunch", Posting("cash", -30), Posting("food", 30)
        )
        self.e3 = make_entry(
            "2026-01-03", "consulting", Posting("cash", 50), Posting("income", -50)
        )

    def test_rejects_unbalanced_entry_without_mutation(self):
        bad = make_entry(
            "2026-01-02",
            "broken",
            Posting("cash", 100),
            Posting("income", -90),
        )
        with self.assertRaises(LedgerError):
            self.ledger.post(bad)
        self.assertEqual(self.ledger.entries, [])

    def test_accepts_balanced_entries_in_order(self):
        for entry in (self.e1, self.e2, self.e3):
            self.assertIs(self.ledger.post(entry), entry)
        self.assertEqual(self.ledger.entries, [self.e1, self.e2, self.e3])

    def test_entries_for_filters_and_returns_new_list(self):
        for entry in (self.e1, self.e2, self.e3):
            self.ledger.post(entry)

        self.assertEqual(
            self.ledger.entries_for(account="food"), [self.e2]
        )
        self.assertEqual(
            self.ledger.entries_for(start="2026-01-02", end="2026-01-02"),
            [self.e2],
        )
        self.assertEqual(
            self.ledger.entries_for(account="cash", start="2026-01-02"),
            [self.e2, self.e3],
        )
        all_entries = self.ledger.entries_for()
        self.assertEqual(all_entries, [self.e1, self.e2, self.e3])
        all_entries.clear()
        self.assertEqual(len(self.ledger.entries), 3)

    def test_account_balances_are_signed_nets(self):
        for entry in (self.e1, self.e2, self.e3):
            self.ledger.post(entry)
        self.assertEqual(
            account_balances(self.ledger),
            {"cash": 120, "equity": -100, "food": 30, "income": -50},
        )

    def test_trial_balance_sorted_nonzero_and_zero_sum(self):
        self.ledger.post(
            make_entry(
                "2026-01-01",
                "open",
                Posting("cash", 100),
                Posting("equity", -100),
            )
        )
        self.ledger.post(
            make_entry(
                "2026-01-02",
                "withdraw",
                Posting("cash", -100),
                Posting("equity", 100),
            )
        )
        self.ledger.post(
            make_entry(
                "2026-01-03",
                "groceries",
                Posting("food", 20),
                Posting("cash", -20),
            )
        )
        self.assertEqual(
            account_balances(self.ledger),
            {"cash": -20, "equity": 0, "food": 20},
        )
        self.assertEqual(
            trial_balance(self.ledger), [("cash", -20), ("food", 20)]
        )
        self.assertEqual(sum(amount for _, amount in trial_balance(self.ledger)), 0)


if __name__ == "__main__":
    unittest.main()
''',
}

REPORT_FILES = {
    ".gitignore": "__pycache__/\n*.pyc\n.pytest_cache/\n",
    "README.md": """# report

Small report aggregation and rendering library used as a benchmark repository.

Acceptance command: `python3 -m unittest discover -s tests`
""",
    "reporting/__init__.py": """from .aggregate import filter_records, sort_records, summarize_by_category
from .data import Record, load_records
from .render import render_csv, render_table

__all__ = [
    "Record",
    "filter_records",
    "load_records",
    "render_csv",
    "render_table",
    "sort_records",
    "summarize_by_category",
]
""",
    "reporting/data.py": '''"""Input records for the report library."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Iterable


@dataclass(frozen=True)
class Record:
    date: str
    category: str
    amount: int
    description: str = ""


def load_records(lines: Iterable[str]) -> list[Record]:
    records = []
    for line in lines:
        date, category, amount, description = line.split(",")
        records.append(Record(date, category, int(amount), description))
    return records
''',
    "reporting/aggregate.py": '''"""Filtering, sorting, and aggregation helpers."""

from __future__ import annotations


def filter_records(records, *, start=None, end=None, category=None):
    # Existing prototype: ignores all filters.
    return list(records)


def summarize_by_category(records):
    totals = {}
    for record in records:
        totals[record.category] = totals.get(record.category, 0) + abs(record.amount)
    return totals


def sort_records(records, *, key="date", reverse=False):
    # Existing prototype: always sorts by date ascending.
    return sorted(records, key=lambda record: record.date)
''',
    "reporting/render.py": '''"""Text and CSV renderers."""

from __future__ import annotations


def render_table(records):
    lines = ["Date Category Amount Description"]
    for record in records:
        lines.append(
            f"{record.date} {record.category} {record.amount} {record.description}"
        )
    return "\\n".join(lines) + "\\n"


def render_csv(records):
    lines = ["date,category,amount,description"]
    for record in records:
        lines.append(
            f"{record.date},{record.category},{record.amount},{record.description}"
        )
    return "\\n".join(lines) + "\\n"
''',
    "tests/test_reporting.py": '''import unittest

from reporting import (
    Record,
    filter_records,
    load_records,
    render_csv,
    render_table,
    sort_records,
    summarize_by_category,
)


class ReportingTests(unittest.TestCase):
    def setUp(self):
        self.records = [
            Record("2026-01-01", "food", 100, "groceries"),
            Record("2026-01-02", "travel", 200, "train"),
            Record("2026-01-03", "food", -50, "refund"),
            Record("2026-01-04", "food", 300, "party"),
        ]

    def test_load_records_skips_header_blanks_and_strips_fields(self):
        lines = [
            "date,category,amount,description",
            "2026-01-02, food , 120 , lunch ",
            "",
            "   ",
            "2026-01-03,travel,-50, taxi ",
            "2026-01-04,books,25,",
        ]
        self.assertEqual(
            load_records(lines),
            [
                Record("2026-01-02", "food", 120, "lunch"),
                Record("2026-01-03", "travel", -50, "taxi"),
                Record("2026-01-04", "books", 25, ""),
            ],
        )

    def test_filter_records_by_date_and_category_preserves_order(self):
        self.assertEqual(
            filter_records(self.records, start="2026-01-02", end="2026-01-04"),
            self.records[1:],
        )
        self.assertEqual(
            filter_records(self.records, category="food"),
            [self.records[0], self.records[2], self.records[3]],
        )
        self.assertEqual(
            filter_records(
                self.records, start="2026-01-03", end="2026-01-03", category="food"
            ),
            [self.records[2]],
        )
        filtered = filter_records(self.records)
        self.assertEqual(filtered, self.records)
        filtered.clear()
        self.assertEqual(len(self.records), 4)

    def test_summarize_by_category_sums_signed_amounts(self):
        self.assertEqual(
            summarize_by_category(self.records),
            {"food": 350, "travel": 200},
        )

    def test_sort_records_by_amount_and_reverse(self):
        by_amount = sort_records(self.records, key="amount")
        self.assertEqual(
            [record.amount for record in by_amount], [-50, 100, 200, 300]
        )
        by_amount_desc = sort_records(self.records, key="amount", reverse=True)
        self.assertEqual(
            [record.amount for record in by_amount_desc], [300, 200, 100, -50]
        )
        self.assertEqual(sort_records(self.records, key="category")[1].category, "food")
        with self.assertRaises(ValueError):
            sort_records(self.records, key="unknown")

    def test_render_table_columns_alignment_and_trailing_newline(self):
        records = [
            Record("2026-01-02", "food", 100, "lunch"),
            Record("2026-01-03", "travel", -50, "taxi ride"),
        ]
        expected = "\\n".join(
            [
                "Date        Category  Amount  Description",
                "----------  --------  ------  -----------",
                "2026-01-02  "
                + "food".ljust(8)
                + "  "
                + "100".rjust(6)
                + "  "
                + "lunch",
                "2026-01-03  "
                + "travel".ljust(8)
                + "  "
                + "-50".rjust(6)
                + "  "
                + "taxi ride",
            ]
        ) + "\\n"
        self.assertEqual(render_table(records), expected)
        for line in expected.splitlines():
            self.assertEqual(line.rstrip(), line)

    def test_render_csv_quotes_descriptions(self):
        records = [
            Record("2026-01-02", "food", 100, "lunch"),
            Record("2026-01-03", "travel", -50, "taxi, ride"),
        ]
        self.assertEqual(
            render_csv(records),
            "date,category,amount,description\\n"
            "2026-01-02,food,100,lunch\\n"
            '2026-01-03,travel,-50,"taxi, ride"\\n',
        )


if __name__ == "__main__":
    unittest.main()
''',
}

TASKS = {
    "ledger": {
        "task_id": "bench-ledger",
        "title": "Fix ledger store filtering and reports",
        "objective": (
            "Fix the ledger library so that Ledger.post rejects unbalanced entries "
            "without mutating the ledger, Ledger.entries_for filters by account and an "
            "inclusive YYYY-MM-DD start/end range and returns a new list, "
            "account_balances nets signed postings per account, and trial_balance "
            "returns sorted non-zero balances. Do not modify any file under tests/."
        ),
        "acceptance_command": "python3 -m unittest discover -s tests",
    },
    "report": {
        "task_id": "bench-report",
        "title": "Fix report loading, aggregation, sorting, and rendering",
        "objective": (
            "Fix the reporting library so that load_records skips an optional header and "
            "blank lines and strips fields, filter_records filters inclusively by start/end "
            "date and category preserving order, summarize_by_category sums signed amounts, "
            "sort_records supports date/amount/category/description with reverse and rejects "
            "unknown keys with ValueError, render_table outputs aligned columns with a dashed "
            "separator and no trailing whitespace, and render_csv quotes fields per CSV rules. "
            "Do not modify any file under tests/."
        ),
        "acceptance_command": "python3 -m unittest discover -s tests",
    },
}


def _git_env() -> dict[str, str]:
    env = os.environ.copy()
    env.update(
        {
            "GIT_AUTHOR_NAME": "Benchmark Seed",
            "GIT_AUTHOR_EMAIL": "benchmark@example.invalid",
            "GIT_COMMITTER_NAME": "Benchmark Seed",
            "GIT_COMMITTER_EMAIL": "benchmark@example.invalid",
            "GIT_AUTHOR_DATE": FIXED_DATE,
            "GIT_COMMITTER_DATE": FIXED_DATE,
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_CONFIG_GLOBAL": os.devnull,
            "GIT_TERMINAL_PROMPT": "0",
        }
    )
    return env


def _write_files(repo: Path, files: dict[str, str]) -> None:
    for rel_path, content in sorted(files.items()):
        target = repo / rel_path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(content.encode("utf-8"))


def seed_repo(name: str, dest: Path) -> dict:
    if name not in ("ledger", "report"):
        raise ValueError(f"unknown benchmark repo: {name}")
    if dest.exists():
        shutil.rmtree(dest)
    dest.mkdir(parents=True)
    files = LEDGER_FILES if name == "ledger" else REPORT_FILES
    _write_files(dest, files)
    env = _git_env()
    subprocess.run(
        ["git", "init", "-q", "-b", "main"],
        cwd=str(dest),
        env=env,
        check=True,
    )
    subprocess.run(["git", "add", "."], cwd=str(dest), env=env, check=True)
    subprocess.run(
        ["git", "commit", "-q", "-m", f"seed: {name} benchmark baseline"],
        cwd=str(dest),
        env=env,
        check=True,
    )
    commit = subprocess.run(
        ["git", "rev-parse", "HEAD"],
        cwd=str(dest),
        env=env,
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()
    task = dict(TASKS[name])
    return {
        "name": name,
        "repo_root": str(dest.resolve()),
        "base_commit": commit,
        "task": task,
    }


def seed_pair(base_dir: Path) -> dict:
    base_dir = Path(base_dir)
    base_dir.mkdir(parents=True, exist_ok=True)
    result = {}
    for name in ("ledger", "report"):
        result[name] = seed_repo(name, base_dir / name)
    return result


def main(argv=None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--out", required=True, help="Directory to seed ledger/ and report/ into")
    args = parser.parse_args(argv)
    seeded = seed_pair(Path(args.out))
    print(json.dumps(seeded, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
