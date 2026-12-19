"""Warehouse scenario expansion: pick planning and inventory aging."""

PLANNING_REFERENCE = r'''
"""Deterministic pick planning for warehouse stock batches."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date

from .dates import parse_date
from .models import WarehouseError


@dataclass(frozen=True)
class PickRequest:
    order_id: str
    sku: str
    quantity: int
    priority: int = 0


def _is_int(value):
    return isinstance(value, int) and not isinstance(value, bool)


def validate_requests(requests):
    if not isinstance(requests, (list, tuple)) or not requests:
        raise WarehouseError("requests must be a non-empty list or tuple")
    seen = set()
    normalized = []
    for request in requests:
        if not isinstance(request, PickRequest):
            raise WarehouseError("every request must be a PickRequest")
        if not isinstance(request.order_id, str) or not request.order_id.strip():
            raise WarehouseError("order_id must be a non-empty string")
        if not isinstance(request.sku, str) or not request.sku.strip():
            raise WarehouseError("sku must be a non-empty string")
        if not _is_int(request.quantity) or request.quantity <= 0:
            raise WarehouseError("quantity must be a positive integer")
        if not _is_int(request.priority):
            raise WarehouseError("priority must be an integer")
        if request.order_id in seen:
            raise WarehouseError(f"duplicate order_id: {request.order_id}")
        seen.add(request.order_id)
        normalized.append(request)
    return normalized


def _order_batches(eligible, strategy):
    if strategy == "fefo":
        return sorted(
            eligible,
            key=lambda b: (
                b.expires_on is None,
                parse_date(b.expires_on) if b.expires_on is not None else date.max,
                parse_date(b.received_date),
                b.lot,
            ),
        )
    if strategy == "fifo":
        return sorted(eligible, key=lambda b: (parse_date(b.received_date), b.lot))
    return sorted(
        eligible,
        key=lambda b: (parse_date(b.received_date), b.lot),
        reverse=True,
    )


def allocate_picks(
    ledger,
    requests,
    *,
    as_of=None,
    strategy="fefo",
    allow_partial=False,
):
    normalized = validate_requests(requests)
    if strategy not in ("fefo", "fifo", "lifo"):
        raise WarehouseError(f"unknown allocation strategy: {strategy!r}")
    if not isinstance(allow_partial, bool):
        raise WarehouseError("allow_partial must be a bool")
    as_of_date = parse_date(as_of) if as_of is not None else None
    eligible = [batch for batch in ledger.batches if batch.quantity > 0]
    if as_of_date is not None:
        eligible = [
            batch
            for batch in eligible
            if batch.expires_on is None
            or parse_date(batch.expires_on) >= as_of_date
        ]
    ordered_batches = _order_batches(eligible, strategy)
    items = [{"batch": batch, "remaining": batch.quantity} for batch in ordered_batches]
    by_sku = {}
    for item in items:
        by_sku.setdefault(item["batch"].sku, []).append(item)
    pool = {}
    for sku, sku_items in by_sku.items():
        total = sum(item["remaining"] for item in sku_items)
        pool[sku] = max(0, total - ledger.active_reserved(sku))

    processing_order = sorted(
        enumerate(normalized), key=lambda pair: (-pair[1].priority, pair[0])
    )
    lines = []
    shortfalls = []
    for _, request in processing_order:
        need = request.quantity
        for item in by_sku.get(request.sku, []):
            if need <= 0 or pool.get(request.sku, 0) <= 0:
                break
            take = min(item["remaining"], need, pool[request.sku])
            if take <= 0:
                continue
            item["remaining"] -= take
            pool[request.sku] -= take
            need -= take
            batch = item["batch"]
            lines.append(
                {
                    "order_id": request.order_id,
                    "sku": request.sku,
                    "lot": batch.lot,
                    "quantity": take,
                    "unit_cost_cents": batch.unit_cost_cents,
                    "cost_cents": take * batch.unit_cost_cents,
                }
            )
        if need > 0:
            if not allow_partial:
                raise WarehouseError(
                    f"insufficient stock for {request.order_id}/{request.sku}"
                )
            shortfalls.append(
                {
                    "order_id": request.order_id,
                    "sku": request.sku,
                    "requested": request.quantity,
                    "allocated": request.quantity - need,
                    "missing": need,
                }
            )
    return {
        "strategy": strategy,
        "as_of": as_of_date.isoformat() if as_of_date else None,
        "lines": lines,
        "shortfalls": shortfalls,
    }
'''

