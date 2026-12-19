"""Billing scenario expansion: credit notes and progressive tax rules."""

CREDITS_REFERENCE = r'''
"""Credit note validation and application against open invoice balances."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date

from .dates import parse_date
from .models import BillingError


@dataclass(frozen=True)
class Charge:
    charge_id: str
    customer_id: str
    amount_cents: int
    due_date: str
    paid_cents: int = 0


@dataclass(frozen=True)
class CreditNote:
    credit_id: str
    customer_id: str
    amount_cents: int
    issued_date: str
    expires_on: str | None = None


def _is_int(value):
    return isinstance(value, int) and not isinstance(value, bool)


def validate_charge(charge):
    if not isinstance(charge, Charge):
        raise BillingError("charge must be a Charge")
    if not isinstance(charge.charge_id, str) or not charge.charge_id.strip():
        raise BillingError("charge_id must be non-empty")
    if not isinstance(charge.customer_id, str) or not charge.customer_id.strip():
        raise BillingError("customer_id must be non-empty")
    if not _is_int(charge.amount_cents) or charge.amount_cents < 0:
        raise BillingError("amount_cents must be a non-negative integer")
    if not _is_int(charge.paid_cents) or charge.paid_cents < 0:
        raise BillingError("paid_cents must be a non-negative integer")
    if charge.paid_cents > charge.amount_cents:
        raise BillingError("paid_cents cannot exceed amount_cents")
    parse_date(charge.due_date)
    return charge


def validate_credit(note):
    if not isinstance(note, CreditNote):
        raise BillingError("credit must be a CreditNote")
    if not isinstance(note.credit_id, str) or not note.credit_id.strip():
        raise BillingError("credit_id must be non-empty")
    if not isinstance(note.customer_id, str) or not note.customer_id.strip():
        raise BillingError("customer_id must be non-empty")
    if not _is_int(note.amount_cents) or note.amount_cents <= 0:
        raise BillingError("amount_cents must be a positive integer")
    issued = parse_date(note.issued_date)
    if note.expires_on is not None:
        expires = parse_date(note.expires_on)
        if expires < issued:
            raise BillingError("expires_on cannot precede issued_date")
    return note


def apply_credits(charges, credits, *, as_of):
    current = parse_date(as_of)
    seen_charges = set()
    checked_charges = []
    for charge in charges:
        validate_charge(charge)
        if charge.charge_id in seen_charges:
            raise BillingError(f"duplicate charge_id: {charge.charge_id}")
        seen_charges.add(charge.charge_id)
        checked_charges.append(charge)
    seen_credits = set()
    checked_credits = []
    for note in credits:
        validate_credit(note)
        if note.credit_id in seen_credits:
            raise BillingError(f"duplicate credit_id: {note.credit_id}")
        seen_credits.add(note.credit_id)
        checked_credits.append(note)

    balances = {
        charge.charge_id: charge.amount_cents - charge.paid_cents
        for charge in checked_charges
    }
    charges_by_customer = {}
    for charge in sorted(
        checked_charges,
        key=lambda item: (parse_date(item.due_date), item.charge_id),
    ):
        charges_by_customer.setdefault(charge.customer_id, []).append(charge)

    ordered_credits = sorted(
        checked_credits,
        key=lambda note: (
            note.expires_on is None,
            parse_date(note.expires_on) if note.expires_on is not None else date.max,
            parse_date(note.issued_date),
            note.credit_id,
        ),
    )
    applications = []
    unapplied = []
    ineligible = []
    for note in ordered_credits:
        issued = parse_date(note.issued_date)
        if issued > current:
            ineligible.append({"credit_id": note.credit_id, "reason": "future"})
            continue
        if note.expires_on is not None and parse_date(note.expires_on) < current:
            ineligible.append({"credit_id": note.credit_id, "reason": "expired"})
            continue
        remaining = note.amount_cents
        for charge in charges_by_customer.get(note.customer_id, []):
            if remaining <= 0:
                break
            balance = balances[charge.charge_id]
            if balance <= 0:
                continue
            amount = min(remaining, balance)
            balances[charge.charge_id] -= amount
            remaining -= amount
            applications.append(
                {
                    "credit_id": note.credit_id,
                    "charge_id": charge.charge_id,
                    "amount_cents": amount,
                    "applied_date": current.isoformat(),
                }
            )
        if remaining > 0:
            unapplied.append(
                {
                    "credit_id": note.credit_id,
                    "customer_id": note.customer_id,
                    "remaining_cents": remaining,
                }
            )
    ineligible.sort(key=lambda item: item["credit_id"])
    return {
        "applications": applications,
        "unapplied": unapplied,
        "ineligible": ineligible,
        "balances": balances,
        "total_applied_cents": sum(item["amount_cents"] for item in applications),
    }
'''

