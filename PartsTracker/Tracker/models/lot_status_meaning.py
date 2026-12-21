"""What each material-lot status MEANS — one table, read by every service that asks a lot
status question (batch 60, 2026-12-17; parts, work orders and orders have theirs).

Thirty-three hand lists of lot statuses were found by the status lint's first run over
lots; most were the same few questions spelled again (on hand, at the dock, received at
all, here on site). Each status is listed once with its properties and the sets the
services read are derived. A list that is genuinely one action's own rule — the statuses
a transition may start from — stays with the action, in the lint's allowed list with why.

Codes as plain strings; no import from the model module, which imports this one.

Properties:
    awaited      ordered, not here yet (ON_ORDER).
    pending      at the dock waiting on its receiving decision.
    on_hand      accepted stock: what consumption draws, planning nets, a count adjusts.
    held         under a hold (a QUARANTINE lot; see MaterialLot.AT_DOCK for which holds
                 are still at receiving).
    on_site      in the building and ours to act on: a split, a quantity adjustment.
    present      physically here at all — on site, or rejected and waiting to go back.
                 What a location move may place.
    gone         nothing more happens to it as stock: used up, scrapped, rejected,
                 returned, cancelled or shipped.
    never_here   it never arrived: still on order, or the receipt was cancelled.
    drawn        a draw set it (in use, consumed): what returning a draw may undo.
    passed       it passed receiving at some point (accepted, then drawn or shipped).
    decided      a receiving outcome: accepted or rejected.
"""
from __future__ import annotations

ON_ORDER, RECEIVED, AWAITING_INSPECTION = "ON_ORDER", "RECEIVED", "AWAITING_INSPECTION"
ACCEPTED, IN_USE, QUARANTINE, REJECTED = "ACCEPTED", "IN_USE", "QUARANTINE", "REJECTED"
CONSUMED, SCRAPPED, RETURNED = "CONSUMED", "SCRAPPED", "RETURNED"
CANCELLED, SHIPPED = "CANCELLED", "SHIPPED"

STATUS_PROPERTIES: dict[str, frozenset] = {
    ON_ORDER: frozenset({"awaited", "never_here"}),
    RECEIVED: frozenset({"pending", "on_site", "present"}),
    AWAITING_INSPECTION: frozenset({"pending", "on_site", "present"}),
    ACCEPTED: frozenset({"on_hand", "on_site", "present", "passed", "decided"}),
    IN_USE: frozenset({"on_hand", "on_site", "present", "passed", "drawn"}),
    QUARANTINE: frozenset({"held", "on_site", "present"}),
    # Rejected: decided, still here until it ships back (RETURNED) or is scrapped.
    REJECTED: frozenset({"gone", "present", "decided"}),
    CONSUMED: frozenset({"gone", "passed", "drawn"}),
    SCRAPPED: frozenset({"gone"}),
    RETURNED: frozenset({"gone"}),
    CANCELLED: frozenset({"gone", "never_here"}),
    SHIPPED: frozenset({"gone", "passed"}),
}


def having(prop: str) -> frozenset:
    return frozenset(s for s, props in STATUS_PROPERTIES.items() if prop in props)


ON_HAND = having("on_hand")
PENDING_DECISION = having("pending")
GONE = having("gone")
ON_SITE = having("on_site")
PRESENT = having("present")
NEVER_HERE = having("never_here")
DRAWN = having("drawn")
PASSED = having("passed")
RECEIVING_OUTCOMES = having("decided")

# Named derivations — genuinely different questions, said once.
# Not incoming supply: on hand already (counted there, so the two stay disjoint), gone,
# or held (it may never clear).
NOT_INCOMING = ON_HAND | GONE | having("held")
# In the building with units that may be given an identity, so counted in the core
# bank: waiting on receiving, or accepted. Not held or rejected (going back).
BANKABLE = PENDING_DECISION | ON_HAND
# Accepted stock, or used up from it: a piece split off it for a shipment may rejoin it.
STOCK_OR_USED_UP = ON_HAND | {CONSUMED}
# Rejected: decided so, and still here or already sent back.
REJECTED_OR_RETURNED = frozenset({REJECTED, RETURNED})
# Where a rejected lot ends up — rejected, sent back, or scrapped. By status alone: a
# scrapped lot may have been accepted stock first (the receiving outcome tells them apart).
REJECTION_ENDS = REJECTED_OR_RETURNED | {SCRAPPED}
# What may sit in a held-only location: under a hold, or rejected and waiting to go back.
HELD_PLACE = having("held") | {REJECTED}