AGING_REFERENCE = r'''
"""Inventory aging buckets."""

from __future__ import annotations

from .dates import parse_date
from .models import WarehouseError


def _validate_thresholds(thresholds):
    if not isinstance(thresholds, (list, tuple)):
        raise WarehouseError("thresholds must be a list or tuple")
    cleaned = []
    for value in thresholds:
        if not isinstance(value, int) or isinstance(value, bool) or value < 0:
            raise WarehouseError("thresholds must be non-negative integers")
        if cleaned and value <= cleaned[-1]:
            raise WarehouseError("thresholds must be strictly increasing")
        cleaned.append(value)
    return cleaned


def aging_report(ledger, as_of, thresholds):
    as_of_date = parse_date(as_of)
    limits = _validate_thresholds(thresholds)
    buckets = []
    previous = -1
    for limit in limits:
        buckets.append(
            {
                "min_days": previous + 1,
                "max_days": limit,
                "quantity": 0,
                "value_cents": 0,
                "items": [],
            }
        )
        previous = limit
    buckets.append(
        {
            "min_days": previous + 1,
            "max_days": None,
            "quantity": 0,
            "value_cents": 0,
            "items": [],
        }
    )
    for batch in sorted(
        ledger.batches,
        key=lambda b: (parse_date(b.received_date), b.sku, b.lot),
    ):
        if batch.quantity <= 0:
            continue
        received_date = parse_date(batch.received_date)
        if received_date > as_of_date:
            raise WarehouseError(
                f"batch {batch.sku}/{batch.lot} received after as_of"
            )
        age_days = (as_of_date - received_date).days
        bucket_index = len(limits)
        for index, limit in enumerate(limits):
            if age_days <= limit:
                bucket_index = index
                break
        bucket = buckets[bucket_index]
        value_cents = batch.quantity * batch.unit_cost_cents
        bucket["quantity"] += batch.quantity
        bucket["value_cents"] += value_cents
        bucket["items"].append(
            {
                "sku": batch.sku,
                "lot": batch.lot,
                "received_date": received_date.isoformat(),
                "age_days": age_days,
                "quantity": batch.quantity,
                "value_cents": value_cents,
            }
        )
    for bucket in buckets:
        bucket["items"].sort(key=lambda item: (item["sku"], item["lot"]))
    return buckets
'''

PLANNING_BUGGY = (
    PLANNING_REFERENCE
    .replace(
        '        if request.order_id in seen:\n            raise WarehouseError(f"duplicate order_id: {request.order_id}")\n',
        "",
    )
    .replace(
        "    processing_order = sorted(\n        enumerate(normalized), key=lambda pair: (-pair[1].priority, pair[0])\n    )",
        "    processing_order = list(enumerate(normalized))",
    )
    .replace(
        "            if batch.expires_on is None\n            or parse_date(batch.expires_on) >= as_of_date",
        "            if batch.expires_on is not None and parse_date(batch.expires_on) > as_of_date",
    )
    .replace(
        "                b.expires_on is None,\n                parse_date(b.expires_on) if b.expires_on is not None else date.max,",
        "                b.expires_on is not None,\n                parse_date(b.expires_on) if b.expires_on is not None else date.min,",
    )
    .replace(
        "        if need > 0:\n            if not allow_partial:",
        "        if need > 0:\n            if True:",
    )
)

AGING_BUGGY = (
    AGING_REFERENCE
    .replace(
        "        if batch.quantity <= 0:\n            continue\n",
        "",
    )
    .replace(
        "        if batch.received_date > as_of_date:\n            raise WarehouseError(\n                f\"batch {batch.sku}/{batch.lot} received after as_of\"\n            )\n",
        "",
    )
    .replace(
        "            if age_days <= limit:",
        "            if age_days < limit:",
    )
)