TAX_REFERENCE = r'''
"""Progressive tax bracket calculations."""

from __future__ import annotations

from .models import BillingError


def _is_int(value):
    return isinstance(value, int) and not isinstance(value, bool)


def _half_up(numerator, denominator):
    return (2 * numerator + denominator) // (2 * denominator)


def validate_brackets(brackets):
    if not isinstance(brackets, (list, tuple)) or not brackets:
        raise BillingError("brackets must be a non-empty list or tuple")
    normalized = []
    previous = None
    for index, bracket in enumerate(brackets):
        if not isinstance(bracket, (list, tuple)) or len(bracket) != 2:
            raise BillingError("each bracket must be an (upper, rate_bps) pair")
        upper, rate_bps = bracket
        if upper is not None:
            if not _is_int(upper) or upper <= 0:
                raise BillingError("upper bound must be a positive integer or None")
            if previous is not None and upper <= previous:
                raise BillingError("upper bounds must be strictly increasing")
            previous = upper
        else:
            if index != len(brackets) - 1:
                raise BillingError("open-ended bracket must be last")
        if not _is_int(rate_bps) or rate_bps < 0 or rate_bps > 10000:
            raise BillingError("rate_bps must be in 0..10000")
        if index > 0:
            first_upper = brackets[index - 1][0]
            if first_upper is None:
                raise BillingError("open-ended bracket must be last")
        normalized.append((upper, rate_bps))
    if normalized[-1][0] is not None:
        raise BillingError("last bracket must be open-ended (upper None)")
    return normalized


def tax_breakdown(amount_cents, brackets):
    if not _is_int(amount_cents) or amount_cents < 0:
        raise BillingError("amount_cents must be a non-negative integer")
    normalized = validate_brackets(brackets)
    rows = []
    lower = 0
    for upper, rate_bps in normalized:
        if upper is None:
            taxable = max(amount_cents - lower, 0)
        else:
            taxable = max(min(amount_cents, upper) - lower, 0)
        tax_cents = _half_up(taxable * rate_bps, 10000)
        rows.append(
            {
                "lower_cents": lower,
                "upper_cents": upper,
                "rate_bps": rate_bps,
                "taxable_cents": taxable,
                "tax_cents": tax_cents,
            }
        )
        if upper is not None:
            lower = upper
    return rows


def progressive_tax(amount_cents, brackets):
    return sum(row["tax_cents"] for row in tax_breakdown(amount_cents, brackets))


def effective_rate_bps(amount_cents, brackets):
    if not _is_int(amount_cents) or amount_cents < 0:
        raise BillingError("amount_cents must be a non-negative integer")
    tax = progressive_tax(amount_cents, brackets)
    if amount_cents == 0:
        return 0
    return _half_up(tax * 10000, amount_cents)
'''

