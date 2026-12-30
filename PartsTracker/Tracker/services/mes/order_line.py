"""Turning customer demand into work.

`Orders` records the customer engagement; an `OrderLine` records what they actually
asked for. This module is the step between a line and a job — the one that did not
exist, which is why an order could be attached to work after the fact but could never
produce it.

Planning is deliberately explicit rather than automatic. Creating a line is a sales
act; releasing work against it commits capacity and material, and in a shop where
release is `MANUAL`-gated it would be strange for demand entry to quietly bypass the
gate that exists one step later.
"""
from __future__ import annotations

from django.db import transaction

from Tracker.models import OrderLineStatus, WorkOrder


class CannotPlan(ValueError):
    """The line can't become work, with the reason a planner needs to act on."""


def line_for_new_work_order(order, process):
    """The order line a work order being CREATED for `order` is for, when it names the
    order but no line (user ruling 2026-11-19, audit B).

    A job on an order with an open new-build line of its product is that line's work.
    Left unattached, the line still read its quantity as unplanned while the job loaded
    and bought the same units again. So: exactly one such line → that line; none →
    None (nothing to attach — a legacy order, or a job for something not on a line);
    several → CannotPlan, naming them, since only a person knows which it's for. Lines
    with units still unplanned are the candidates; a fully planned line only counts when
    every line is.

    Creation only: a job already on file is never re-attached, and a line added to the
    order later is new demand ("lines are additive"). Remanufacture is left alone — its
    cores carry their order themselves (OrderLine.planned_quantity)."""
    from Tracker.models import OrderLine
    if order is None or process is None or process.part_type_id is None:
        return None
    if process.is_disassembly or process.is_remanufactured:
        return None
    lines = list(OrderLine.objects.filter(  # tenant-safe: scoped by the order FK
        order=order, part_type_id=process.part_type_id, fulfilment='NEW_BUILD',
        status=OrderLineStatus.OPEN, archived=False).order_by('line_number'))
    if not lines:
        return None
    # A line with nothing left to plan isn't what a new job is for; when every line is
    # fully planned, the job is still the order's work, so it attaches (and shows as
    # over-planning) rather than loading on its own.
    lines = [ln for ln in lines if ln.remaining_quantity > 0] or lines
    if len(lines) > 1:
        numbers = ", ".join(str(ln.line_number) for ln in lines)
        raise CannotPlan(
            f"Order {order.order_number or order.name} has {len(lines)} open lines of "
            f"{process.part_type.name} (lines {numbers}) — say which line this job is for.")
    return lines[0]


def plan_order_line(line, *, user=None, quantity: int | None = None,
                    priority: int | None = None) -> WorkOrder:
    """Create a work order covering `quantity` of `line` (default: all that remains).

    Pegs the job to BOTH the line and its order. `related_order` is what
    `cascade_order_status` reads and what every existing surface filters on, so a job
    planned from a line has to be visible to those as well — setting only the line
    would make order-level completion silently stop working for exactly the orders
    that used the new path.

    Refuses rather than guesses. A part type with no approved routing, or with several
    and none designated, is a decision for whoever owns the routing — releasing against
    the wrong one produces a correct-looking job that builds the wrong thing.
    """
    from Tracker.services.mes.bom_explosion import build_process
    from Tracker.services.mes.work_order import plan_work_order

    if line.status == OrderLineStatus.CANCELLED:
        raise CannotPlan("This line is cancelled.")
    # The one rule plan_work_order applies, asked first so the line says why.
    from Tracker.services.mes.work_order import order_work_refusal
    if (why := order_work_refusal(line.order)):
        raise CannotPlan(why)

    remaining = line.remaining_quantity
    if remaining <= 0:
        raise CannotPlan(
            f"Line {line.line_number} is fully planned "
            f"({line.planned_quantity} of {line.quantity} on work orders).")

    qty = remaining if quantity is None else int(quantity)
    if qty <= 0:
        raise CannotPlan("Quantity must be greater than zero.")
    if qty > remaining:
        raise CannotPlan(
            f"Only {remaining} of {line.quantity} are still unplanned; asked for {qty}.")

    # The routing for the line's purpose: new build, or remanufacture for a repair or
    # exchange line (bom_explosion.build_process, the one home).
    process, reason = build_process(line.part_type, reman=line.is_reman)
    if process is None:
        raise CannotPlan(f"Can't plan {line.part_type}: {reason}.")

    with transaction.atomic():
        wo = plan_work_order(
            tenant=line.tenant,
            process=process,
            quantity=qty,
            user=user,
            priority=priority,
            # The line's date is the promise. Carrying it onto the job is what lets the
            # scheduler back-schedule against what the customer was told, rather than
            # against a date somebody retyped.
            expected_completion=line.due_date,
            # Both pegs, for the reason in the docstring — at creation, so its units are
            # the order's from birth (Parts.order) and its save runs as any WO's does.
            related_order=line.order, order_line=line,
        )
    return wo


