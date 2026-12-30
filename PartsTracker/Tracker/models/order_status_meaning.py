"""What each work-order and order status MEANS — one table per field, read by every
service that asks a status question (batch 59, 2026-12-17; the part statuses have theirs
in part_status_meaning).

Twenty-four places spelled "ended" as a hand pair (COMPLETED, CANCELLED) and five more
spelled "open" or "working" as their own tuples; a list someone has to remember to update
is how the part statuses drifted. Each status is listed here once with its properties; the
sets the services read are derived. A list that is genuinely one place's own question is a
named derivation below, with why.

Codes as plain strings (WorkOrderStatus / OrdersStatus are TextChoices, so `in` tests and
`__in=` filters take them as they are); no import from the model module, which imports
this one.

Work-order properties:
    open      not ended — still owed: in flight for change control, demand and supply for
              sourcing, on the dispatch list. An order on hold is open.
    ended     COMPLETED or CANCELLED: nothing more happens on it; its units stop, its holds
              clear (work_order.end_work_order).
    working   open and not held: what the scheduler plans, what a delivery is chased for,
              what a part may advance and an outside process may send out on.
    held      on hold.

Order properties:
    open      not ended (an RFI is open: a customer asked, nothing is decided yet).
    ended     COMPLETED or CANCELLED.
"""
from __future__ import annotations

PENDING, IN_PROGRESS, ON_HOLD = "PENDING", "IN_PROGRESS", "ON_HOLD"
COMPLETED, CANCELLED, RFI = "COMPLETED", "CANCELLED", "RFI"

WORK_ORDER_STATUS_PROPERTIES: dict[str, frozenset] = {
    PENDING: frozenset({"open", "working"}),
    IN_PROGRESS: frozenset({"open", "working"}),
    ON_HOLD: frozenset({"open", "held"}),
    COMPLETED: frozenset({"ended"}),
    CANCELLED: frozenset({"ended"}),
}

ORDER_STATUS_PROPERTIES: dict[str, frozenset] = {
    RFI: frozenset({"open"}),
    PENDING: frozenset({"open"}),
    IN_PROGRESS: frozenset({"open"}),
    ON_HOLD: frozenset({"open"}),
    COMPLETED: frozenset({"ended"}),
    CANCELLED: frozenset({"ended"}),
}


def _having(table: dict, prop: str) -> frozenset:
    return frozenset(code for code, props in table.items() if prop in props)


WO_OPEN = _having(WORK_ORDER_STATUS_PROPERTIES, "open")
WO_ENDED = _having(WORK_ORDER_STATUS_PROPERTIES, "ended")
WO_WORKING = _having(WORK_ORDER_STATUS_PROPERTIES, "working")
# What the scheduler leaves out: ended, or held (a held job isn't planned).
WO_NOT_WORKING = frozenset(WORK_ORDER_STATUS_PROPERTIES) - WO_WORKING

# A job whose status is itself the fact that work began: In progress (mark_started sets it
# only when someone starts work) or Completed. A held job may or may not have been
# started, so its visits decide (work_order.open_order_status).
WO_WORK_BEGAN = frozenset({IN_PROGRESS, COMPLETED})

ORDER_OPEN = _having(ORDER_STATUS_PROPERTIES, "open")
ORDER_ENDED = _having(ORDER_STATUS_PROPERTIES, "ended")
# Statuses a person sets — a hold, a cancel, an RFI not yet firmed — that reading the
# order's status from its lines and work never overwrites (work_order.recheck_order).
ORDER_SET_BY_HAND = frozenset({ON_HOLD, CANCELLED, RFI})