CREDITS_BUGGY = (
    CREDITS_REFERENCE
    .replace(
        '        if charge.charge_id in seen_charges:\n            raise BillingError(f"duplicate charge_id: {charge.charge_id}")\n',
        "",
    )
    .replace(
        '        if note.credit_id in seen_credits:\n            raise BillingError(f"duplicate credit_id: {note.credit_id}")\n',
        "",
    )
    .replace(
        "        if note.expires_on is not None and parse_date(note.expires_on) < current:",
        "        if note.expires_on is not None and parse_date(note.expires_on) <= current:",
    )
    .replace(
        "        if issued > current:\n            ineligible.append({\"credit_id\": note.credit_id, \"reason\": \"future\"})\n            continue\n",
        "",
    )
    .replace(
        "        key=lambda note: (\n            note.expires_on is None,\n            parse_date(note.expires_on) if note.expires_on is not None else date.max,\n            parse_date(note.issued_date),\n            note.credit_id,\n        ),",
        "        key=lambda note: (parse_date(note.issued_date), note.credit_id),",
    )
)

TAX_BUGGY = (
    TAX_REFERENCE
    .replace(
        "            if previous is not None and upper <= previous:\n                raise BillingError(\"upper bounds must be strictly increasing\")\n",
        "",
    )
    .replace(
        "    if normalized[-1][0] is not None:\n        raise BillingError(\"last bracket must be open-ended (upper None)\")\n",
        "",
    )
    .replace(
        "def _half_up(numerator, denominator):\n    return (2 * numerator + denominator) // (2 * denominator)",
        "def _half_up(numerator, denominator):\n    return numerator // denominator",
    )
    .replace(
        "        if upper is None:\n            taxable = max(amount_cents - lower, 0)\n        else:\n            taxable = max(min(amount_cents, upper) - lower, 0)",
        "        if upper is None:\n            taxable = amount_cents\n        else:\n            taxable = min(amount_cents, upper)",
    )
)

