"""What each part status MEANS — one table, read by every service that asks a status
question (shop-floor round 3, batch 37, 2026-12-15).

Hand-kept lists of statuses drifted: three of one round's bugs were INSTALLED missing from
a list someone had to remember to update (ended, not holdable, delivered). Each status is
listed here once with its properties; the sets the services read are derived from the
table. A new status is added here and every question answers for it. A list that is
genuinely different is a named derivation below, with why.

Codes as plain strings: PartsStatus is a TextChoices (a str), so membership tests and
`part_status__in=` filters take these as they are, and this module needs no import from
the model module that defines PartsStatus (it imports this one).

Properties:
    ended        the unit's part in its work order is over (a route can end at any of
                 these) — what a work order's completion and a short-close read. A core's
                 part is judged by its reman stage instead (core_part.ENDED_STAGES).
    left         it has LEFT the work: gone to the customer, sent back unrepaired,
                 scrapped, cancelled, taken apart, fitted into another unit. Nothing moves
                 it, splits it or sends it to rework in place.
    delivered    built output: what an order delivered, and what a cancel leaves alone.
    progress     DONE on an order's progress: delivered, or a harvested core (DISMANTLED
                 — done, but not output; "units produced" must not count it).
    stock        on a shelf as finished stock.
    at_customer  shipped, or returned to the customer unrepaired.
    schedulable  the solver plans it.
    holdable     a person may put it on hold.
    scrappable   there is something here to scrap.
    held         sits under a hold — what may go in a held-only location.
    preserved    a hold state a step transition must not heal (the disposition cascade
                 and rework routing set these; advance_part_step keeps them).
    discarded    scrapped or cancelled: no longer a unit at all.
    unmovable    gone, or not ours to place (a location move refuses it).
    no_fail_hold a failed inspection doesn't quarantine it: it has left, or is finished
                 and leaves on its own decision (stock and awaiting-pickup ARE held).
"""
from __future__ import annotations

PENDING, IN_PROGRESS, AT_OUTSIDE_PROCESS = "PENDING", "IN_PROGRESS", "AT_OUTSIDE_PROCESS"
AWAITING_QA, READY_FOR_NEXT_STEP, COMPLETED = "AWAITING_QA", "READY_FOR_NEXT_STEP", "COMPLETED"
QUARANTINED, REWORK_NEEDED, REWORK_IN_PROGRESS = "QUARANTINED", "REWORK_NEEDED", "REWORK_IN_PROGRESS"
ON_HOLD, SCRAPPED, CANCELLED, SHIPPED = "ON_HOLD", "SCRAPPED", "CANCELLED", "SHIPPED"
IN_STOCK, AWAITING_PICKUP, CORE_BANKED = "IN_STOCK", "AWAITING_PICKUP", "CORE_BANKED"
RMA_CLOSED, DISMANTLED, INSTALLED = "RMA_CLOSED", "DISMANTLED", "INSTALLED"

_WORKING = {"schedulable", "holdable", "scrappable"}

STATUS_PROPERTIES: dict[str, frozenset] = {
    PENDING: frozenset(_WORKING),
    IN_PROGRESS: frozenset(_WORKING),
    # Out at a vendor: still scheduled for its return; not ours to hold or place.
    AT_OUTSIDE_PROCESS: frozenset({"schedulable", "scrappable", "unmovable"}),
    AWAITING_QA: frozenset(_WORKING),
    READY_FOR_NEXT_STEP: frozenset(_WORKING),
    COMPLETED: frozenset({"ended", "delivered", "progress", "scrappable", "no_fail_hold"}),
    QUARANTINED: frozenset({"held", "preserved", "scrappable"}),
    REWORK_NEEDED: frozenset(_WORKING | {"held", "preserved"}),
    REWORK_IN_PROGRESS: frozenset(_WORKING | {"preserved"}),
    ON_HOLD: frozenset({"held", "scrappable"}),
    SCRAPPED: frozenset({"ended", "left", "discarded", "unmovable", "no_fail_hold"}),
    CANCELLED: frozenset({"ended", "left", "discarded", "unmovable", "no_fail_hold"}),
    SHIPPED: frozenset({"ended", "left", "delivered", "progress", "at_customer", "unmovable",
                        "no_fail_hold"}),
    IN_STOCK: frozenset({"ended", "delivered", "progress", "stock", "holdable", "scrappable"}),
    AWAITING_PICKUP: frozenset({"ended", "delivered", "progress", "stock", "holdable",
                                "scrappable"}),
    # Banked as a core: a route can end there, and short-close counts it as delivered.
    CORE_BANKED: frozenset({"ended", "delivered", "progress", "scrappable"}),
    RMA_CLOSED: frozenset({"ended", "left", "at_customer", "no_fail_hold"}),
    DISMANTLED: frozenset({"ended", "left", "progress", "unmovable", "no_fail_hold"}),
    # Fitted into another unit (an AssemblyUsage holds it): it moves with that unit and is
    # scrapped by removing it there first; built output of its own order (12/15 ruling).
    INSTALLED: frozenset({"ended", "left", "delivered", "progress", "unmovable", "no_fail_hold"}),
}


