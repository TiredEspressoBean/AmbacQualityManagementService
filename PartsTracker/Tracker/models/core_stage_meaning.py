"""What each reman core stage MEANS — one table, read by every service that asks a stage
question (batch 60, 2026-12-17; part, work-order, order and lot statuses have theirs).

The stage sets lived in four service modules (core, core_part, demand, recovery) and as
hand tuples in nine more places, several of them the same question spelled again ("not
opened yet" three times, "rebuilt" three). Each stage is listed once with its properties
and the sets are derived. A core's PART status follows its stage (core_part.sync).

Codes as plain strings; no import from the model module.

Properties:
    unopened      not torn down yet: nothing recovered, the components still inside it.
    mid_work      inside a teardown or a rebuild — a step may be rolled back within it.
    planned       findings in, a rebuild under way or waiting on the customer's answer:
                  it has a scope, demand plans its parts, the scheduler plans it alone.
    built         rebuilt: finished work. Scrapped only through a nonconformance.
    returning     a customer's own unit, finished one way or the other, going back.
    answerable    the customer's over-and-above answer on it may still be corrected.
    unrepaired    going (or gone) back without the repair.
    ended         its part in its work order is over (the completion cascade reads this
                  in place of the part status). REBUILT / DECLINED end the work though
                  the unit is still here; DISASSEMBLED / AWAITING_AUTHORISATION don't.
    left          left the building; comes back only on an RMA.
    gone          left, or consumed (harvested, scrapped): nothing left to scrap.
    reopenable    may be reopened (a scrap or a return found to be wrong).
"""
from __future__ import annotations

RECEIVED, IN_DISASSEMBLY, DISASSEMBLED = "RECEIVED", "IN_DISASSEMBLY", "DISASSEMBLED"
IN_REBUILD, AWAITING_AUTHORISATION = "IN_REBUILD", "AWAITING_AUTHORISATION"
REBUILT, REBUILT_TO_STOCK, DECLINED = "REBUILT", "REBUILT_TO_STOCK", "DECLINED"
SHIPPED, RETURNED, RETURNED_UNREPAIRED = "SHIPPED", "RETURNED", "RETURNED_UNREPAIRED"
HARVESTED, SCRAPPED = "HARVESTED", "SCRAPPED"

STAGE_PROPERTIES: dict[str, frozenset] = {
    RECEIVED: frozenset({"unopened"}),
    IN_DISASSEMBLY: frozenset({"unopened", "mid_work"}),
    DISASSEMBLED: frozenset(),
    IN_REBUILD: frozenset({"planned", "mid_work", "answerable"}),
    AWAITING_AUTHORISATION: frozenset({"planned"}),
    REBUILT: frozenset({"built", "returning", "ended"}),
    REBUILT_TO_STOCK: frozenset({"built", "ended"}),
    DECLINED: frozenset({"returning", "answerable", "unrepaired", "ended"}),
    SHIPPED: frozenset({"ended", "left", "gone"}),
    RETURNED: frozenset({"ended", "left", "gone", "reopenable"}),
    RETURNED_UNREPAIRED: frozenset({"unrepaired", "ended", "left", "gone"}),
    HARVESTED: frozenset({"ended", "gone"}),
    SCRAPPED: frozenset({"ended", "gone", "reopenable"}),
}


def having(prop: str) -> frozenset:
    return frozenset(s for s, props in STAGE_PROPERTIES.items() if prop in props)


UNOPENED = having("unopened")
MID_WORK = having("mid_work")
PLANNED = having("planned")
BUILT = having("built")
RETURNING = having("returning")
ANSWERABLE = having("answerable")
UNREPAIRED = having("unrepaired")
ENDED = having("ended")
LEFT = having("left")
GONE = having("gone")
REOPENABLE = having("reopenable")
# Done with as its order's unit: gone, or rebuilt to stock (stock now — the order it came
# in on is owed nothing more for it). An order whose cores are all here is finished with
# them (work_order.recheck_order).
DONE_FOR_ITS_ORDER = GONE | frozenset({REBUILT_TO_STOCK})