TESTS = r'''

from billing.credits import Charge, CreditNote, apply_credits
from billing.taxrules import effective_rate_bps, progressive_tax, tax_breakdown


class BillingExpansionTests(unittest.TestCase):
    def test_credit_validation_and_duplicates_atomic(self):
        charge = Charge("i1", "c1", 100, "2026-01-10")
        with self.assertRaises(BillingError):
            apply_credits([charge], [CreditNote("", "c1", 10, "2026-01-01")], as_of="2026-01-05")
        with self.assertRaises(BillingError):
            apply_credits([charge], [CreditNote("x", "c1", 0, "2026-01-01")], as_of="2026-01-05")
        with self.assertRaises(BillingError):
            apply_credits([charge], [CreditNote("x", "c1", 10, "2026-01-02", "2026-01-01")], as_of="2026-01-05")
        with self.assertRaises(BillingError):
            apply_credits(
                [charge],
                [CreditNote("x", "c1", 10, "2026-01-01"), CreditNote("x", "c1", 5, "2026-01-01")],
                as_of="2026-01-05",
            )
        with self.assertRaises(BillingError):
            apply_credits([charge, Charge("i1", "c2", 5, "2026-01-01")], [], as_of="2026-01-05")
        with self.assertRaises(BillingError):
            apply_credits([Charge("i1", "c1", 10, "2026-01-01", paid_cents=11)], [], as_of="2026-01-05")

    def test_credit_eligibility_boundaries(self):
        charges = [Charge("i1", "c1", 500, "2026-01-10")]
        credits = [
            CreditNote("edge", "c1", 100, "2026-01-05", "2026-01-05"),
            CreditNote("expired", "c1", 100, "2026-01-01", "2026-01-04"),
            CreditNote("future", "c1", 100, "2026-01-06"),
            CreditNote("open", "c1", 100, "2026-01-05"),
        ]
        result = apply_credits(charges, credits, as_of="2026-01-05")
        self.assertEqual(
            [(a["credit_id"], a["amount_cents"]) for a in result["applications"]],
            [("edge", 100), ("open", 100)],
        )
        self.assertEqual(
            result["ineligible"],
            [{"credit_id": "expired", "reason": "expired"}, {"credit_id": "future", "reason": "future"}],
        )
        self.assertEqual(result["balances"], {"i1": 300})
        self.assertEqual(result["total_applied_cents"], 200)

    def test_credit_allocation_oldest_due_first_and_customer_scope(self):
        charges = [
            Charge("i2", "c1", 100, "2026-01-20"),
            Charge("i1", "c1", 100, "2026-01-10"),
            Charge("i3", "c2", 100, "2026-01-01"),
        ]
        credits = [CreditNote("cr", "c1", 150, "2026-01-01")]
        result = apply_credits(charges, credits, as_of="2026-01-05")
        self.assertEqual(
            [(a["charge_id"], a["amount_cents"]) for a in result["applications"]],
            [("i1", 100), ("i2", 50)],
        )
        self.assertEqual(result["balances"], {"i1": 0, "i2": 50, "i3": 100})
        self.assertEqual(result["unapplied"], [])

    def test_credit_expiry_priority_and_unapplied(self):
        charges = [Charge("i1", "c1", 100, "2026-01-10"), Charge("i2", "c1", 100, "2026-01-11")]
        credits = [
            CreditNote("late", "c1", 80, "2026-01-01", "2026-02-01"),
            CreditNote("soon", "c1", 80, "2026-01-02", "2026-01-20"),
            CreditNote("open", "c1", 80, "2026-01-03"),
        ]
        result = apply_credits(charges, credits, as_of="2026-01-05")
        self.assertEqual(
            [(a["credit_id"], a["charge_id"], a["amount_cents"]) for a in result["applications"]],
            [("soon", "i1", 80), ("late", "i1", 20), ("late", "i2", 60), ("open", "i2", 40)],
        )
        self.assertEqual(
            result["unapplied"],
            [
                {"credit_id": "open", "customer_id": "c1", "remaining_cents": 40},
            ],
        )
        self.assertEqual(result["balances"], {"i1": 0, "i2": 0})

    def test_credit_paid_charge_skip_and_empty(self):
        charges = [Charge("i1", "c1", 100, "2026-01-10", paid_cents=100), Charge("i2", "c1", 100, "2026-01-11")]
        credits = [CreditNote("c", "c1", 50, "2026-01-01")]
        result = apply_credits(charges, credits, as_of="2026-01-05")
        self.assertEqual([(a["charge_id"], a["amount_cents"]) for a in result["applications"]], [("i2", 50)])
        empty = apply_credits([], [], as_of="2026-01-05")
        self.assertEqual(empty["applications"], [])
        self.assertEqual(empty["balances"], {})
        self.assertEqual(empty["total_applied_cents"], 0)

    def test_tax_bracket_validation(self):
        with self.assertRaises(BillingError):
            progressive_tax(100, [])
        with self.assertRaises(BillingError):
            progressive_tax(100, [(100, 1000)])
        with self.assertRaises(BillingError):
            progressive_tax(100, [(100, 1000), (100, 2000), (None, 3000)])
        with self.assertRaises(BillingError):
            progressive_tax(100, [(None, 1000), (200, 2000)])
        with self.assertRaises(BillingError):
            progressive_tax(100, [(200, 1000), (None, 20000)])
        with self.assertRaises(BillingError):
            progressive_tax(-1, [(None, 1000)])
        with self.assertRaises(BillingError):
            progressive_tax(True, [(None, 1000)])

    def test_progressive_tax_boundaries_and_breakdown(self):
        brackets = [(1000, 1000), (2000, 2000), (None, 3000)]
        self.assertEqual(tax_breakdown(0, brackets)[0]["taxable_cents"], 0)
        self.assertEqual(progressive_tax(1000, brackets), 100)
        self.assertEqual(
            [(r["taxable_cents"], r["tax_cents"]) for r in tax_breakdown(1000, brackets)],
            [(1000, 100), (0, 0), (0, 0)],
        )
        self.assertEqual(
            [r["taxable_cents"] for r in tax_breakdown(2500, brackets)],
            [1000, 1000, 500],
        )
        self.assertEqual(progressive_tax(2500, brackets), 100 + 200 + 150)
        self.assertEqual(progressive_tax(5000, brackets), 100 + 200 + 900)

    def test_tax_half_up_and_effective_rate(self):
        brackets = [(None, 1000)]
        self.assertEqual(progressive_tax(5, brackets), 1)
        self.assertEqual(progressive_tax(4, brackets), 0)
        self.assertEqual(progressive_tax(15, brackets), 2)
        self.assertEqual(effective_rate_bps(0, brackets), 0)
        self.assertEqual(effective_rate_bps(100, brackets), 1000)
        self.assertEqual(effective_rate_bps(5, brackets), 2000)
        self.assertEqual(
            [(r["lower_cents"], r["upper_cents"]) for r in tax_breakdown(10, brackets)],
            [(0, None)],
        )
'''