def having(prop: str) -> frozenset:
    """The statuses with `prop`."""
    return frozenset(s for s, props in STATUS_PROPERTIES.items() if prop in props)


def lacking(prop: str) -> frozenset:
    """The statuses without `prop`."""
    return frozenset(STATUS_PROPERTIES) - having(prop)


ENDED = having("ended")
TERMINAL = ENDED                       # one meaning: the unit's part in the work is over
LEFT_THE_WORK = having("left")
DELIVERED = having("delivered")
PROGRESS_DONE = having("progress")
IN_STOCK_STATUSES = having("stock")
AT_THE_CUSTOMER = having("at_customer")
UNSCHEDULABLE = lacking("schedulable")
NOT_HOLDABLE = lacking("holdable")
NOT_SCRAPPABLE = lacking("scrappable")
HELD = having("held")
PRESERVED_ON_TRANSITION = having("preserved")
DISCARDED = having("discarded")
UNMOVABLE = having("unmovable")
NOT_QUARANTINED_ON_FAIL = having("no_fail_hold")

# Named derivations — genuinely different questions, said once.
# In rework, sent or being done: a step transition keeps it, a rework split reads it.
IN_REWORK = frozenset({REWORK_NEEDED, REWORK_IN_PROGRESS})
# Waiting on a decision: held for one, or not yet started — where a rework decision
# still moves the part (disposition.apply_disposition_to_part).
AWAITING_DECISION = frozenset({QUARANTINED, PENDING})
# At work on our floor: schedulable, and not out at a vendor. A dispatch list's units.
ON_THE_FLOOR = having("schedulable") - {AT_OUTSIDE_PROCESS}
# What a QA view counts as a work order's active units: at work here, or finished — not
# out at a vendor, held, discarded or gone.
QA_ACTIVE = ON_THE_FLOOR | {COMPLETED}
# Held for a decision, not in rework: a quality hold or a person's.
UNDER_A_HOLD = HELD - IN_REWORK
# A work order's "completed" count: what it delivered, and a customer's return closed out.
COUNTS_COMPLETED = DELIVERED | AT_THE_CUSTOMER
# At a step and not yet past its work: whom a sampling change re-evaluates.
AT_STEP_NOT_DONE = frozenset({PENDING, IN_PROGRESS})
# Back at work on a customer's return (the return is open): working, held for QA, or
# finished but here. ON_HOLD isn't a change of end.
RETURN_AT_WORK = having("schedulable") | {QUARANTINED, COMPLETED}
# Batch 59 (2026-12-17): derivations that were composed by hand in their readers.
# The order book's "in work": started and not ended (pending is "not started").
IN_WORK = frozenset(STATUS_PROPERTIES) - ENDED - {PENDING}
# The order book's "done": built and still here — delivered, not yet at the customer.
BUILT_HERE = DELIVERED - AT_THE_CUSTOMER
# Not finished, yet nothing can schedule it until someone decides: counted open, so an
# order can never read "on track" over it (order book).
STALLED = UNSCHEDULABLE - ENDED
# Takes a unit out of work: its open visit ends with it (part_status.ends_visit).
ENDS_A_VISIT = DISCARDED | IN_STOCK_STATUSES
# Waiting on a decision someone else owns, or in rework: never offered for shipping.
NOT_SHIPPABLE = HELD | IN_REWORK
# Finished here, before it ships: what undoing a shipment may put a unit back to.
FINISHED_HERE = IN_STOCK_STATUSES | {COMPLETED}
# Held or ended: not a first piece at its step (a scrapped part left there isn't one).
HELD_OR_ENDED = UNDER_A_HOLD | ENDED
# A quality gate leaves these alone: under a hold already, or a failure doesn't hold it.
NOT_GATE_HELD = NOT_QUARANTINED_ON_FAIL | UNDER_A_HOLD
# Changes the schedulable set: the unit left the flow, or is held out of it (re-solve).
DISRUPTS_SCHEDULE = DISCARDED | UNDER_A_HOLD
# A customer's unit that won't go back to them as itself: scrapped or cancelled, or
# dismantled for parts (Parts.wont_ship_back_q adds an exchange core rebuilt to stock).
WONT_SHIP_BACK = DISCARDED | {DISMANTLED}
# Built output placed elsewhere, never shipped as itself: fitted into another unit, or
# banked as a core. It isn't owed to the customer as a shipment.
PLACED_ELSEWHERE = frozenset({INSTALLED, CORE_BANKED})
# Dispatch has nothing to fill on these: held, in rework, or ended.
NOTHING_TO_FILL = NOT_SHIPPABLE | ENDED