TESTS = r'''

from warehouse.aging import aging_report
from warehouse.planning import PickRequest, allocate_picks


def _planning_ledger():
    ledger = StockLedger()
    ledger.receive(Batch("s", "L1", "2026-01-01", 3, 100, "2026-01-10"))
    ledger.receive(Batch("s", "L2", "2026-01-02", 4, 120, None))
    ledger.receive(Batch("t", "T1", "2026-01-03", 5, 50, "2026-01-08"))
    return ledger


class WarehousePlanningTests(unittest.TestCase):
    def test_pick_request_validation_and_duplicate_ids(self):
        with self.assertRaises(WarehouseError):
            allocate_picks(_planning_ledger(), [])
        with self.assertRaises(WarehouseError):
            allocate_picks(
                _planning_ledger(),
                [PickRequest("o1", "s", 0)],
            )
        with self.assertRaises(WarehouseError):
            allocate_picks(
                _planning_ledger(),
                [PickRequest("o1", "s", 1), PickRequest("o1", "t", 1)],
            )
        with self.assertRaises(WarehouseError):
            allocate_picks(
                _planning_ledger(),
                [PickRequest("o1", "s", 1, priority=True)],
            )
        with self.assertRaises(WarehouseError):
            allocate_picks(_planning_ledger(), [PickRequest("o1", "s", 1)], strategy="invalid")

    def test_priority_controls_scarce_allocation(self):
        ledger = _planning_ledger()
        plan = allocate_picks(
            ledger,
            [
                PickRequest("low", "s", 3, priority=1),
                PickRequest("high", "s", 4, priority=5),
            ],
            strategy="fifo",
        )
        self.assertEqual(
            [(line["order_id"], line["lot"], line["quantity"]) for line in plan["lines"]],
            [("high", "L1", 3), ("high", "L2", 1), ("low", "L2", 3)],
        )
        self.assertEqual(plan["shortfalls"], [])
        self.assertEqual(ledger.available("s"), 7)

    def test_shortfalls_atomic_and_allow_partial(self):
        ledger = _planning_ledger()
        with self.assertRaises(WarehouseError):
            allocate_picks(ledger, [PickRequest("o1", "s", 8)])
        plan = allocate_picks(
            ledger,
            [PickRequest("o1", "s", 8), PickRequest("o2", "t", 2)],
            allow_partial=True,
            strategy="fifo",
        )
        self.assertEqual(plan["shortfalls"], [
            {"order_id": "o1", "sku": "s", "requested": 8, "allocated": 7, "missing": 1}
        ])
        self.assertEqual(
            [line["order_id"] for line in plan["lines"]],
            ["o1", "o1", "o2"],
        )
        self.assertEqual(ledger.available("s"), 7)

    def test_fefo_expiry_boundary_and_reservations(self):
        ledger = _planning_ledger()
        ledger.reserve("s", 2)
        plan = allocate_picks(ledger, [PickRequest("o1", "s", 5)], strategy="fefo")
        self.assertEqual(
            [(line["lot"], line["quantity"]) for line in plan["lines"]],
            [("L1", 3), ("L2", 2)],
        )
        self.assertEqual(plan["as_of"], None)
        self.assertEqual(ledger.available("s"), 5)
        with self.assertRaises(WarehouseError):
            allocate_picks(ledger, [PickRequest("o1", "s", 6)], strategy="fefo")

    def test_fefo_as_of_expiry_inclusive_and_nonexpiring_last(self):
        ledger = StockLedger()
        ledger.receive(Batch("s", "NONE", "2026-01-01", 2, 10, None))
        ledger.receive(Batch("s", "LATE", "2026-01-01", 2, 10, "2026-02-01"))
        ledger.receive(Batch("s", "EDGE", "2026-01-01", 2, 10, "2026-01-15"))
        plan = allocate_picks(
            ledger,
            [PickRequest("o1", "s", 5)],
            as_of="2026-01-15",
            strategy="fefo",
        )
        self.assertEqual(
            [(line["lot"], line["quantity"]) for line in plan["lines"]],
            [("EDGE", 2), ("LATE", 2), ("NONE", 1)],
        )
        plan2 = allocate_picks(
            ledger,
            [PickRequest("o1", "s", 4, priority=3)],
            as_of="2026-01-15",
            strategy="lifo",
        )
        self.assertEqual([line["lot"] for line in plan2["lines"]], ["NONE", "LATE"])

    def test_aging_buckets_inclusive_boundaries_and_items(self):
        ledger = StockLedger()
        ledger.receive(Batch("b", "L2", "2026-01-21", 2, 100))
        ledger.receive(Batch("a", "L1", "2026-01-21", 1, 50))
        ledger.receive(Batch("c", "L3", "2026-01-01", 3, 10))
        ledger.receive(Batch("d", "L4", "2025-12-31", 1, 7))
        report = aging_report(ledger, "2026-01-31", [10, 30])
        self.assertEqual(
            [(b["min_days"], b["max_days"], b["quantity"], b["value_cents"]) for b in report],
            [(0, 10, 3, 250), (11, 30, 3, 30), (31, None, 1, 7)],
        )
        self.assertEqual(
            [item["lot"] for item in report[0]["items"]],
            ["L1", "L2"],
        )
        self.assertEqual(report[1]["items"][0]["age_days"], 30)

    def test_aging_validation_and_zero_quantity_excluded(self):
        ledger = StockLedger()
        ledger.receive(Batch("a", "L1", "2026-01-01", 2, 100))
        ledger.receive(Batch("b", "L2", "2026-01-02", 1, 50))
        ledger.consume("b", 1)
        report = aging_report(ledger, "2026-01-03", [])
        self.assertEqual(len(report), 1)
        self.assertEqual(report[0]["quantity"], 2)
        self.assertEqual(report[0]["value_cents"], 200)
        with self.assertRaises(WarehouseError):
            aging_report(ledger, "2026-01-03", [5, 5])
        with self.assertRaises(WarehouseError):
            aging_report(ledger, "2026-01-03", [-1])
        with self.assertRaises(WarehouseError):
            aging_report(ledger, "2025-12-31", [10])
'''