HIDDEN = r'''

from billing.credits import Charge, CreditNote, apply_credits
from billing.taxrules import effective_rate_bps, progressive_tax, tax_breakdown


def check_credit_validation_and_duplicate_atomicity():
    charge = Charge("i1", "c1", 100, "2026-01-10")
    bad_calls = [
        ([Charge("", "c1", 10, "2026-01-01")], []),
        ([Charge("i1", "c1", -1, "2026-01-01")], []),
        ([Charge("i1", "c1", 10, "2026-01-01", paid_cents=-1)], []),
        ([charge], [CreditNote("c", "c1", 0, "2026-01-01")]),
        ([charge], [CreditNote("c", "c1", 10, "bad-date")]),
        ([charge], [CreditNote("c", "c1", 10, "2026-01-02", "2026-01-01")]),
        ([charge, Charge("i1", "c1", 5, "2026-01-01")], []),
        ([charge], [CreditNote("c", "c1", 5, "2026-01-01"), CreditNote("c", "c1", 6, "2026-01-01")]),
    ]
    for charges, credits in bad_calls:
        try:
            apply_credits(charges, credits, as_of="2026-01-05")
        except BillingError:
            continue
        raise AssertionError(f"expected rejection for {charges!r} / {credits!r}")
    return "credit validation atomic"


def check_credit_expiry_issued_boundaries_and_ineligible():
    charges = [Charge("i1", "c1", 1000, "2026-01-20")]
    credits = [
        CreditNote("future", "c1", 100, "2026-01-06"),
        CreditNote("expired", "c1", 100, "2026-01-01", "2026-01-04"),
        CreditNote("edge-exp", "c1", 100, "2026-01-05", "2026-01-05"),
        CreditNote("edge-issue", "c1", 100, "2026-01-05"),
    ]
    result = apply_credits(charges, credits, as_of="2026-01-05")
    assert [(a["credit_id"], a["amount_cents"]) for a in result["applications"]] == [
        ("edge-exp", 100),
        ("edge-issue", 100),
    ], result
    assert result["ineligible"] == [
        {"credit_id": "expired", "reason": "expired"},
        {"credit_id": "future", "reason": "future"},
    ], result
    return "credit date boundaries"


def check_credit_expiry_priority_oldest_due_and_unapplied():
    charges = [
        Charge("i2", "c1", 100, "2026-01-15"),
        Charge("i1", "c1", 100, "2026-01-10"),
        Charge("x1", "c2", 100, "2026-01-01"),
    ]
    credits = [
        CreditNote("noexp", "c1", 120, "2026-01-01"),
        CreditNote("later", "c1", 80, "2026-01-02", "2026-02-01"),
        CreditNote("sooner", "c1", 80, "2026-01-03", "2026-01-20"),
    ]
    result = apply_credits(charges, credits, as_of="2026-01-05")
    assert [(a["credit_id"], a["charge_id"], a["amount_cents"]) for a in result["applications"]] == [
        ("sooner", "i1", 80),
        ("later", "i1", 20),
        ("later", "i2", 60),
        ("noexp", "i2", 40),
    ], result
    assert result["unapplied"] == [
        {"credit_id": "noexp", "customer_id": "c1", "remaining_cents": 80}
    ], result
    assert result["balances"] == {"i1": 0, "i2": 0, "x1": 100}, result
    return "expiry priority and due order"


def check_credit_paid_and_zero_balance_edges():
    charges = [
        Charge("paid", "c1", 50, "2026-01-01", paid_cents=50),
        Charge("open", "c1", 0, "2026-01-02"),
        Charge("part", "c1", 100, "2026-01-03", paid_cents=40),
    ]
    credits = [CreditNote("c", "c1", 70, "2026-01-01")]
    result = apply_credits(charges, credits, as_of="2026-01-05")
    assert result["applications"] == [
        {"credit_id": "c", "charge_id": "part", "amount_cents": 60, "applied_date": "2026-01-05"}
    ], result
    assert result["unapplied"] == [
        {"credit_id": "c", "customer_id": "c1", "remaining_cents": 10}
    ], result
    assert result["balances"] == {"paid": 0, "open": 0, "part": 0}, result
    empty = apply_credits([], [], as_of="2026-01-05")
    assert empty["applications"] == [] and empty["balances"] == {} and empty["ineligible"] == []
    return "paid and zero balances"


def check_tax_validation_and_brackets():
    for brackets in [
        [],
        "x",
        [(0, 100)],
        [(-1, 100), (None, 200)],
        [(100, 100), (100, 200), (None, 300)],
        [(200, 100), (100, 200), (None, 300)],
        [(None, 100), (200, 200)],
        [(100, 100), (None, 200), (300, 100)],
        [(100, -1), (None, 200)],
        [(100, 10001), (None, 200)],
    ]:
        try:
            progressive_tax(100, brackets)
        except BillingError:
            continue
        raise AssertionError(f"expected invalid brackets {brackets!r}")
    for amount in [-1, 1.5, "10", True]:
        try:
            progressive_tax(amount, [(None, 1000)])
        except BillingError:
            continue
        raise AssertionError(f"expected invalid amount {amount!r}")
    return "tax validation"


def check_tax_breakdown_boundaries_half_up_and_effective():
    brackets = [(1000, 1000), (2000, 2000), (None, 3000)]
    assert tax_breakdown(0, brackets)[0]["taxable_cents"] == 0
    assert progressive_tax(1000, brackets) == 100
    assert progressive_tax(2000, brackets) == 300
    assert progressive_tax(2001, brackets) == 300
    assert progressive_tax(2002, brackets) == 301
    assert progressive_tax(2005, brackets) == 302
    assert [(r["taxable_cents"], r["tax_cents"]) for r in tax_breakdown(2500, brackets)] == [
        (1000, 100),
        (1000, 200),
        (500, 150),
    ]
    assert effective_rate_bps(0, brackets) == 0
    assert effective_rate_bps(2500, brackets) == 1800
    assert effective_rate_bps(5, [(None, 1000)]) == 2000
    return "tax breakdown and rounding"
'''

EXTENSION = {
    "files": {
        "billing/credits.py": CREDITS_BUGGY,
        "billing/taxrules.py": TAX_BUGGY,
    },
    "reference_files": {
        "billing/credits.py": CREDITS_REFERENCE,
        "billing/taxrules.py": TAX_REFERENCE,
    },
    "tests": TESTS,
    "hidden_checks": {"billing_hidden.py": HIDDEN},
    "objective": (
        "credits.apply_credits validates Charge/CreditNote rows atomically including duplicate ids, applies credits "
        "only when issued_date <= as_of <= expires_on (expires_on inclusive, None open), allocates credits by "
        "soonest expiry (None last) then issued_date/id across that customer's charges ordered by due_date/id, "
        "returns applications, unapplied remainders, sorted ineligible reasons (future/expired), remaining balances "
        "and total_applied_cents without mutating inputs; taxrules validates progressive brackets (positive strictly "
        "increasing upper bounds, single final None, rate_bps 0..10000), computes per-bracket half-up tax_cents and "
        "progressive_tax, and effective_rate_bps rounded half-up (0 for zero amount)."
    ),
}
