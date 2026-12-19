"""Scenario 1 repository: billing invoices and proration."""

REPO = {
    "name": "billing",
    "package": "billing",
    "task_id": "medium-inventory-billing",
    "title": "Fix billing pricing, discount allocation, proration, and statements",
    "objective": (
        "Fix the billing package. Dates are strict ISO YYYY-MM-DD and invalid dates raise BillingError. "
        "pricing.validate_line rejects non-LineItem values, non-string descriptions, non-positive or "
        "non-integer quantity, non-integer/negative unit_price_cents, tax_rate_bps outside [0, 10000], "
        "and negative or non-integer discount_cents or discount_cents greater than gross "
        "(quantity*unit_price_cents), always raising BillingError. round_half_up performs exact integer "
        "half-up rounding for non-negative numerator and positive denominator (rejecting bools/negatives). "
        "tax_for(amount_cents, rate_bps) rounds amount*rate/10000 half-up using integer arithmetic and "
        "validates non-negative amount and rate in [0, 10000]. compute_totals validates all lines, sums "
        "gross subtotal and discounts, computes net per line (gross - discount), rounds tax per line with "
        "tax_for and sums, and returns subtotal_cents, discount_cents, tax_cents, total_cents, and "
        "line_totals with net_cents, tax_cents, total_cents per line; empty input yields zero totals and "
        "empty line_totals. allocate_discount(total_discount_cents, weights) validates non-negative integer "
        "total and non-negative integer weights; empty weights or all-zero weights are valid only when total "
        "is 0; it allocates cents proportional to weights using "
        "largest remainder (floor base, then one cent to largest remainders, ties to lower index) so the "
        "result sums exactly to total. proration: period is [period_start, period_start + period_days - 1] "
        "inclusive; active range [active_start, active_end] is inclusive and active_start > active_end is "
        "invalid; if the intersection is empty the prorated amount is 0, otherwise "
        "round_half_up(amount_cents * overlap_days, period_days); validate amount_cents non-negative int, "
        "period_days positive int, and all strict dates. prorate_lines validates the proration window even "
        "for empty input, validates each line, and returns prorated net cents per line in input order. "
        "statements.invoice_status(paid_cents, total_cents, due_date, as_of) validates non-negative integers "
        "and strict dates, returns 'paid' when paid >= total (overpayment allowed), 'overdue' only when "
        "as_of is strictly after due_date, 'partial' when 0 < paid < total, else 'open'. statement_rows "
        "validates invoices (non-empty id, non-negative ints, strict due_date), rejects duplicate ids, sorts "
        "rows by id, computes balance_cents = max(total-paid, 0), status, and days_overdue = (as_of-due).days "
        "only for overdue rows else 0, returning dicts with id, total_cents, paid_cents, balance_cents, "
        "status, days_overdue. render_statement_csv writes the header "
        "id,total_cents,paid_cents,balance_cents,status,days_overdue and rows using CSV quoting with LF "
        "newlines and a trailing newline. Do not modify any file under tests/."
    ),
    "files": {
        ".gitignore": r'''
__pycache__/
*.pyc
.pytest_cache/
''',
        "README.md": r'''
# billing

Invoice line pricing, tax rounding, discount allocation, proration, and statement export.

Acceptance command: `python3 -m unittest discover -s tests`
''',
        "billing/__init__.py": r'''
from .models import BillingError, LineItem
from .pricing import (
    allocate_discount,
    compute_totals,
    line_gross,
    line_net,
    round_half_up,
    tax_for,
    validate_line,
)
from .proration import prorate_amount, prorate_lines
from .statements import invoice_status, render_statement_csv, statement_rows

__all__ = [
    "BillingError",
    "LineItem",
    "allocate_discount",
    "compute_totals",
    "invoice_status",
    "line_gross",
    "line_net",
    "prorate_amount",
    "prorate_lines",
    "render_statement_csv",
    "round_half_up",
    "statement_rows",
    "tax_for",
    "validate_line",
]
''',
        "billing/models.py": r'''
"""Billing data models."""

from __future__ import annotations

from dataclasses import dataclass


class BillingError(ValueError):
    """Raised when billing input is invalid."""


@dataclass(frozen=True)
class LineItem:
    description: str
    quantity: int
    unit_price_cents: int
    tax_rate_bps: int = 0
    discount_cents: int = 0
''',
        "billing/dates.py": r'''
"""Strict ISO date helpers."""

from __future__ import annotations

import datetime as _dt

from .models import BillingError


def parse_date(value):
    if isinstance(value, _dt.date) and not isinstance(value, _dt.datetime):
        return value
    try:
        return _dt.date.fromisoformat(value)
    except (TypeError, ValueError) as exc:
        raise BillingError(f"invalid date: {value!r}") from exc
''',
        "billing/pricing.py": r'''
"""Line pricing, tax rounding, and discount allocation."""

from __future__ import annotations

from .models import BillingError, LineItem


def round_half_up(numerator, denominator):
    if denominator <= 0:
        raise BillingError("denominator must be positive")
    return int(round(numerator / denominator))


def validate_line(item):
    if not isinstance(item, LineItem):
        raise BillingError("expected LineItem")
    if item.quantity < 1:
        raise BillingError("quantity must be positive")
    if item.unit_price_cents < 0:
        raise BillingError("unit price must be non-negative")
    if item.tax_rate_bps < 0 or item.tax_rate_bps > 10000:
        raise BillingError("tax rate out of range")
    if item.discount_cents < 0:
        raise BillingError("discount must be non-negative")


def line_gross(item):
    return item.quantity * item.unit_price_cents


def line_net(item):
    return line_gross(item) - item.discount_cents


def tax_for(amount_cents, rate_bps):
    return int(amount_cents * rate_bps / 10000)


def compute_totals(lines):
    lines = list(lines)
    subtotal = 0
    discount = 0
    net_total = 0
    tax_total = 0
    line_totals = []
    for item in lines:
        gross = line_gross(item)
        net = line_net(item)
        tax = tax_for(net, item.tax_rate_bps)
        subtotal += gross
        discount += item.discount_cents
        net_total += net
        tax_total += tax
        line_totals.append(
            {
                "net_cents": net,
                "tax_cents": tax,
                "total_cents": net + tax,
            }
        )
    return {
        "subtotal_cents": subtotal,
        "discount_cents": discount,
        "tax_cents": tax_total,
        "total_cents": net_total + tax_total,
        "line_totals": line_totals,
    }


def allocate_discount(total_discount_cents, weights):
    weights = list(weights)
    if not weights:
        return []
    sum_weights = sum(weights)
    if sum_weights == 0:
        return [0] * len(weights)
    return [
        total_discount_cents * weight // sum_weights for weight in weights
    ]
''',
        "billing/proration.py": r'''
"""Proration helpers for partial billing periods."""

from __future__ import annotations

import datetime as _dt

from .dates import parse_date
from .models import BillingError, LineItem
from .pricing import line_net


def prorate_amount(amount_cents, period_start, period_days, active_start, active_end):
    start = parse_date(period_start)
    active_s = parse_date(active_start)
    active_e = parse_date(active_end)
    if active_s > active_e:
        raise BillingError("active_end precedes active_start")
    period_end = start + _dt.timedelta(days=period_days)
    overlap_start = max(start, active_s)
    overlap_end = min(period_end, active_e)
    overlap_days = (overlap_end - overlap_start).days
    if overlap_days <= 0:
        return 0
    return int(round(amount_cents * overlap_days / period_days))


def prorate_lines(lines, period_start, period_days, active_start, active_end):
    return [
        prorate_amount(
            line_net(item), period_start, period_days, active_start, active_end
        )
        for item in lines
    ]
''',
        "billing/statements.py": r'''
"""Invoice status and statement CSV rendering."""

from __future__ import annotations

from .dates import parse_date
from .models import BillingError


def invoice_status(paid_cents, total_cents, due_date, as_of):
    due = parse_date(due_date)
    current = parse_date(as_of)
    if current >= due:
        return "overdue"
    if paid_cents >= total_cents:
        return "paid"
    if paid_cents > 0:
        return "partial"
    return "open"


def statement_rows(invoices, as_of):
    current = parse_date(as_of)
    rows = []
    for invoice in invoices:
        due = parse_date(invoice["due_date"])
        status = invoice_status(
            invoice["paid_cents"], invoice["total_cents"], invoice["due_date"], as_of
        )
        rows.append(
            {
                "id": invoice["id"],
                "total_cents": invoice["total_cents"],
                "paid_cents": invoice["paid_cents"],
                "balance_cents": invoice["total_cents"] - invoice["paid_cents"],
                "status": status,
                "days_overdue": (current - due).days,
            }
        )
    return rows


def render_statement_csv(rows):
    columns = [
        "id",
        "total_cents",
        "paid_cents",
        "balance_cents",
        "status",
        "days_overdue",
    ]
    lines = [",".join(columns)]
    for row in rows:
        lines.append(",".join(str(row[column]) for column in columns))
    return "\n".join(lines) + "\n"
''',
        "tests/test_billing.py": r'''
import unittest

from billing import (
    BillingError,
    LineItem,
    allocate_discount,
    compute_totals,
    invoice_status,
    line_gross,
    line_net,
    prorate_amount,
    prorate_lines,
    render_statement_csv,
    round_half_up,
    statement_rows,
    tax_for,
    validate_line,
)


class PricingTests(unittest.TestCase):
    def test_round_half_up_basic(self):
        self.assertEqual(round_half_up(1, 2), 1)
        self.assertEqual(round_half_up(3, 2), 2)
        self.assertEqual(round_half_up(2, 3), 1)
        self.assertEqual(round_half_up(0, 5), 0)
        with self.assertRaises(BillingError):
            round_half_up(1, 0)

    def test_validate_line_rejects_invalid_fields(self):
        good = LineItem("item", 2, 500, 1000, 100)
        validate_line(good)
        bad_items = [
            LineItem("item", 0, 500),
            LineItem("item", 1, -1),
            LineItem("item", 1, 500, 10001),
            LineItem("item", 1, 500, -1),
            LineItem("item", 1, 500, 0, -1),
            LineItem("item", 1, 100, 0, 101),
        ]
        for item in bad_items:
            with self.assertRaises(BillingError):
                validate_line(item)
        with self.assertRaises(BillingError):
            validate_line({"description": "not a line"})

    def test_line_gross_and_net(self):
        item = LineItem("item", 3, 250, 1000, 75)
        self.assertEqual(line_gross(item), 750)
        self.assertEqual(line_net(item), 675)

    def test_tax_for_half_up_per_line(self):
        self.assertEqual(tax_for(100, 0), 0)
        self.assertEqual(tax_for(100, 10000), 100)
        self.assertEqual(tax_for(1, 5000), 1)
        self.assertEqual(tax_for(3, 5000), 2)
        with self.assertRaises(BillingError):
            tax_for(-1, 500)
        with self.assertRaises(BillingError):
            tax_for(100, 10001)

    def test_compute_totals_per_line_rounding(self):
        lines = [
            LineItem("a", 1, 3, 5000),
            LineItem("b", 2, 1, 5000, 1),
        ]
        result = compute_totals(lines)
        self.assertEqual(result["subtotal_cents"], 5)
        self.assertEqual(result["discount_cents"], 1)
        self.assertEqual(result["tax_cents"], 3)
        self.assertEqual(result["total_cents"], 7)
        self.assertEqual(
            result["line_totals"],
            [
                {"net_cents": 3, "tax_cents": 2, "total_cents": 5},
                {"net_cents": 1, "tax_cents": 1, "total_cents": 2},
            ],
        )

    def test_compute_totals_validates_every_line(self):
        with self.assertRaises(BillingError):
            compute_totals([LineItem("a", 1, 100), LineItem("b", 0, 100)])

    def test_compute_totals_empty(self):
        self.assertEqual(
            compute_totals([]),
            {
                "subtotal_cents": 0,
                "discount_cents": 0,
                "tax_cents": 0,
                "total_cents": 0,
                "line_totals": [],
            },
        )

    def test_allocate_discount_proportional_and_exact_sum(self):
        self.assertEqual(allocate_discount(100, [1, 1, 1]), [34, 33, 33])
        self.assertEqual(allocate_discount(10, [3, 1]), [8, 2])
        self.assertEqual(allocate_discount(0, [5, 0]), [0, 0])
        self.assertEqual(allocate_discount(0, []), [])
        with self.assertRaises(BillingError):
            allocate_discount(5, [])
        with self.assertRaises(BillingError):
            allocate_discount(5, [0, 0])
        with self.assertRaises(BillingError):
            allocate_discount(5, [-1, 2])
        with self.assertRaises(BillingError):
            allocate_discount(-1, [2, 2])


class ProrationTests(unittest.TestCase):
    def test_prorate_full_period_and_inclusive_edges(self):
        self.assertEqual(prorate_amount(1000, "2026-01-01", 30, "2026-01-01", "2026-01-30"), 1000)
        self.assertEqual(prorate_amount(1000, "2026-01-01", 30, "2026-01-01", "2026-01-01"), 33)
        self.assertEqual(prorate_amount(1000, "2026-01-01", 30, "2026-01-30", "2026-01-30"), 33)
        self.assertEqual(prorate_amount(1000, "2026-01-01", 10, "2026-02-01", "2026-02-05"), 0)

    def test_prorate_clamps_and_handles_outside(self):
        self.assertEqual(prorate_amount(900, "2026-01-10", 10, "2026-01-01", "2026-01-12"), 270)
        self.assertEqual(prorate_amount(900, "2026-01-10", 10, "2026-02-01", "2026-02-05"), 0)
        self.assertEqual(prorate_amount(0, "2026-01-10", 10, "2026-01-10", "2026-01-19"), 0)

    def test_prorate_validation(self):
        with self.assertRaises(BillingError):
            prorate_amount(100, "2026-01-01", 0, "2026-01-01", "2026-01-01")
        with self.assertRaises(BillingError):
            prorate_amount(100, "2026-01-01", 10, "2026-01-05", "2026-01-04")
        with self.assertRaises(BillingError):
            prorate_amount(-1, "2026-01-01", 10, "2026-01-01", "2026-01-01")
        with self.assertRaises(BillingError):
            prorate_amount(100, "2026-1-1", 10, "2026-01-01", "2026-01-01")

    def test_prorate_lines_uses_net_amounts(self):
        lines = [
            LineItem("a", 1, 1000, 0, 100),
            LineItem("b", 2, 500, 0, 0),
        ]
        self.assertEqual(
            prorate_lines(lines, "2026-01-01", 10, "2026-01-06", "2026-01-10"),
            [450, 500],
        )

    def test_prorate_half_up_rounding(self):
        self.assertEqual(prorate_amount(1, "2026-01-01", 2, "2026-01-01", "2026-01-01"), 1)
        self.assertEqual(prorate_amount(5, "2026-01-01", 2, "2026-01-01", "2026-01-01"), 3)
        self.assertEqual(prorate_amount(29, "2024-02-01", 29, "2024-02-29", "2024-02-29"), 1)


class StatementTests(unittest.TestCase):
    def test_invoice_status_states_and_due_boundary(self):
        self.assertEqual(invoice_status(0, 100, "2026-01-10", "2026-01-10"), "open")
        self.assertEqual(invoice_status(0, 100, "2026-01-10", "2026-01-11"), "overdue")
        self.assertEqual(invoice_status(50, 100, "2026-01-10", "2026-01-10"), "partial")
        self.assertEqual(invoice_status(50, 100, "2026-01-10", "2026-01-11"), "overdue")
        self.assertEqual(invoice_status(100, 100, "2026-01-10", "2026-01-11"), "paid")
        self.assertEqual(invoice_status(150, 100, "2026-01-10", "2026-01-11"), "paid")

    def test_invoice_status_validation(self):
        for args in [
            (-1, 100, "2026-01-10", "2026-01-10"),
            (0, -1, "2026-01-10", "2026-01-10"),
            (0, 100, "2026-1-10", "2026-01-10"),
        ]:
            with self.assertRaises(BillingError):
                invoice_status(*args)

    def test_statement_rows_sorted_and_calculated(self):
        invoices = [
            {"id": "inv-b", "total_cents": 1000, "paid_cents": 1200, "due_date": "2026-01-10"},
            {"id": "inv-a", "total_cents": 500, "paid_cents": 0, "due_date": "2026-01-01"},
            {"id": "inv-c", "total_cents": 300, "paid_cents": 100, "due_date": "2026-02-01"},
        ]
        rows = statement_rows(invoices, "2026-01-11")
        self.assertEqual([row["id"] for row in rows], ["inv-a", "inv-b", "inv-c"])
        self.assertEqual(
            rows[0],
            {
                "id": "inv-a",
                "total_cents": 500,
                "paid_cents": 0,
                "balance_cents": 500,
                "status": "overdue",
                "days_overdue": 10,
            },
        )
        self.assertEqual(rows[1]["status"], "paid")
        self.assertEqual(rows[1]["balance_cents"], 0)
        self.assertEqual(rows[1]["days_overdue"], 0)
        self.assertEqual(rows[2]["status"], "partial")
        self.assertEqual(rows[2]["days_overdue"], 0)

    def test_statement_rows_duplicate_ids_and_empty(self):
        self.assertEqual(statement_rows([], "2026-01-11"), [])
        duplicate = [
            {"id": "x", "total_cents": 1, "paid_cents": 0, "due_date": "2026-01-01"},
            {"id": "x", "total_cents": 1, "paid_cents": 0, "due_date": "2026-01-01"},
        ]
        with self.assertRaises(BillingError):
            statement_rows(duplicate, "2026-01-11")

    def test_render_statement_csv_quotes_fields(self):
        rows = [
            {
                "id": "inv,1",
                "total_cents": 10,
                "paid_cents": 0,
                "balance_cents": 10,
                "status": "open",
                "days_overdue": 0,
            }
        ]
        expected = (
            "id,total_cents,paid_cents,balance_cents,status,days_overdue\n"
            '"inv,1",10,0,10,open,0\n'
        )
        self.assertEqual(render_statement_csv(rows), expected)
        self.assertEqual(
            render_statement_csv([]),
            "id,total_cents,paid_cents,balance_cents,status,days_overdue\n",
        )


if __name__ == "__main__":
    unittest.main()
''',
    },
    "reference_files": {
        "billing/dates.py": r'''
"""Strict ISO date helpers."""

from __future__ import annotations

import datetime as _dt

from .models import BillingError


def parse_date(value):
    if isinstance(value, _dt.date) and not isinstance(value, _dt.datetime):
        return value
    if not isinstance(value, str) or len(value) != 10:
        raise BillingError(f"invalid date: {value!r}")
    try:
        parsed = _dt.date.fromisoformat(value)
    except ValueError as exc:
        raise BillingError(f"invalid date: {value!r}") from exc
    if parsed.isoformat() != value:
        raise BillingError(f"invalid date: {value!r}")
    return parsed
''',
        "billing/pricing.py": r'''
"""Line pricing, tax rounding, and discount allocation."""

from __future__ import annotations

from .models import BillingError, LineItem


def _is_int(value):
    return isinstance(value, int) and not isinstance(value, bool)


def round_half_up(numerator, denominator):
    if not _is_int(numerator) or numerator < 0:
        raise BillingError("numerator must be a non-negative integer")
    if not _is_int(denominator) or denominator <= 0:
        raise BillingError("denominator must be a positive integer")
    return (2 * numerator + denominator) // (2 * denominator)


def validate_line(item):
    if not isinstance(item, LineItem):
        raise BillingError("expected LineItem")
    if not isinstance(item.description, str):
        raise BillingError("description must be a string")
    if not _is_int(item.quantity) or item.quantity < 1:
        raise BillingError("quantity must be a positive integer")
    if not _is_int(item.unit_price_cents) or item.unit_price_cents < 0:
        raise BillingError("unit price must be a non-negative integer")
    if not _is_int(item.tax_rate_bps) or not 0 <= item.tax_rate_bps <= 10000:
        raise BillingError("tax rate out of range")
    if not _is_int(item.discount_cents) or item.discount_cents < 0:
        raise BillingError("discount must be a non-negative integer")
    if item.discount_cents > item.quantity * item.unit_price_cents:
        raise BillingError("discount exceeds line gross")


def line_gross(item):
    return item.quantity * item.unit_price_cents


def line_net(item):
    return line_gross(item) - item.discount_cents


def tax_for(amount_cents, rate_bps):
    if not _is_int(amount_cents) or amount_cents < 0:
        raise BillingError("amount must be a non-negative integer")
    if not _is_int(rate_bps) or not 0 <= rate_bps <= 10000:
        raise BillingError("rate_bps must be an integer in [0, 10000]")
    return (amount_cents * rate_bps + 5000) // 10000


def compute_totals(lines):
    items = list(lines)
    for item in items:
        validate_line(item)
    subtotal = 0
    discount = 0
    net_total = 0
    tax_total = 0
    line_totals = []
    for item in items:
        gross = line_gross(item)
        net = line_net(item)
        tax = tax_for(net, item.tax_rate_bps)
        subtotal += gross
        discount += item.discount_cents
        net_total += net
        tax_total += tax
        line_totals.append(
            {
                "net_cents": net,
                "tax_cents": tax,
                "total_cents": net + tax,
            }
        )
    return {
        "subtotal_cents": subtotal,
        "discount_cents": discount,
        "tax_cents": tax_total,
        "total_cents": net_total + tax_total,
        "line_totals": line_totals,
    }


def allocate_discount(total_discount_cents, weights):
    if not _is_int(total_discount_cents) or total_discount_cents < 0:
        raise BillingError("total discount must be a non-negative integer")
    weight_list = list(weights)
    for weight in weight_list:
        if not _is_int(weight) or weight < 0:
            raise BillingError("weights must be non-negative integers")
    if not weight_list:
        if total_discount_cents > 0:
            raise BillingError("cannot allocate discount without weights")
        return []
    sum_weights = sum(weight_list)
    if sum_weights == 0:
        if total_discount_cents > 0:
            raise BillingError("cannot allocate discount across zero weights")
        return [0] * len(weight_list)
    base = [0] * len(weight_list)
    remainders = []
    allocated = 0
    for index, weight in enumerate(weight_list):
        product = total_discount_cents * weight
        base[index] = product // sum_weights
        allocated += base[index]
        remainders.append((product % sum_weights, index))
    left = total_discount_cents - allocated
    remainders.sort(key=lambda pair: (-pair[0], pair[1]))
    for _, index in remainders[:left]:
        base[index] += 1
    return base
''',
        "billing/proration.py": r'''
"""Proration helpers for partial billing periods."""

from __future__ import annotations

import datetime as _dt

from .dates import parse_date
from .models import BillingError, LineItem
from .pricing import _is_int, line_net, round_half_up, validate_line


def _validate_window(period_start, period_days, active_start, active_end):
    if not _is_int(period_days) or period_days < 1:
        raise BillingError("period_days must be a positive integer")
    start = parse_date(period_start)
    active_s = parse_date(active_start)
    active_e = parse_date(active_end)
    if active_s > active_e:
        raise BillingError("active_end precedes active_start")
    return start, active_s, active_e


def prorate_amount(amount_cents, period_start, period_days, active_start, active_end):
    if not _is_int(amount_cents) or amount_cents < 0:
        raise BillingError("amount_cents must be a non-negative integer")
    start, active_s, active_e = _validate_window(
        period_start, period_days, active_start, active_end
    )
    period_end = start + _dt.timedelta(days=period_days - 1)
    overlap_start = max(start, active_s)
    overlap_end = min(period_end, active_e)
    if overlap_start > overlap_end:
        overlap_days = 0
    else:
        overlap_days = (overlap_end - overlap_start).days + 1
    if overlap_days == 0:
        return 0
    return round_half_up(amount_cents * overlap_days, period_days)


def prorate_lines(lines, period_start, period_days, active_start, active_end):
    _validate_window(period_start, period_days, active_start, active_end)
    items = list(lines)
    for item in items:
        if not isinstance(item, LineItem):
            raise BillingError("expected LineItem")
        validate_line(item)
    return [
        prorate_amount(
            line_net(item), period_start, period_days, active_start, active_end
        )
        for item in items
    ]
''',
        "billing/statements.py": r'''
"""Invoice status and statement CSV rendering."""

from __future__ import annotations

import csv
import io

from .dates import parse_date
from .models import BillingError
from .pricing import _is_int


def invoice_status(paid_cents, total_cents, due_date, as_of):
    if not _is_int(paid_cents) or paid_cents < 0:
        raise BillingError("paid_cents must be a non-negative integer")
    if not _is_int(total_cents) or total_cents < 0:
        raise BillingError("total_cents must be a non-negative integer")
    due = parse_date(due_date)
    current = parse_date(as_of)
    if paid_cents >= total_cents:
        return "paid"
    if current > due:
        return "overdue"
    if paid_cents > 0:
        return "partial"
    return "open"


def statement_rows(invoices, as_of):
    current = parse_date(as_of)
    rows = []
    seen = set()
    for invoice in invoices:
        if not isinstance(invoice, dict):
            raise BillingError("invoice must be a dict")
        invoice_id = invoice.get("id")
        if not isinstance(invoice_id, str) or not invoice_id.strip():
            raise BillingError("invoice id must be non-empty")
        if invoice_id in seen:
            raise BillingError(f"duplicate invoice id: {invoice_id}")
        seen.add(invoice_id)
        total = invoice.get("total_cents")
        paid = invoice.get("paid_cents")
        if not _is_int(total) or total < 0:
            raise BillingError("total_cents must be a non-negative integer")
        if not _is_int(paid) or paid < 0:
            raise BillingError("paid_cents must be a non-negative integer")
        due = parse_date(invoice.get("due_date"))
        status = invoice_status(paid, total, invoice.get("due_date"), as_of)
        rows.append(
            {
                "id": invoice_id,
                "total_cents": total,
                "paid_cents": paid,
                "balance_cents": max(total - paid, 0),
                "status": status,
                "days_overdue": (current - due).days if status == "overdue" else 0,
            }
        )
    rows.sort(key=lambda row: row["id"])
    return rows


def render_statement_csv(rows):
    columns = [
        "id",
        "total_cents",
        "paid_cents",
        "balance_cents",
        "status",
        "days_overdue",
    ]
    buffer = io.StringIO(newline="")
    writer = csv.writer(buffer, lineterminator="\n")
    writer.writerow(columns)
    for row in rows:
        writer.writerow([row[column] for column in columns])
    return buffer.getvalue()
''',
    },
    "hidden_checks": {
        "billing_hidden.py": r'''
from billing import (
    BillingError,
    LineItem,
    allocate_discount,
    compute_totals,
    invoice_status,
    prorate_amount,
    prorate_lines,
    render_statement_csv,
    round_half_up,
    statement_rows,
    tax_for,
)


def check_round_half_up_and_tax_boundaries():
    assert round_half_up(0, 1) == 0
    assert round_half_up(10**12 + 1, 2) == 500000000001
    assert tax_for(0, 5000) == 0
    assert tax_for(1, 4999) == 0
    assert tax_for(1, 5000) == 1
    assert tax_for(2, 2500) == 1
    assert tax_for(100, 10000) == 100
    for bad in [(-1, 1000), (1, 10001), (True, 1000), (1, True)]:
        try:
            tax_for(*bad)
        except BillingError:
            continue
        raise AssertionError(f"expected error for {bad}")
    return "half-up and tax range edges"


def check_validate_line_types_and_discount_boundary():
    LineItem("ok", 2, 100, 0, 200)
    bad = [
        LineItem(None, 1, 100),
        LineItem("x", True, 100),
        LineItem("x", 1, 100.0),
        LineItem("x", 1, 100, 100.0),
        LineItem("x", 1, 100, 0, True),
        LineItem("x", 2, 100, 0, 201),
    ]
    for item in bad:
        try:
            compute_totals([item])
        except BillingError:
            continue
        raise AssertionError(f"expected error for {item!r}")
    result = compute_totals([LineItem("x", 2, 100, 1000, 200)])
    assert result["total_cents"] == 0, result
    return "strict line validation and full discount"


def check_compute_totals_per_line_vs_aggregate_tax():
    lines = [
        LineItem("a", 1, 5, 1000),
        LineItem("b", 1, 5, 1000),
        LineItem("c", 1, 5, 1000),
    ]
    result = compute_totals(lines)
    assert result["tax_cents"] == 3, result
    assert result["line_totals"][0]["net_cents"] == 5
    assert compute_totals([])["line_totals"] == []
    return "per-line tax rounding"


def check_allocate_discount_ties_and_zero_weights():
    assert allocate_discount(10, [1, 1, 1, 1]) == [3, 3, 2, 2]
    assert allocate_discount(3, [1, 1, 1]) == [1, 1, 1]
    assert allocate_discount(7, [2, 3, 5]) == [1, 2, 4]
    assert allocate_discount(0, [0, 0]) == [0, 0]
    assert allocate_discount(0, []) == []
    for args in [(1, []), (1, [0, 0]), (-1, [1]), (2, [-1, 3]), (True, [1])]:
        try:
            allocate_discount(*args)
        except BillingError:
            continue
        raise AssertionError(f"expected error for {args}")
    return "largest remainder ties and validation"


def check_prorate_inclusive_and_clamped_edges():
    assert prorate_amount(1000, "2026-03-01", 31, "2026-03-01", "2026-03-31") == 1000
    assert prorate_amount(1000, "2026-03-01", 31, "2026-02-20", "2026-03-01") == 32
    assert prorate_amount(1000, "2026-03-01", 31, "2026-03-31", "2026-04-05") == 32
    assert prorate_amount(1000, "2026-03-01", 31, "2026-02-01", "2026-02-28") == 0
    assert prorate_amount(1000, "2024-02-01", 29, "2024-02-29", "2024-02-29") == 34
    assert prorate_amount(1, "2026-01-01", 2, "2026-01-02", "2026-01-02") == 1
    for args in [
        (100, "2026-01-01", 0, "2026-01-01", "2026-01-01"),
        (100, "2026-01-01", 10, "2026-01-05", "2026-01-04"),
        (True, "2026-01-01", 10, "2026-01-01", "2026-01-01"),
        (-1, "2026-01-01", 10, "2026-01-01", "2026-01-01"),
        (100, "2026-1-1", 10, "2026-01-01", "2026-01-01"),
    ]:
        try:
            prorate_amount(*args)
        except BillingError:
            continue
        raise AssertionError(f"expected error for {args}")
    return "inclusive overlap and rounding"


def check_prorate_lines_validation_and_discount():
    lines = [LineItem("a", 2, 500, 0, 100), LineItem("b", 1, 100, 0, 100)]
    assert prorate_lines(lines, "2026-01-01", 4, "2026-01-02", "2026-01-04") == [675, 0]
    try:
        prorate_lines([], "2026-01-01", 0, "2026-01-01", "2026-01-01")
    except BillingError:
        pass
    else:
        raise AssertionError("empty lines must still validate window")
    try:
        prorate_lines([LineItem("bad", 0, 100)], "2026-01-01", 4, "2026-01-01", "2026-01-01")
    except BillingError:
        pass
    else:
        raise AssertionError("invalid line accepted")
    return "prorate_lines window validation"


def check_invoice_status_precedence_and_date_edges():
    assert invoice_status(100, 100, "2026-01-01", "2026-01-01") == "paid"
    assert invoice_status(100, 100, "2026-01-01", "2026-02-01") == "paid"
    assert invoice_status(150, 100, "2026-01-01", "2025-01-01") == "paid"
    assert invoice_status(1, 100, "2026-01-01", "2026-01-02") == "overdue"
    assert invoice_status(1, 100, "2026-01-01", "2026-01-01") == "partial"
    assert invoice_status(0, 100, "2026-01-01", "2026-01-01") == "open"
    assert invoice_status(0, 0, "2026-01-01", "2025-12-31") == "paid"
    for args in [
        (-1, 10, "2026-01-01", "2026-01-01"),
        (0, -1, "2026-01-01", "2026-01-01"),
        (0, 10, "2026-1-1", "2026-01-01"),
        (0, 10, "2026-01-01", "bad"),
    ]:
        try:
            invoice_status(*args)
        except BillingError:
            continue
        raise AssertionError(f"expected error for {args}")
    return "status precedence and strict dates"


def check_statement_rows_validation_sort_and_empty():
    rows = statement_rows(
        [
            {"id": "b", "total_cents": 100, "paid_cents": 30, "due_date": "2026-01-01"},
            {"id": "a", "total_cents": 100, "paid_cents": 120, "due_date": "2026-01-01"},
        ],
        "2026-01-05",
    )
    assert [r["id"] for r in rows] == ["a", "b"], rows
    assert rows[0]["balance_cents"] == 0 and rows[0]["days_overdue"] == 0
    assert rows[1]["status"] == "overdue" and rows[1]["days_overdue"] == 4
    assert statement_rows([], "2026-01-05") == []
    for bad in [
        [{"id": "a", "total_cents": 1, "paid_cents": 0, "due_date": "2026-01-01"},
         {"id": "a", "total_cents": 1, "paid_cents": 0, "due_date": "2026-01-01"}],
        [{"id": "", "total_cents": 1, "paid_cents": 0, "due_date": "2026-01-01"}],
        [{"id": "a", "total_cents": -1, "paid_cents": 0, "due_date": "2026-01-01"}],
        [{"id": "a", "total_cents": 1, "paid_cents": True, "due_date": "2026-01-01"}],
    ]:
        try:
            statement_rows(bad, "2026-01-05")
        except BillingError:
            continue
        raise AssertionError(f"expected error for {bad}")
    return "statement rows sorted and validated"


def check_render_statement_csv_quotes_and_header():
    rows = [
        {
            "id": 'x,"y"',
            "total_cents": 5,
            "paid_cents": 1,
            "balance_cents": 4,
            "status": "partial",
            "days_overdue": 0,
        }
    ]
    text = render_statement_csv(rows)
    assert text.startswith(
        "id,total_cents,paid_cents,balance_cents,status,days_overdue\n"
    ), text
    assert '"x,""y"""' in text, text
    assert text.endswith("\n") and "\r" not in text
    return "csv quoting and LF newline"
''',
    },
}

from .expansions import inventory_billing_expansion as _expansion  # noqa: E402

REPO["extensions"] = [_expansion.EXTENSION]