def line_changed(line, *, added: bool = False) -> None:
    """A line was added, changed (its quantity lowered to accept a short, say), cancelled
    or removed: its order reads its status again — reopened by new demand, completed by
    a short accepted — and the plan is out of date. A line `added` is new demand: it
    reopens even an order someone completed by hand."""
    from Tracker.models import Orders
    from Tracker.services.mes.work_order import recheck_order
    from Tracker.services.scheduling.staleness import mark_active_schedule_stale
    recheck_order(Orders.objects.filter(pk=line.order_id).first(), new_demand=added)  # tenant-safe: .objects auto-scopes
    mark_active_schedule_stale(line.tenant_id)


def wo_covers(wo) -> int:
    """The good units of its order line a work order covers — the one home planned
    quantity, the order book and short-close read (user ruling 12/30):

    - open: its good target (WorkOrder.good_target, 0 meaning 0);
    - short-closed: its target less the units its closer gave back to the line;
    - ended any other way: only the good units it delivered — a job that ended short
      leaves its shortfall owed, read as remaining until planned or accepted;
    - cancelled or deleted: nothing."""
    from Tracker.models import Parts, WorkOrderStatus
    from Tracker.models.mes_lite import PROGRESS_DONE_STATUSES
    if wo.archived or wo.workorder_status == WorkOrderStatus.CANCELLED:
        return 0
    target = wo.good_target
    if wo.workorder_status == WorkOrderStatus.COMPLETED and not wo.short_closed:
        delivered = Parts.objects.live().filter(work_order=wo, part_status__in=PROGRESS_DONE_STATUSES).count()
        return min(target, delivered)
    return max(0, target - (wo.short_close_returned_quantity or 0))


def short_closed_shortfall(line) -> int:
    """Units on this line's short-closed work orders that were never built and were
    not given back to the line — planned, and not coming. Units given back show in the
    remaining quantity instead.
    """
    from Tracker.models import Parts
    from Tracker.models.mes_lite import PROGRESS_DONE_STATUSES
    short = 0
    # tenant-safe: reverse FK from an in-tenant OrderLine row.
    for wo in line.work_orders.filter(short_closed=True):
        built = Parts.objects.live().filter(work_order=wo, part_status__in=PROGRESS_DONE_STATUSES).count()
        # Against the GOOD units it owed, not the units it started: a yield gross-up or
        # make-up units aren't the customer's (shop-floor hunt 2026-12-08, E).
        short += max(0, wo.good_target - built - wo.short_close_returned_quantity)
    return short


def fulfilment_warning(line) -> str | None:
    """Where the customer's cores received for this line's order and part type — or a job
    planned on the line — disagree with the line's fulfilment, say so, or None. A
    consistency check, not the rule: the line's own setting decides whether it uses up
    new-build forecast (2026-11-03), and a new build on a repair line is legitimate (a
    core beyond repair, replaced) — it's shown, not refused."""
    from django.db.models import Q
    from Tracker.models import Core, WorkOrderStatus
    label = dict(type(line)._meta.get_field('fulfilment').choices)
    # A job on the line whose routing is the other kind: a new build on a repair or
    # exchange line, or a remanufacture on a new-build line.
    # tenant-safe: reverse FK from an in-tenant OrderLine row.
    other = (line.work_orders.filter(archived=False, process__isnull=False)
             .exclude(workorder_status=WorkOrderStatus.CANCELLED)
             .exclude(process__is_remanufactured=line.is_reman)
             .values_list('ERP_id', flat=True)[:3])
    if other:
        kind = "remanufacture" if not line.is_reman else "new build"
        return (f"{', '.join(other)} on this {label[line.fulfilment].split(' —')[0]} line "
                f"{'is a' if len(other) == 1 else 'are'} {kind}. If that's intended (a unit "
                f"replaced rather than repaired, say), leave it; otherwise change the line's fulfilment.")
    # Received for it — still so once rebuilt to stock and off the order (received_for_order).
    modes = set(Core.objects.filter(  # tenant-safe: rows keyed to one in-tenant order
        Q(part__order_id=line.order_id) | Q(received_for_order_id=line.order_id),
        part__part_type_id=line.part_type_id, part__archived=False).values_list('fulfilment_mode', flat=True))
    modes.discard(None)
    if not modes:
        return None
    if line.fulfilment == 'NEW_BUILD':
        return ("Cores for this order have been received ("
                + ", ".join(sorted(label.get(m, m).split(' —')[0] for m in modes))
                + "), but this line is a new build. If it's remanufacture, change its fulfilment.")
    if line.fulfilment not in modes:
        return (f"This line is {label[line.fulfilment].split(' —')[0]}, but the cores "
                "received for it are " + ", ".join(sorted(label.get(m, m).split(' —')[0] for m in modes)) + ".")
    return None
