"""Scenario 1 repository: warehouse stock ledger."""

REPO = {
    "name": "warehouse",
    "package": "warehouse",
    "task_id": "medium-inventory-warehouse",
    "title": "Fix warehouse stock ledger, valuation, and expiry reports",
    "objective": (
        "Fix the warehouse package so all documented behaviors hold. Dates are strict ISO YYYY-MM-DD "
        "and any invalid date raises WarehouseError. StockLedger.receive validates the batch atomically "
        "(non-empty sku and lot, positive integer quantity, non-negative integer unit_cost_cents, valid "
        "received_date, optional expires_on not before received_date, and unique (sku, lot)) without "
        "mutating on error. StockLedger.batches_for filters by sku, excludes zero-quantity batches unless "
        "include_empty, excludes batches expired strictly before as_of (expires_on is inclusive), sorts by "
        "(sku, received_date, lot), and returns a new list. reserve rejects non-positive quantity, duplicate "
        "reservation ids, and requests above available stock without mutating, generates res-N ids skipping "
        "used ids, and release only accepts active reservations. available sums remaining batches for the sku "
        "(excluding batches expired strictly before as_of when as_of is given) minus active reservations. "
        "consume supports fifo (received_date, lot ascending) and lifo (reverse) and is atomic: it raises "
        "WarehouseError without mutation if quantity is non-positive, method is invalid, or unreserved stock "
        "(total remaining minus total active reservations) is insufficient; it returns consumed chunks "
        "with lot, quantity, unit_cost_cents, cost_cents in consumption order. costing.round_half_up performs "
        "integer half-up rounding for non-negative numerators, warehouse_value sums quantity*unit_cost_cents "
        "(signed-safe, no abs), weighted_average_cost uses half-up rounding and returns 0 for zero quantity, "
        "and valuation returns per-sku quantity, value_cents, and weighted_avg_cost_cents. "
        "expiry.expiring_batches returns positive batches whose expires_on lies within [as_of, as_of+within_days] "
        "inclusive (both ends), sorted by (expires_on, sku, lot); reorder_alerts reports skus in thresholds whose "
        "available quantity as of as_of is strictly below the threshold, sorted by sku, with shortfall. "
        "Do not modify any file under tests/."
    ),
    "files": {
        ".gitignore": r'''
__pycache__/
*.pyc
.pytest_cache/
''',
        "README.md": r'''
# warehouse

Inventory batch ledger with reservations, FIFO/LIFO consumption, valuation, and expiry reports.

Acceptance command: `python3 -m unittest discover -s tests`
''',
        "warehouse/__init__.py": r'''
from .costing import (
    round_half_up,
    valuation,
    warehouse_value,
    weighted_average_cost,
)
from .dates import parse_date
from .expiry import expiring_batches, reorder_alerts
from .models import Batch, Reservation, WarehouseError
from .store import StockLedger

__all__ = [
    "Batch",
    "Reservation",
    "StockLedger",
    "WarehouseError",
    "expiring_batches",
    "parse_date",
    "reorder_alerts",
    "round_half_up",
    "valuation",
    "warehouse_value",
    "weighted_average_cost",
]
''',
        "warehouse/models.py": r'''
"""Data models for the warehouse ledger."""

from __future__ import annotations

from dataclasses import dataclass


class WarehouseError(ValueError):
    """Raised when a warehouse operation is invalid."""


@dataclass(frozen=True)
class Batch:
    sku: str
    lot: str
    received_date: str
    quantity: int
    unit_cost_cents: int
    expires_on: str | None = None


@dataclass(frozen=True)
class Reservation:
    reservation_id: str
    sku: str
    quantity: int
    status: str = "active"
''',
        "warehouse/dates.py": r'''
"""Calendar date helpers."""

from __future__ import annotations

import datetime as _dt

from .models import WarehouseError


def parse_date(value):
    """Parse a strict YYYY-MM-DD date."""
    if isinstance(value, _dt.date) and not isinstance(value, _dt.datetime):
        return value
    return _dt.date.fromisoformat(value)
''',
        "warehouse/store.py": r'''
"""In-memory stock ledger."""

from __future__ import annotations

from dataclasses import replace

from .models import Batch, Reservation, WarehouseError


class StockLedger:
    def __init__(self):
        self._batches = []
        self._reservations = {}
        self._next_res_id = 1

    @property
    def batches(self):
        return list(self._batches)

    def reservations(self):
        return dict(self._reservations)

    def receive(self, batch):
        # Prototype: append first, validate some fields afterwards.
        self._batches.append(batch)
        if batch.quantity <= 0:
            raise WarehouseError("quantity must be positive")
        if batch.unit_cost_cents < 0:
            raise WarehouseError("unit cost must be non-negative")
        return batch

    def batches_for(self, sku=None, include_empty=False, as_of=None):
        # Prototype: returns backing list without filtering.
        return self._batches

    def active_reserved(self, sku):
        return sum(
            reservation.quantity
            for reservation in self._reservations.values()
            if reservation.sku == sku and reservation.status == "active"
        )

    def available(self, sku, as_of=None):
        total = sum(batch.quantity for batch in self._batches if batch.sku == sku)
        return total - self.active_reserved(sku)

    def reserve(self, sku, quantity, reservation_id=None):
        if quantity <= 0:
            raise WarehouseError("quantity must be positive")
        if reservation_id is None:
            reservation_id = f"res-{self._next_res_id}"
            self._next_res_id += 1
        if reservation_id in self._reservations:
            raise WarehouseError("duplicate reservation id")
        reservation = Reservation(reservation_id, sku, quantity)
        self._reservations[reservation_id] = reservation
        return reservation

    def release(self, reservation_id):
        reservation = self._reservations.get(reservation_id)
        if reservation is None:
            raise WarehouseError("unknown reservation")
        released = replace(reservation, status="released")
        self._reservations[reservation_id] = released
        return released

    def consume(self, sku, quantity, method="fifo"):
        chunks = []
        if quantity <= 0:
            raise WarehouseError("quantity must be positive")
        for index, batch in enumerate(self._batches):
            if batch.sku != sku or batch.quantity <= 0:
                continue
            take = min(batch.quantity, quantity)
            self._batches[index] = replace(batch, quantity=batch.quantity - take)
            chunks.append(
                {
                    "lot": batch.lot,
                    "quantity": take,
                    "unit_cost_cents": batch.unit_cost_cents,
                    "cost_cents": take * batch.unit_cost_cents,
                }
            )
            quantity -= take
            if quantity == 0:
                break
        if quantity > 0:
            raise WarehouseError("insufficient stock")
        return chunks
''',
        "warehouse/costing.py": r'''
"""Inventory valuation helpers."""

from __future__ import annotations

from .models import WarehouseError


def round_half_up(numerator, denominator):
    if denominator <= 0:
        raise WarehouseError("denominator must be positive")
    return int(round(numerator / denominator))


def warehouse_value(ledger, sku=None):
    total = 0
    for batch in ledger.batches_for(sku=sku, include_empty=True):
        total += abs(batch.quantity * batch.unit_cost_cents)
    return total


def weighted_average_cost(ledger, sku):
    value = warehouse_value(ledger, sku)
    quantity = sum(
        batch.quantity for batch in ledger.batches_for(sku=sku, include_empty=True)
    )
    if quantity == 0:
        return 0
    return int(value / quantity)


def valuation(ledger):
    result = {}
    for batch in ledger.batches_for(include_empty=True):
        if batch.sku not in result:
            result[batch.sku] = warehouse_value(ledger, batch.sku)
    return result
''',
        "warehouse/expiry.py": r'''
"""Expiry and reorder reports."""

from __future__ import annotations

import datetime as _dt

from .dates import parse_date
from .models import WarehouseError


def expiring_batches(ledger, as_of, within_days):
    as_of_date = parse_date(as_of)
    cutoff = as_of_date + _dt.timedelta(days=int(within_days))
    result = []
    for batch in ledger.batches_for():
        if batch.expires_on is None:
            continue
        expiry = parse_date(batch.expires_on)
        if expiry < cutoff:
            result.append(batch)
    return result


def reorder_alerts(ledger, thresholds, as_of):
    alerts = []
    for sku, threshold in sorted(thresholds.items()):
        available = sum(batch.quantity for batch in ledger.batches_for(sku=sku))
        available -= ledger.active_reserved(sku)
        if available <= threshold:
            alerts.append(
                {
                    "sku": sku,
                    "available": available,
                    "threshold": threshold,
                    "shortfall": threshold - available,
                }
            )
    return alerts
''',
        "tests/test_warehouse.py": r'''
import unittest

from warehouse import (
    Batch,
    StockLedger,
    WarehouseError,
    expiring_batches,
    parse_date,
    reorder_alerts,
    round_half_up,
    valuation,
    warehouse_value,
    weighted_average_cost,
)


class WarehouseTests(unittest.TestCase):
    def setUp(self):
        self.ledger = StockLedger()
        self.b1 = Batch("widget", "L1", "2026-01-01", 10, 100, "2026-02-01")
        self.b2 = Batch("widget", "L2", "2026-01-03", 5, 150, "2026-03-01")
        self.b3 = Batch("gadget", "G1", "2026-01-02", 4, 250, None)

    def test_parse_date_strict_and_typed_errors(self):
        self.assertEqual(parse_date("2026-01-31").isoformat(), "2026-01-31")
        with self.assertRaises(WarehouseError):
            parse_date("2026-1-1")
        with self.assertRaises(WarehouseError):
            parse_date("not-a-date")

    def test_receive_validation_is_atomic(self):
        bad = Batch("widget", "L1", "2026-01-01", 0, 100)
        with self.assertRaises(WarehouseError):
            self.ledger.receive(bad)
        self.assertEqual(self.ledger.batches, [])
        bad_cost = Batch("widget", "L2", "2026-01-01", 1, -1)
        with self.assertRaises(WarehouseError):
            self.ledger.receive(bad_cost)
        self.assertEqual(self.ledger.batches, [])

    def test_receive_rejects_duplicate_lot_and_bad_dates(self):
        self.ledger.receive(self.b1)
        with self.assertRaises(WarehouseError):
            self.ledger.receive(Batch("widget", "L1", "2026-01-05", 2, 50))
        with self.assertRaises(WarehouseError):
            self.ledger.receive(Batch("widget", "L9", "2026-01-05", 2, 50, "2026-01-04"))
        with self.assertRaises(WarehouseError):
            self.ledger.receive(Batch("", "L9", "2026-01-05", 2, 50))
        self.assertEqual(len(self.ledger.batches), 1)

    def test_receive_accepts_empty_string_lot_guard(self):
        with self.assertRaises(WarehouseError):
            self.ledger.receive(Batch("widget", "  ", "2026-01-01", 1, 100))

    def test_batches_for_filters_sorts_and_returns_new_list(self):
        for batch in (self.b3, self.b2, self.b1):
            self.ledger.receive(batch)
        self.assertEqual(
            self.ledger.batches_for(sku="widget"), [self.b1, self.b2]
        )
        all_batches = self.ledger.batches_for()
        self.assertEqual(all_batches, [self.b3, self.b1, self.b2])
        all_batches.clear()
        self.assertEqual(len(self.ledger.batches), 3)

    def test_batches_for_include_empty_and_as_of_expiry(self):
        self.ledger.receive(self.b1)
        self.ledger.receive(self.b2)
        self.ledger.consume("widget", 10)
        self.assertEqual(self.ledger.batches_for("widget"), [self.b2])
        empty_included = self.ledger.batches_for("widget", include_empty=True)
        self.assertEqual(
            [(batch.lot, batch.quantity) for batch in empty_included],
            [("L1", 0), ("L2", 5)],
        )
        self.assertEqual(self.ledger.batches_for("widget", as_of="2026-02-01"), [self.b2])
        self.assertEqual(self.ledger.batches_for("widget", as_of="2026-02-02"), [self.b2])
        self.assertEqual(self.ledger.batches_for("widget", as_of="2026-03-02"), [])

    def test_reserve_release_and_available(self):
        self.ledger.receive(self.b1)
        self.ledger.receive(self.b2)
        reservation = self.ledger.reserve("widget", 8)
        self.assertEqual(reservation.reservation_id, "res-1")
        self.assertEqual(self.ledger.available("widget"), 7)
        with self.assertRaises(WarehouseError):
            self.ledger.reserve("widget", 8)
        self.assertEqual(self.ledger.available("widget"), 7)
        self.ledger.release("res-1")
        self.assertEqual(self.ledger.available("widget"), 15)
        with self.assertRaises(WarehouseError):
            self.ledger.release("res-1")
        with self.assertRaises(WarehouseError):
            self.ledger.reserve("widget", 0)
        self.assertEqual(self.ledger.available("widget"), 15)

    def test_consume_fifo_protects_reservations_and_is_atomic(self):
        self.ledger.receive(self.b1)
        self.ledger.receive(self.b2)
        self.ledger.reserve("widget", 3)
        chunks = self.ledger.consume("widget", 12)
        self.assertEqual([c["lot"] for c in chunks], ["L1", "L2"])
        self.assertEqual([c["quantity"] for c in chunks], [10, 2])
        self.assertEqual(chunks[1]["cost_cents"], 300)
        self.assertEqual(self.ledger.available("widget"), 0)
        snapshot = self.ledger.batches
        with self.assertRaises(WarehouseError):
            self.ledger.consume("widget", 1)
        self.assertEqual(self.ledger.batches, snapshot)

    def test_consume_lifo_and_invalid_method(self):
        self.ledger.receive(self.b1)
        self.ledger.receive(self.b2)
        chunks = self.ledger.consume("widget", 7, method="lifo")
        self.assertEqual([c["lot"] for c in chunks], ["L2", "L1"])
        self.assertEqual([c["quantity"] for c in chunks], [5, 2])
        with self.assertRaises(WarehouseError):
            self.ledger.consume("widget", 1, method="average")

    def test_empty_consume_and_missing_sku(self):
        with self.assertRaises(WarehouseError):
            self.ledger.consume("widget", 1)
        with self.assertRaises(WarehouseError):
            self.ledger.consume("widget", 0)
        self.assertEqual(self.ledger.batches, [])

    def test_round_half_up_and_weighted_average(self):
        self.assertEqual(round_half_up(3, 2), 2)
        self.assertEqual(round_half_up(1, 3), 0)
        self.assertEqual(round_half_up(5, 2), 3)
        with self.assertRaises(WarehouseError):
            round_half_up(1, 0)
        self.ledger.receive(Batch("widget", "A", "2026-01-01", 2, 3))
        self.assertEqual(weighted_average_cost(self.ledger, "widget"), 3)
        self.assertEqual(warehouse_value(self.ledger, "widget"), 6)
        self.assertEqual(weighted_average_cost(self.ledger, "missing"), 0)

    def test_valuation_shape_and_zero_stock(self):
        self.ledger.receive(self.b1)
        self.ledger.receive(self.b3)
        self.ledger.consume("widget", 10)
        result = valuation(self.ledger)
        self.assertEqual(
            result["widget"],
            {"quantity": 0, "value_cents": 0, "weighted_avg_cost_cents": 0},
        )
        self.assertEqual(
            result["gadget"],
            {"quantity": 4, "value_cents": 1000, "weighted_avg_cost_cents": 250},
        )

    def test_expiring_batches_inclusive_both_ends(self):
        self.ledger.receive(self.b1)
        self.ledger.receive(self.b2)
        self.assertEqual(
            [batch.lot for batch in expiring_batches(self.ledger, "2026-01-15", 17)],
            ["L1"],
        )
        self.assertEqual(
            [batch.lot for batch in expiring_batches(self.ledger, "2026-02-01", 0)],
            ["L1"],
        )
        self.assertEqual(
            [batch.lot for batch in expiring_batches(self.ledger, "2026-01-15", 45)],
            ["L1", "L2"],
        )
        with self.assertRaises(WarehouseError):
            expiring_batches(self.ledger, "2026-01-15", -1)

    def test_reorder_alerts_strict_threshold_and_expired_stock(self):
        self.ledger.receive(self.b1)
        self.ledger.receive(self.b2)
        alerts = reorder_alerts(
            self.ledger, {"widget": 15, "gadget": 0}, "2026-01-10"
        )
        self.assertEqual(alerts, [])
        alerts = reorder_alerts(self.ledger, {"widget": 16}, "2026-01-10")
        self.assertEqual(alerts[0]["shortfall"], 1)
        alerts = reorder_alerts(self.ledger, {"widget": 5}, "2026-03-02")
        self.assertEqual(alerts, [{"sku": "widget", "available": 0, "threshold": 5, "shortfall": 5}])

    def test_reorder_subtracts_reservations(self):
        self.ledger.receive(self.b1)
        self.ledger.reserve("widget", 6)
        alerts = reorder_alerts(self.ledger, {"widget": 5}, "2026-01-10")
        self.assertEqual(alerts[0]["available"], 4)
        self.assertEqual(alerts[0]["shortfall"], 1)


if __name__ == "__main__":
    unittest.main()
''',
    },
    "reference_files": {
        "warehouse/dates.py": r'''
"""Calendar date helpers."""

from __future__ import annotations

import datetime as _dt

from .models import WarehouseError


def parse_date(value):
    """Parse a strict YYYY-MM-DD date."""
    if isinstance(value, _dt.date) and not isinstance(value, _dt.datetime):
        return value
    if not isinstance(value, str) or len(value) != 10:
        raise WarehouseError(f"invalid date: {value!r}")
    try:
        parsed = _dt.date.fromisoformat(value)
    except ValueError as exc:
        raise WarehouseError(f"invalid date: {value!r}") from exc
    if parsed.isoformat() != value:
        raise WarehouseError(f"invalid date: {value!r}")
    return parsed
''',
        "warehouse/store.py": r'''
"""In-memory stock ledger."""

from __future__ import annotations

from dataclasses import replace

from .dates import parse_date
from .models import Batch, Reservation, WarehouseError


def _is_int(value):
    return isinstance(value, int) and not isinstance(value, bool)


class StockLedger:
    def __init__(self):
        self._batches = []
        self._reservations = {}
        self._next_res_id = 1

    @property
    def batches(self):
        return list(self._batches)

    def reservations(self):
        return dict(self._reservations)

    def _validate_batch(self, batch):
        if not isinstance(batch, Batch):
            raise WarehouseError("expected a Batch")
        if not isinstance(batch.sku, str) or not batch.sku.strip():
            raise WarehouseError("sku must be non-empty")
        if not isinstance(batch.lot, str) or not batch.lot.strip():
            raise WarehouseError("lot must be non-empty")
        if not _is_int(batch.quantity) or batch.quantity <= 0:
            raise WarehouseError("quantity must be a positive integer")
        if not _is_int(batch.unit_cost_cents) or batch.unit_cost_cents < 0:
            raise WarehouseError("unit cost must be a non-negative integer")
        received = parse_date(batch.received_date)
        if batch.expires_on is not None:
            expires = parse_date(batch.expires_on)
            if expires < received:
                raise WarehouseError("expires_on cannot precede received_date")
        for existing in self._batches:
            if existing.sku == batch.sku and existing.lot == batch.lot:
                raise WarehouseError("duplicate (sku, lot) batch")

    def receive(self, batch):
        self._validate_batch(batch)
        self._batches.append(batch)
        return batch

    def batches_for(self, sku=None, include_empty=False, as_of=None):
        as_of_date = parse_date(as_of) if as_of is not None else None
        result = []
        for batch in self._batches:
            if sku is not None and batch.sku != sku:
                continue
            if not include_empty and batch.quantity == 0:
                continue
            if as_of_date is not None and batch.expires_on is not None:
                if parse_date(batch.expires_on) < as_of_date:
                    continue
            result.append(batch)
        result.sort(key=lambda item: (item.sku, item.received_date, item.lot))
        return result

    def active_reserved(self, sku):
        return sum(
            reservation.quantity
            for reservation in self._reservations.values()
            if reservation.sku == sku and reservation.status == "active"
        )

    def available(self, sku, as_of=None):
        as_of_date = parse_date(as_of) if as_of is not None else None
        total = 0
        for batch in self._batches:
            if batch.sku != sku:
                continue
            if as_of_date is not None and batch.expires_on is not None:
                if parse_date(batch.expires_on) < as_of_date:
                    continue
            total += batch.quantity
        return total - self.active_reserved(sku)

    def reserve(self, sku, quantity, reservation_id=None):
        if not isinstance(sku, str) or not sku.strip():
            raise WarehouseError("sku must be non-empty")
        if not _is_int(quantity) or quantity <= 0:
            raise WarehouseError("quantity must be a positive integer")
        if reservation_id is None:
            while f"res-{self._next_res_id}" in self._reservations:
                self._next_res_id += 1
            reservation_id = f"res-{self._next_res_id}"
            next_id = self._next_res_id + 1
        else:
            if not isinstance(reservation_id, str) or not reservation_id.strip():
                raise WarehouseError("reservation id must be non-empty")
            next_id = self._next_res_id
        if reservation_id in self._reservations:
            raise WarehouseError("duplicate reservation id")
        if self.available(sku) < quantity:
            raise WarehouseError("insufficient available stock")
        reservation = Reservation(reservation_id, sku, quantity)
        self._reservations[reservation_id] = reservation
        self._next_res_id = next_id
        return reservation

    def release(self, reservation_id):
        reservation = self._reservations.get(reservation_id)
        if reservation is None:
            raise WarehouseError("unknown reservation")
        if reservation.status != "active":
            raise WarehouseError("reservation is not active")
        released = replace(reservation, status="released")
        self._reservations[reservation_id] = released
        return released

    def consume(self, sku, quantity, method="fifo"):
        if not _is_int(quantity) or quantity <= 0:
            raise WarehouseError("quantity must be a positive integer")
        if method not in ("fifo", "lifo"):
            raise WarehouseError("method must be fifo or lifo")
        if self.available(sku) < quantity:
            raise WarehouseError("insufficient stock")
        candidates = [
            (index, batch)
            for index, batch in enumerate(self._batches)
            if batch.sku == sku and batch.quantity > 0
        ]
        candidates.sort(key=lambda pair: (pair[1].received_date, pair[1].lot))
        if method == "lifo":
            candidates.reverse()
        chunks = []
        remaining = quantity
        for index, batch in candidates:
            if remaining == 0:
                break
            take = min(batch.quantity, remaining)
            self._batches[index] = replace(batch, quantity=batch.quantity - take)
            chunks.append(
                {
                    "lot": batch.lot,
                    "quantity": take,
                    "unit_cost_cents": batch.unit_cost_cents,
                    "cost_cents": take * batch.unit_cost_cents,
                }
            )
            remaining -= take
        return chunks
''',
        "warehouse/costing.py": r'''
"""Inventory valuation helpers."""

from __future__ import annotations

from .models import WarehouseError


def round_half_up(numerator, denominator):
    if not isinstance(numerator, int) or isinstance(numerator, bool) or numerator < 0:
        raise WarehouseError("numerator must be a non-negative integer")
    if (
        not isinstance(denominator, int)
        or isinstance(denominator, bool)
        or denominator <= 0
    ):
        raise WarehouseError("denominator must be a positive integer")
    return (2 * numerator + denominator) // (2 * denominator)


def warehouse_value(ledger, sku=None):
    total = 0
    for batch in ledger.batches_for(sku=sku, include_empty=True):
        total += batch.quantity * batch.unit_cost_cents
    return total


def weighted_average_cost(ledger, sku):
    value = warehouse_value(ledger, sku)
    quantity = sum(
        batch.quantity for batch in ledger.batches_for(sku=sku, include_empty=True)
    )
    if quantity == 0:
        return 0
    return round_half_up(value, quantity)


def valuation(ledger):
    skus = sorted({batch.sku for batch in ledger.batches_for(include_empty=True)})
    result = {}
    for sku in skus:
        quantity = sum(
            batch.quantity for batch in ledger.batches_for(sku=sku, include_empty=True)
        )
        value = warehouse_value(ledger, sku)
        result[sku] = {
            "quantity": quantity,
            "value_cents": value,
            "weighted_avg_cost_cents": round_half_up(value, quantity) if quantity else 0,
        }
    return result
''',
        "warehouse/expiry.py": r'''
"""Expiry and reorder reports."""

from __future__ import annotations

import datetime as _dt

from .dates import parse_date
from .models import WarehouseError


def expiring_batches(ledger, as_of, within_days):
    as_of_date = parse_date(as_of)
    if (
        not isinstance(within_days, int)
        or isinstance(within_days, bool)
        or within_days < 0
    ):
        raise WarehouseError("within_days must be a non-negative integer")
    cutoff = as_of_date + _dt.timedelta(days=within_days)
    result = []
    for batch in ledger.batches_for():
        if batch.expires_on is None:
            continue
        expiry = parse_date(batch.expires_on)
        if as_of_date <= expiry <= cutoff:
            result.append(batch)
    result.sort(key=lambda item: (item.expires_on, item.sku, item.lot))
    return result


def reorder_alerts(ledger, thresholds, as_of):
    as_of_date = parse_date(as_of)
    alerts = []
    for sku, threshold in sorted(thresholds.items()):
        if (
            not isinstance(threshold, int)
            or isinstance(threshold, bool)
            or threshold < 0
        ):
            raise WarehouseError("thresholds must be non-negative integers")
        available = ledger.available(sku, as_of=as_of_date.isoformat())
        if available < threshold:
            alerts.append(
                {
                    "sku": sku,
                    "available": available,
                    "threshold": threshold,
                    "shortfall": threshold - available,
                }
            )
    return alerts
''',
    },
    "hidden_checks": {
        "warehouse_hidden.py": r'''
import datetime as dt

from warehouse import (
    Batch,
    StockLedger,
    WarehouseError,
    expiring_batches,
    parse_date,
    reorder_alerts,
    round_half_up,
    valuation,
    warehouse_value,
    weighted_average_cost,
)


def _ledger(*batches):
    ledger = StockLedger()
    for batch in batches:
        ledger.receive(batch)
    return ledger


def check_parse_date_strict_edge_cases():
    assert parse_date("2024-02-29") == dt.date(2024, 2, 29)
    for bad in ["2024-02-30", "2026-1-01", "2026-01-1", "20260101", " 2026-01-01", ""]:
        try:
            parse_date(bad)
        except WarehouseError:
            continue
        raise AssertionError(f"expected WarehouseError for {bad!r}")
    return "strict date parsing"


def check_receive_non_string_and_bool_validation():
    ledger = StockLedger()
    bad_batches = [
        Batch("sku", "lot", "2026-01-01", True, 100),
        Batch("sku", "lot", "2026-01-01", 1, True),
        Batch("sku", "lot", "2026-01-01", 1.5, 100),
        Batch("sku", "lot", "2026-01-01", 1, 1.0),
        Batch("sku", "lot", "2026-01-01", 1, 100, "2025-12-31"),
    ]
    for batch in bad_batches:
        try:
            ledger.receive(batch)
        except WarehouseError:
            continue
        raise AssertionError(f"expected rejection for {batch!r}")
    assert ledger.batches == []
    return "type and expiry validation atomic"


def check_batches_for_as_of_and_sorting():
    ledger = _ledger(
        Batch("b", "2", "2026-01-05", 1, 10, None),
        Batch("a", "2", "2026-01-05", 1, 10, "2026-01-10"),
        Batch("a", "1", "2026-01-05", 1, 10, "2026-01-11"),
        Batch("a", "3", "2026-01-04", 1, 10, "2026-01-09"),
    )
    assert [b.lot for b in ledger.batches_for(sku="a")] == ["3", "1", "2"]
    assert [b.lot for b in ledger.batches_for(sku="a", as_of="2026-01-10")] == ["1", "2"]
    assert [b.lot for b in ledger.batches_for(sku="a", as_of="2026-01-11")] == ["1"]
    return "inclusive as_of and stable sort"


def check_reserve_generated_ids_skip_collisions_and_available_as_of():
    ledger = _ledger(
        Batch("s", "L1", "2026-01-01", 5, 100, "2026-01-05"),
        Batch("s", "L2", "2026-01-02", 4, 100, None),
    )
    ledger.reserve("s", 1, "res-1")
    ledger.reserve("s", 1)
    reservations = ledger.reservations()
    assert "res-2" in reservations, reservations
    assert ledger.available("s") == 7
    assert ledger.available("s", as_of="2026-01-05") == 7
    assert ledger.available("s", as_of="2026-01-06") == 2
    return "id collision skip and as_of availability"


def check_reserve_duplicate_and_insufficient_are_atomic():
    ledger = _ledger(Batch("s", "L1", "2026-01-01", 3, 100))
    ledger.reserve("s", 3, "r1")
    before = ledger.reservations()
    try:
        ledger.reserve("s", 1, "r1")
    except WarehouseError:
        pass
    else:
        raise AssertionError("duplicate id accepted")
    try:
        ledger.reserve("s", 1, "r2")
    except WarehouseError:
        pass
    else:
        raise AssertionError("over-reservation accepted")
    assert ledger.reservations() == before
    return "reservation errors do not mutate"


def check_consume_atomic_with_reservations_and_lifo_ties():
    ledger = _ledger(
        Batch("s", "A", "2026-01-01", 4, 10),
        Batch("s", "B", "2026-01-01", 2, 20),
        Batch("s", "C", "2026-01-02", 1, 30),
    )
    ledger.reserve("s", 2)
    before = ledger.batches
    try:
        ledger.consume("s", 6)
    except WarehouseError:
        pass
    else:
        raise AssertionError("consumed reserved stock")
    assert ledger.batches == before
    chunks = ledger.consume("s", 5, method="lifo")
    assert [c["lot"] for c in chunks] == ["C", "B", "A"], chunks
    assert [c["quantity"] for c in chunks] == [1, 2, 2], chunks
    assert sum(c["cost_cents"] for c in chunks) == 30 + 40 + 20
    assert ledger.available("s") == 0
    return "protected reservation and reverse tie order"


def check_round_half_up_large_and_zero():
    assert round_half_up(0, 7) == 0
    assert round_half_up(7, 2) == 4
    assert round_half_up(1, 2) == 1
    assert round_half_up(10**12 + 1, 2) == 500000000001
    for bad in [(-1, 2), (1, 0), (1, -2)]:
        try:
            round_half_up(*bad)
        except WarehouseError:
            continue
        raise AssertionError(f"expected invalid args {bad}")
    return "integer half-up edge values"


def check_valuation_multiple_batches_and_rounding_tie():
    ledger = _ledger(
        Batch("w", "L1", "2026-01-01", 1, 1),
        Batch("w", "L2", "2026-01-02", 1, 2),
        Batch("x", "L1", "2026-01-01", 3, 100),
    )
    ledger.consume("w", 1)
    result = valuation(ledger)
    assert result["w"] == {
        "quantity": 1,
        "value_cents": 2,
        "weighted_avg_cost_cents": 2,
    }, result
    assert result["x"]["weighted_avg_cost_cents"] == 100
    assert warehouse_value(ledger) == 302
    assert weighted_average_cost(ledger, "missing") == 0
    return "multi-batch valuation"


def check_expiring_batches_empty_expired_and_sorting():
    ledger = _ledger(
        Batch("b", "L1", "2026-01-01", 2, 10, "2026-01-20"),
        Batch("a", "L2", "2026-01-01", 2, 10, "2026-01-20"),
        Batch("a", "L3", "2026-01-01", 2, 10, "2026-01-19"),
        Batch("a", "L5", "2026-01-01", 2, 10, "2026-01-18"),
        Batch("z", "Z1", "2026-01-01", 2, 10, "2026-01-20"),
    )
    ledger.consume("z", 2)
    result = expiring_batches(ledger, "2026-01-20", 0)
    assert [b.lot for b in result] == ["L2", "L1"], [b.lot for b in result]
    assert expiring_batches(ledger, "2026-01-21", 30) == []
    return "inclusive window, zero quantity excluded, ordering"


def check_reorder_alerts_empty_thresholds_and_equal_available():
    ledger = _ledger(
        Batch("s", "L1", "2026-01-01", 5, 10, "2026-01-10"),
        Batch("s", "L2", "2026-01-01", 2, 10, None),
    )
    ledger.reserve("s", 1)
    assert reorder_alerts(ledger, {}, "2026-01-05") == []
    assert reorder_alerts(ledger, {"s": 6}, "2026-01-05") == []
    alerts = reorder_alerts(ledger, {"s": 11}, "2026-01-11")
    assert alerts == [{"sku": "s", "available": 1, "threshold": 11, "shortfall": 10}], alerts
    return "threshold equality and expiry/reservation interaction"
''',
    },
}

from .expansions import inventory_warehouse_expansion as _expansion  # noqa: E402

REPO["extensions"] = [_expansion.EXTENSION]
