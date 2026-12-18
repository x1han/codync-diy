"""Scenario 1: inventory / ledger style multi-repo workload."""

from . import inventory_audit, inventory_billing, inventory_warehouse

SCENARIO = {
    "id": "inventory-ledger",
    "title": "Inventory and ledger operations across three repositories",
    "description": (
        "Warehouse stock ledger (reservations, FIFO/LIFO consumption, valuation, expiry), "
        "billing (line tax rounding, discount allocation, proration, statements), and "
        "audit (append-only journal, canonical hash chain, UTC reports, CSV export)."
    ),
    "repos": {
        "warehouse": inventory_warehouse.REPO,
        "billing": inventory_billing.REPO,
        "audit": inventory_audit.REPO,
    },
}