HIDDEN = r'''

from warehouse.aging import aging_report
from warehouse.planning import PickRequest, allocate_picks


def check_planning_validation_duplicates_and_types():
    ledger = StockLedger()
    ledger.receive(Batch("s", "L1", "2026-01-01", 5, 100))
    for bad in [
        [PickRequest("", "s", 1)],
        [PickRequest("o", "", 1)],
        [PickRequest("o", "s", -1)],
        [PickRequest("o", "s", 1.5)],
        [PickRequest("o", "s", 1, priority=False)],
        [PickRequest("o", "s", 1), PickRequest("o", "s", 2)],
    ]:
        try:
            allocate_picks(ledger, bad)
        except WarehouseError:
            continue
        raise AssertionError(f"expected validation failure for {bad!r}")
    return "request validation atomic"


def check_planning_priority_fifo_and_costs():
    ledger = StockLedger()
    ledger.receive(Batch("s", "B", "2026-01-02", 3, 20))
    ledger.receive(Batch("s", "A", "2026-01-02", 2, 10))
    ledger.receive(Batch("s", "C", "2026-01-01", 4, 30))
    plan = allocate_picks(
        ledger,
        [
            PickRequest("o1", "s", 5, priority=1),
            PickRequest("o2", "s", 3, priority=9),
        ],
        strategy="fifo",
    )
    assert [(x["order_id"], x["lot"], x["quantity"]) for x in plan["lines"]] == [
        ("o2", "C", 3),
        ("o1", "C", 1),
        ("o1", "A", 2),
        ("o1", "B", 2),
    ], plan
    assert sum(x["cost_cents"] for x in plan["lines"]) == 90 + 30 + 20 + 40
    assert plan["shortfalls"] == []
    return "priority ordering and cost aggregation"


def check_planning_as_of_fefo_reservations_and_lifo():
    ledger = StockLedger()
    ledger.receive(Batch("s", "EXPIRED", "2026-01-01", 5, 10, "2026-01-09"))
    ledger.receive(Batch("s", "EDGE", "2026-01-02", 2, 10, "2026-01-10"))
    ledger.receive(Batch("s", "NONE", "2026-01-03", 3, 10, None))
    ledger.reserve("s", 1)
    plan = allocate_picks(
        ledger,
        [PickRequest("o1", "s", 4)],
        as_of="2026-01-10",
        strategy="fefo",
    )
    assert [(x["lot"], x["quantity"]) for x in plan["lines"]] == [
        ("EDGE", 2),
        ("NONE", 2),
    ], plan
    plan2 = allocate_picks(
        ledger,
        [PickRequest("o1", "s", 2)],
        as_of="2026-01-10",
        strategy="lifo",
        allow_partial=True,
    )
    assert [(x["lot"], x["quantity"]) for x in plan2["lines"]] == [("NONE", 2)]
    return "as_of inclusive, reservations, and lifo"


def check_planning_partial_shortfalls_and_no_mutation():
    ledger = StockLedger()
    ledger.receive(Batch("s", "L1", "2026-01-01", 2, 10))
    ledger.receive(Batch("s", "L2", "2026-01-02", 2, 20))
    ledger.reserve("s", 1)
    before = ledger.batches
    plan = allocate_picks(
        ledger,
        [
            PickRequest("o1", "s", 2),
            PickRequest("o2", "s", 2),
        ],
        allow_partial=True,
    )
    assert [(x["order_id"], x["lot"], x["quantity"]) for x in plan["lines"]] == [
        ("o1", "L1", 2),
        ("o2", "L2", 1),
    ], plan
    assert plan["shortfalls"] == [
        {"order_id": "o2", "sku": "s", "requested": 2, "allocated": 1, "missing": 1}
    ], plan
    assert ledger.batches == before
    return "partial allocation and shortfalls"


def check_aging_threshold_validation_boundaries_and_future():
    ledger = StockLedger()
    ledger.receive(Batch("s", "L1", "2026-01-01", 2, 100))
    ledger.receive(Batch("s", "L2", "2025-12-31", 1, 50))
    report = aging_report(ledger, "2026-01-11", [10])
    assert report[0]["quantity"] == 2 and report[1]["quantity"] == 1, report
    assert report[0]["min_days"] == 0 and report[0]["max_days"] == 10, report
    assert report[1]["min_days"] == 11 and report[1]["max_days"] is None, report
    for bad in [[-1], [10, 10], [20, 10], [1.5], "10"]:
        try:
            aging_report(ledger, "2026-01-11", bad)
        except WarehouseError:
            continue
        raise AssertionError(f"expected threshold rejection for {bad!r}")
    try:
        aging_report(ledger, "2025-12-31", [10])
    except WarehouseError:
        pass
    else:
        raise AssertionError("future receipt accepted as_of")
    _aging_empty_and_multi_bucket()
    return "aging boundaries and validation"


def _aging_empty_and_multi_bucket():
    ledger = StockLedger()
    ledger.receive(Batch("b", "L2", "2026-01-21", 2, 50))
    ledger.receive(Batch("a", "L1", "2026-01-21", 1, 100))
    ledger.receive(Batch("c", "L3", "2026-01-01", 3, 10))
    ledger.receive(Batch("d", "L4", "2025-12-31", 2, 5))
    report = aging_report(ledger, "2026-01-31", [0, 15, 30])
    assert [(b["min_days"], b["max_days"], b["quantity"], b["value_cents"]) for b in report] == [
        (0, 0, 0, 0),
        (1, 15, 3, 200),
        (16, 30, 3, 30),
        (31, None, 2, 10),
    ], report
    assert [i["lot"] for i in report[1]["items"]] == ["L1", "L2"]
    assert [i["lot"] for i in report[2]["items"]] == ["L3"]
    assert [i["lot"] for i in report[3]["items"]] == ["L4"]
    assert aging_report(StockLedger(), "2026-01-31", [10])[0]["quantity"] == 0
    return "multi-bucket aging and empty ledger"
'''

EXTENSION = {
    "files": {
        "warehouse/planning.py": PLANNING_BUGGY,
        "warehouse/aging.py": AGING_BUGGY,
    },
    "reference_files": {
        "warehouse/planning.py": PLANNING_REFERENCE,
        "warehouse/aging.py": AGING_REFERENCE,
    },
    "tests": TESTS,
    "hidden_checks": {"warehouse_hidden.py": HIDDEN},
    "objective": (
        "planning.allocate_picks validates requests (PickRequest non-empty str order_id/sku, positive int "
        "quantity, int non-bool priority, unique order_id) and supports strategies fefo/fifo/lifo, as_of expiry "
        "(expires_on strictly before as_of excluded), active reservations subtracted per sku, priority descending "
        "then input order, allow_partial shortfalls, cost_cents per line, and never mutates the ledger; "
        "aging.aging_report validates strict increasing non-negative int thresholds and as_of, excludes zero "
        "quantity batches, rejects future receipts, groups positive batches into inclusive age buckets "
        "(min_days, max_days, quantity, value_cents, items sorted by sku/lot with age_days)."
    ),
}
