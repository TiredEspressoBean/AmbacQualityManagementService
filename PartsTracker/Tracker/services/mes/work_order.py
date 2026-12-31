"""
WorkOrder aggregate services.

Functions:
- `create_parts_batch` — idempotent bulk part creation with sampling eval.
- `cascade_order_status` — auto-complete parent Order when all WOs are done.
- `cascade_schedule_slots` — mark ScheduleSlots completed when WO completes.
- `apply_calibration_result_to_equipment` — update equipment status from a
  CalibrationRecord result (lives here because Equipments is an MES model).
"""
from __future__ import annotations

import logging
from dataclasses import dataclass
from uuid import UUID

from django.db import transaction
from django.db.models import F, Value
from django.db.models.functions import Greatest
from django.utils import timezone

from django.db import IntegrityError

from Tracker.services.core.ids import by_id
from Tracker.models import part_status_meaning as status_meaning
from Tracker.models import order_status_meaning

from Tracker.models import (
    Parts, PartsStatus, WorkOrder, WorkOrderHold, WorkOrderHoldReason,
    WorkOrderSplitReason, WorkOrderStatus, OrdersStatus, ScheduleSlot,
)

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class BulkResult:
    id: UUID
    ok: bool
    error: str | None = None

    def to_dict(self) -> dict:
        d = {"id": str(self.id), "ok": self.ok}
        if self.error is not None:
            d["error"] = self.error
        return d


def next_serial(tenant_id, prefix: str) -> int:
    """The next free number after `prefix` across the tenant — archived units and units
    since moved to other orders included, so a serial is never reused (user ruling
    2026-12-08). Add parts, a quantity increase and make-up all number from here."""
    import re
    numbers = [int(m.group(1)) for erp in Parts.unscoped.filter(  # tenant-safe: explicit tenant filter  # live-ok: archived serials are taken
                   tenant_id=tenant_id, ERP_id__startswith=prefix).values_list('ERP_id', flat=True)
               if (m := re.fullmatch(re.escape(prefix) + r"(\d+)", erp))]
    return max(numbers, default=0) + 1


def create_parts_batch(
    work_order: WorkOrder,
    part_type,
    step,
    quantity: int | None = None,
    erp_id_start: int = 1,
    part_status: str = PartsStatus.PENDING,
) -> list:
    """Create parts for this work order idempotently and evaluate sampling.

    ERP_id pattern: `{work_order.ERP_id}-{part_type.ID_prefix}{seq:04d}`,
    where `seq` starts at `erp_id_start` and runs for `quantity` items.
    Running the service twice with overlapping ranges won't duplicate
    parts — ERP_ids already on this order are skipped (and count); one held by
    any other part in the tenant is skipped and the numbering carries on.

    Returns the full set of parts for (work_order, part_type, step) —
    existing + newly created.
    """
    quantity = quantity or work_order.quantity

    # Serials are unique by intent (user ruling 2026-12-08) — across the tenant, not just
    # this order: a unit split onto another order keeps its serial, and Add Parts
    # here recreated it (shop-floor round 2). One already on THIS order counts as there
    # (re-running is idempotent); one held anywhere else is skipped and the numbering
    # carries on, so the count asked for is still made.
    prefix = f"{work_order.ERP_id}-{part_type.ID_prefix or 'P'}"
    held = dict(Parts.unscoped.filter(  # tenant-safe: explicit tenant filter
        tenant_id=work_order.tenant_id, ERP_id__startswith=prefix)
        .values_list('ERP_id', 'work_order_id'))

    parts_to_create = []
    seq, made = erp_id_start, 0
    while made < quantity:
        erp_id = f"{prefix}{seq:04d}"
        seq += 1
        owner = held.get(erp_id, False)
        if owner is not False:
            if owner == work_order.pk:
                made += 1    # already here
            continue         # elsewhere: skipped, the next number taken instead
        made += 1
        parts_to_create.append(Parts(
            tenant=work_order.tenant,
            work_order=work_order,
            # The order page, its line items and the Tracker's progress read the
            # parts through Parts.order; left empty, a real order showed none.
            order_id=work_order.related_order_id,
            part_type=part_type,
            step=step,
            ERP_id=erp_id,
            part_status=part_status,
        ))

    if parts_to_create:
        Parts.objects.bulk_create(parts_to_create)

    fresh_parts = list(
        Parts.objects.live().filter(work_order=work_order, part_type=part_type, step=step)
        .order_by('id')
    )

    # Delegate sampling eval to the work_order's existing helper — it's
    # also called from `_initialize_sampling`, so keeping it on the model
    # avoids a second copy of the bulk-update loop.
    work_order._bulk_evaluate_sampling(fresh_parts)

    return fresh_parts


def parts_follow_order(work_order, old_order_id) -> int:
    """After `work_order` moved from order `old_order_id` to its current one, carry
    its parts across: those on the old order, or on none. A part someone put on a
    different order on purpose stays there. Returns how many moved."""
    from django.db.models import Q
    if work_order.related_order_id == old_order_id:
        return 0
    # live-ok: every unit follows its order, deleted ones too (their record stays true).
    return (Parts.objects.filter(work_order=work_order)
            .filter(Q(order_id=old_order_id) | Q(order__isnull=True))
            .update(order_id=work_order.related_order_id))


def job_changed_order(work_order, old_order_id) -> None:
    """`work_order` was moved from order `old_order_id` to its current one (or made, or
    deleted, with `old_order_id` its order then): its units follow it, both orders read
    their status again, and the plan is out of date — demand moved. The order it's now
    on has new work: new demand, which reopens even an order completed by hand."""
    if work_order.related_order_id == old_order_id and not work_order.archived:
        recheck_order(work_order.related_order)
        return
    parts_follow_order(work_order, old_order_id)
    from Tracker.models import Orders
    from Tracker.services.scheduling.staleness import mark_active_schedule_stale
    for order_id in {old_order_id, work_order.related_order_id} - {None}:
        recheck_order(Orders.objects.filter(pk=order_id).first(),  # tenant-safe: .objects auto-scopes
                      new_demand=(order_id == work_order.related_order_id and not work_order.archived))
    mark_active_schedule_stale(work_order.tenant_id)


def start_refusal(work_order) -> str | None:
    """Why work can't start on `work_order` now, naming the hold or how it ended, or
    None if it can. A held order waits for its hold to clear; an ended one takes no
    more work; under manual release, an unreleased one waits for the planner."""
    if work_order is None:
        return None
    status_ = work_order.workorder_status
    if status_ == WorkOrderStatus.ON_HOLD:
        hold = WorkOrderHold.objects.open().filter(work_order=work_order).first()
        why = ''
        if hold is not None:
            why = f" ({hold.get_reason_display()}" + (f": {hold.notes}" if hold.notes else '') + ")"
        return f"{work_order.ERP_id} is on hold{why} — clear the hold before starting work."
    if status_ == WorkOrderStatus.CANCELLED:
        return f"{work_order.ERP_id} was cancelled — it takes no more work."
    if status_ == WorkOrderStatus.COMPLETED:
        if work_order.short_closed:
            return (f"{work_order.ERP_id} was short-closed ({work_order.short_close_reason}) "
                    f"— it takes no more work.")
        return f"{work_order.ERP_id} is completed — it takes no more work."
    # Under manual release the planner authorises each job before the floor takes it
    # (N8, ruling 12/30) — no override on the floor.
    from Tracker.services.mes.release import awaiting_release
    if awaiting_release(work_order):
        return f"{work_order.ERP_id} isn't released yet — ask the planner to release it."
    return None


def new_work_refusal(process) -> str | None:
    """Why new work can't be put on `process`, or None if it can (Processes.get_available
    is the same rule as a query)."""
    if process is None:
        return None
    if process.status != 'APPROVED':
        return (f"Process '{process.name}' is {process.get_status_display().upper()}, not "
                f"approved — approve it before releasing work against it.")
    if process.archived:
        return f"Process '{process.name}' v{process.version} has been superseded — use the version in force."
    if getattr(process, 'is_temporary', False):
        return ("That version is a temporary change, which applies only to the work orders "
                "its change order named. Use the current version.")
    return None


def order_work_refusal(order) -> str | None:
    """Why no work can be made for `order`, or None — every path that plans or makes a job
    for an order asks it: an RFI is a deal not yet won (the outlook plans it as tentative
    demand; committing units, capacity and material waits until it's firm, 2026-11-02),
    and a cancelled order is closed (reopen it first)."""
    if order is None:
        return None
    if order.order_status == OrdersStatus.RFI:
        return (f"{order.name} is still an RFI — no work can be made for it until the order "
                f"moves past RFI.")
    if order.order_status == OrdersStatus.CANCELLED:
        return f"{order.name} is cancelled — reopen it before planning work for it."
    return None


def plan_work_order(
    *,
    tenant,
    process,
    quantity: int,
    user=None,
    erp_id: str | None = None,
    priority: int | None = None,
    expected_start=None,
    expected_completion=None,
    auto_explode: bool = True,
    apply_yield: bool = False,
    related_order=None,
    order_line=None,
) -> WorkOrder:
    """Create a new work order for `process` and spawn its `quantity` parts at the
    process's first step — the scheduler's "add work" entry point.

    `related_order` / `order_line`: the demand it's for, set at creation so its units are
    the order's from birth (Parts.order) — the one home for that; a Completed order it's
    planned onto is reopened.

    The WO is created PENDING (schedulable but not started) so a Solve picks it up
    immediately (the solver excludes only COMPLETED / CANCELLED / ON_HOLD). ERP_id is
    auto-generated from the process name when not supplied. Atomic: WO + parts commit
    together. Returns the created WorkOrder.

    When `auto_explode` (the default), the WO's released ASSEMBLY BOM is exploded into
    pegged in-house component WOs in the same transaction (see
    `services.mes.bom_explosion`); the resulting summary is attached as
    `wo.explosion_summary`. The explosion sets `auto_explode=False` on the child WOs it
    creates — it owns the multi-level recursion itself.
    """
    from Tracker.models import ProcessStep

    if quantity <= 0:
        raise ValueError("quantity must be > 0")
    # Every way work is made for an order passes here: the order panel, the form, import.
    if (why := order_work_refusal(related_order)):
        raise ValueError(why)
    # Only build to an approved routing. A DRAFT process is one somebody is still
    # editing — its steps can change under a job that is already running, and releasing
    # production against an uncontrolled process is exactly what AS9100 §8.5.1 forbids.
    # `bom_explosion._build_process` already holds child components to this standard;
    # the top-level process had no such check, so the stricter rule applied to the
    # components of a job but not to the job itself.
    refusal = new_work_refusal(process)
    if refusal:
        raise ValueError(refusal)
    part_type = process.part_type
    if part_type is None:
        raise ValueError("process has no part type")

    # Yield gross-up: when apply_yield, `quantity` is the number of GOOD parts wanted; start
    # more so the route still finishes that many given expected scrap (release-11-to-ship-10).
    good_quantity = quantity
    yield_summary = None
    if apply_yield:
        from Tracker.services.mes.yield_planning import start_quantity_for_good
        started = start_quantity_for_good(process, quantity)
        if started != quantity:
            yield_summary = {'target_good': good_quantity, 'started': started}
        quantity = started
    first_ps = process.get_entry_process_step()   # the route's start (entry point first)
    if first_ps is None:
        raise ValueError("process has no steps to schedule")

    if not erp_id:
        slug = ''.join(ch for ch in (process.name or 'WO') if ch.isalnum())[:6].upper() or 'WO'
        base = f"WO-{slug}"
        n = WorkOrder.objects.filter(ERP_id__startswith=base).count() + 1
        # Not one already taken (a hand-typed id inside the run), as a split's id is checked.
        while WorkOrder.unscoped.filter(tenant=tenant, ERP_id=f"{base}-{n:03d}").exists():  # tenant-safe: explicit tenant filter
            n += 1
        erp_id = f"{base}-{n:03d}"

    fields = dict(
        tenant=tenant,
        ERP_id=erp_id,
        process=process,
        quantity=quantity,
        target_good_quantity=good_quantity,  # ordered good count; drives make-up planning
        workorder_status=WorkOrderStatus.PENDING,
        expected_start=expected_start,
        expected_completion=expected_completion,
        related_order=related_order,
        order_line=order_line,
    )
    if priority is not None:
        fields['priority'] = priority

    with transaction.atomic():
        # tenant-safe: `fields` sets tenant=tenant explicitly above.
        wo = WorkOrder.objects.create(**fields)
        reopen_order(related_order)   # new work on a Completed order: it's open again
        bulk_add_parts_to_workorder(wo, part_type, first_ps.step, quantity)
        summary = None
        if auto_explode:
            from Tracker.services.mes.bom_explosion import explode_work_order
            summary = explode_work_order(wo, user=user, create=True).as_summary()
    wo.explosion_summary = summary
    wo.yield_summary = yield_summary  # {'target_good', 'started'} when yield grossed up, else None
    logger.info("Planned work order %s (%s parts on %s) by user=%s",
                wo.ERP_id, quantity, process.name, getattr(user, 'id', None))
    return wo


def reduce_work_order_quantity(work_order: WorkOrder, new_quantity: int, user=None) -> int:
    """Shrink a work order to `new_quantity` by CANCELLING its excess *unstarted* parts
    (PENDING, with no StepExecution) — never worked/terminal ones. The mirror of
    `bulk_add_parts_to_workorder`. Cancelled parts drop out of scheduling (a terminal
    status). Returns the number of parts cancelled. Raises ValueError if the reduction
    can't be met from unstarted parts.
    """
    if new_quantity < 0:
        raise ValueError("quantity must be >= 0")
    live = Parts.objects.live().filter(work_order=work_order).exclude(
        part_status__in=status_meaning.DISCARDED)
    # Against parts started — the quantity, scrapped units included (ruling 10/29) —
    # as the dialog shows it: against live units, lowering could even add one.
    current = work_order.quantity or 0
    if new_quantity >= current:
        raise ValueError("new quantity is not a reduction; use bulk_add_parts to increase")
    to_remove = current - new_quantity

    # Started by the one rule: a refused start's PENDING arrival visit isn't work, and
    # counting it kept a never-worked unit from being cancelled (shop-floor close-out
    # 2026-12-09).
    worked_ids = _started_part_ids(work_order)
    removable = [
        p for p in live.filter(part_status=PartsStatus.PENDING).order_by('-ERP_id')
        if p.id not in worked_ids
    ]
    if len(removable) < to_remove:
        raise ValueError(
            f"Can only remove {len(removable)} unstarted part(s); the rest have been "
            f"worked and can't be cancelled by a quantity change."
        )

    from Tracker.services.mes.part_status import end_unit
    from Tracker.services.reman.core_part import release_from_order_if_core

    with transaction.atomic():
        work_order.quantity = new_quantity
        work_order.save(update_fields=['quantity'])
        for p in removable[:to_remove]:
            # A core is not cancelled — it goes back to the bank (core_part).
            if release_from_order_if_core(p):
                continue
            # The one way a unit leaves the work: recorded, and its order completes if
            # the rest are done — a smaller order never checked (shop-floor hunt
            # 2026-12-08).
            end_unit(p, PartsStatus.CANCELLED, user=user,
                     reason=f"{work_order.ERP_id}'s quantity reduced to {new_quantity}")
    logger.info("Reduced WO %s to qty %s (cancelled %s unstarted parts) by user=%s",
                work_order.ERP_id, new_quantity, to_remove, getattr(user, 'id', None))
    return to_remove


def increase_work_order_quantity(work_order: WorkOrder, new_quantity: int, user=None) -> int:
    """Grow a work order to `new_quantity` live units by starting new ones at its
    process's first step — the mirror of reduce_work_order_quantity. Returns how many
    were added.

    New units are numbered after the highest serial on the order, whatever its status:
    numbered from the live count, they took the serials of scrapped or cancelled units,
    which create_parts_batch counts as already made — so none was created and the
    quantity was saved anyway (shop-floor round 3, 11). The quantity saved is what
    exists; one that doesn't add up is refused.

    Raises:
        ValueError: not an increase; no process, part type or first step; or the units
            couldn't all be made.
    """
    if work_order.is_ended:
        raise ValueError(f"{work_order.ERP_id} has ended — reopen it to add units.")
    # Against parts started — the quantity, scrapped units included (ruling 10/29).
    current = work_order.quantity or 0
    if new_quantity <= current:
        raise ValueError("new quantity is not an increase; reduce it instead")
    process = work_order.process
    if process is None or process.part_type_id is None:
        raise ValueError("The work order has no process with a part type to add units of.")
    first = process.get_entry_process_step()   # the route's start (entry point first)
    if first is None:
        raise ValueError("The process has no steps.")
    part_type = process.part_type
    wanted = new_quantity - current
    with transaction.atomic():
        pin_order_quantity(work_order)
        # Numbered after every serial ever made with its prefix (next_serial).
        added = bulk_add_parts_to_workorder(work_order, part_type, first.step, wanted)
        if len(added) != wanted:
            raise ValueError(f"Only {len(added)} of {wanted} new units could be made on "
                             f"{work_order.ERP_id}; its quantity is unchanged.")
        # Parts started is what was asked for — never rewritten as the live count.
        work_order.quantity = new_quantity
        work_order.save(update_fields=['quantity'])
        from Tracker.services.scheduling.staleness import mark_active_schedule_stale
        mark_active_schedule_stale(work_order.tenant_id)   # new demand, as make-up does
    logger.info("Raised WO %s to qty %s (added %s) by user=%s",
                work_order.ERP_id, work_order.quantity, len(added), getattr(user, 'id', None))
    return len(added)


def bulk_add_parts_to_workorder(
    work_order: WorkOrder,
    part_type,
    step,
    quantity: int,
    erp_id_start: int | None = None,
    part_status: str = PartsStatus.PENDING,
    *,
    count_as_started: bool = False,
) -> list:
    """Create N parts on `work_order` and return only the newly-created ones.

    `count_as_started`: raise `WorkOrder.quantity` (parts started) by the parts created
    — for an Add Parts on an existing job. The order quantity (`target_good_quantity`)
    never moves. Planning a new work order leaves it off: it sets the quantity itself.

    Validates that `part_type` matches the WO's process part_type when the
    process is set. Wraps `create_parts_batch` (which is idempotent) and
    diffs the part_ids before/after to return only what was added in this
    call. Atomic via `transaction.atomic` so a failure mid-bulk rolls back
    the whole batch.
    """
    if quantity <= 0:
        raise ValueError("quantity must be > 0")
    if work_order.is_ended:
        # Completed, short-closed or cancelled takes no more parts (as make-up refuses).
        raise ValueError(f"{work_order.ERP_id} has ended — reopen it to add units.")
    if work_order.process and work_order.process.part_type_id != part_type.id:
        raise ValueError(
            "part_type does not match the work order's process part_type"
        )
    if erp_id_start is None:
        # After every serial already made with this prefix: numbered from 1 on an order
        # that had units, every number was "already here" and none was made.
        erp_id_start = next_serial(work_order.tenant_id, f"{work_order.ERP_id}-{part_type.ID_prefix or 'P'}")

    with transaction.atomic():
        # live-ok: a diff of every row before and after, to find the ones just made.
        existing_ids = set(
            Parts.objects.filter(work_order=work_order).values_list('id', flat=True)
        )
        create_parts_batch(
            work_order,
            part_type,
            step,
            quantity=quantity,
            erp_id_start=erp_id_start,
            part_status=part_status,
        )
        new_parts = list(
            # live-ok: the rows this call made (the diff above).
            Parts.objects.filter(work_order=work_order)
            .exclude(id__in=existing_ids)
            .order_by('ERP_id')
        )
        if count_as_started and new_parts:
            pin_order_quantity(work_order)
            # Parts started is at least the parts that exist (cancelled ones never
            # started; scrapped ones did), not the old count plus the new ones: an
            # imported job carries its quantity with no parts yet, and adding its parts
            # read double (2026-11-12, P9).
            started = Parts.objects.live().filter(work_order=work_order).exclude(
                part_status=PartsStatus.CANCELLED).count()
            WorkOrder.objects.filter(pk=work_order.pk).update(  # tenant-safe: pk of a scoped WO
                quantity=Greatest(F('quantity'), Value(started)))
            work_order.refresh_from_db(fields=['quantity', 'target_good_quantity'])
            from Tracker.services.scheduling.staleness import mark_active_schedule_stale
            mark_active_schedule_stale(work_order.tenant_id)   # new demand, as make-up does
    return new_parts


def pin_order_quantity(work_order: WorkOrder) -> None:
    """A legacy WO reads `quantity` (parts started) as its order quantity: pin it as the
    target before parts started moves — but only when there is one. A WO made with no
    units pinned 0, and its line read unplanned (a double-build risk); its target is
    left for the add to set by what it makes."""
    WorkOrder.objects.filter(  # tenant-safe: pk of a scoped WO
        pk=work_order.pk, target_good_quantity__isnull=True, quantity__gt=0,
    ).update(target_good_quantity=F('quantity'))
    work_order.refresh_from_db(fields=['target_good_quantity'])


def mark_started(work_order: WorkOrder) -> bool:
    """A work order is IN_PROGRESS once someone actually starts work on it.

    Nothing used to make this transition. Work ran perfectly well on a PENDING order
    (`try_advance_lot` accepts PENDING and IN_PROGRESS), so a job
    could be half-built and still read "Pending" on every board — and the only thing
    that moved it was a Control Center button mislabelled "Release", which flipped the
    status instead of authorizing the order.

    Status is now the FACT that work began. Authorization is `released_at` and belongs
    to `services/mes/release.py`; the two answer different questions and a planner needs
    both — released-but-not-started is exactly the queue workload control manages.

    Returns True when it moved the order. No-op for anything already past PENDING, so a
    held, cancelled or completed order is never resurrected by someone opening a step.
    Its customer order reads In progress from then on (recheck_order): started work on
    a Pending order showed Pending on every board.
    """
    if work_order is None or work_order.workorder_status != WorkOrderStatus.PENDING:
        return False
    work_order.workorder_status = WorkOrderStatus.IN_PROGRESS
    work_order.save(update_fields=['workorder_status', 'updated_at'])
    recheck_order(work_order.related_order)
    return True


def delete_refusal(work_order: WorkOrder) -> str | None:
    """Why `work_order` can't be deleted, or None (the archive rule: archiving a record
    handles what points at it). Any units at all, finished ones included: live ones stay
    workable while its line offers them again, and finished ones are its record — what
    it built, shipped or scrapped (user ruling 12/30). Cancel or close it instead; only
    a job with no units goes."""
    units = Parts.objects.live().filter(work_order=work_order)
    n = units.count()
    if not n:
        return None
    live = units.exclude(part_status__in=status_meaning.ENDED).count()
    if live:
        return (f"{work_order.ERP_id} has {live} live unit{'s' if live != 1 else ''} — "
                f"cancel it first.")
    return (f"{work_order.ERP_id} has {n} finished unit{'s' if n != 1 else ''} — its record "
            f"stays; it can't be deleted.")


def order_owes(order) -> bool:
    """Whether `order` still owes its customer anything on its open lines: demand not
    yet turned into work (OrderLine.remaining_quantity — a short-close's returned
    shortfall and cancelled units come back as remaining). An order with no lines owes
    what its work orders say; their own ending decides."""
    from Tracker.models import OrderLineStatus
    return any(ln.remaining_quantity > 0 for ln in order.lines.filter(  # tenant-safe: reverse FK from a scoped order
        archived=False, status=OrderLineStatus.OPEN))


def open_order_status(order) -> str:
    """What an open order reads from its work: IN_PROGRESS once any of its work orders —
    running or ended — has started or completed, else PENDING (nothing started). A
    cancelled one did no work; a reopened order's completed jobs did."""
    from django.db.models import Q
    from Tracker.models import StepExecution
    jobs = order.related_orders.live().exclude(workorder_status=WorkOrderStatus.CANCELLED)
    # Work done is a fact: a job In progress or Completed says so itself; for any other (a
    # job held, started or not) its started visits decide — a job put on hold before
    # anyone started it did none.
    started = (jobs.filter(workorder_status__in=order_status_meaning.WO_WORK_BEGAN).exists()
               or StepExecution.objects.filter(part__work_order__in=jobs)  # tenant-safe: keyed to a scoped order's jobs
               .filter(Q(started_at__isnull=False) | Q(status__in=('IN_PROGRESS', 'COMPLETED'))).exists())
    return OrdersStatus.IN_PROGRESS if started else OrdersStatus.PENDING


def recheck_order(order, *, new_demand: bool = False) -> bool:
    """Read `order`'s status from its lines and work — the one place it's decided, called
    from every path that changes its demand or work (user rulings 12/30). Returns whether
    it changed.

    - COMPLETED when its open lines owe nothing (order_owes), no job of its own is open,
      and none of its cores is still being worked or waiting to go — an order with no
      lines also needs one of its jobs completed (a cancelled job fulfils nothing);
    - otherwise open: IN_PROGRESS once any of its jobs started or finished, or any core
      received for it was opened (torn down, rebuilt — its teardown job isn't the
      order's), else PENDING.
    A reman order has no jobs of its own (teardown jobs carry no order, exchange stock
    ships on none): read by its jobs alone, it never read In progress and never completed.
    A status set by hand — CANCELLED or ON_HOLD — is never overwritten, and an RFI stays
    an RFI until someone firms it. A COMPLETED set by hand (Orders.completed_by_hand, a
    short accepted) sticks too: only `new_demand` — a line added, new work planned onto
    it — reopens it (user ruling 12/30)."""
    from Tracker.models import core_stage_meaning
    if order is None:
        return False
    if order.completed_by_hand and order.order_status == OrdersStatus.COMPLETED:
        if not new_demand:
            return False
        order.completed_by_hand = False
        order.save(update_fields=['completed_by_hand'])
    if order.order_status in order_status_meaning.ORDER_SET_BY_HAND:
        return False
    from Tracker.services.mes.order_book import linked_units
    jobs = order.related_orders.live()
    cores = _order_cores(order)
    has_lines = order.lines.filter(archived=False).exists()  # tenant-safe: reverse FK from a scoped order
    # Its units worked on a job that isn't its line's (a core in teardown or rebuild, a unit
    # on a line-less job): planned quantity counts them as cover from the start, so the
    # order isn't done until each has shipped or ended — a mixed order completed while its
    # repair line's cores were still in rebuild.
    to_come = (linked_units(Parts.objects.live().filter(order=order))  # tenant-safe: keyed to a scoped order
               .exclude(part_status__in=status_meaning.ENDED).exclude(Parts.wont_ship_back_q()))
    done = (not order_owes(order)
            and not order.related_orders.open().exists()
            and not cores.exclude(status__in=core_stage_meaning.DONE_FOR_ITS_ORDER).exists()
            and not to_come.exists()
            and (has_lines or jobs.filter(workorder_status=WorkOrderStatus.COMPLETED).exists()))
    if done:
        status = OrdersStatus.COMPLETED
    elif cores.exclude(status=core_stage_meaning.RECEIVED).exists():
        status = OrdersStatus.IN_PROGRESS
    else:
        status = open_order_status(order)
    if status == order.order_status:
        return False
    order.order_status = status
    order.save(update_fields=['order_status'])
    logger.info("Order %s (%s) now %s", order.name, order.id, status)
    return True


def _order_cores(order):
    """The customer's cores this order is for: received for it (kept once rebuilt to
    stock), or on it."""
    from django.db.models import Q
    from Tracker.models import Core
    return Core.objects.filter(  # tenant-safe: .objects auto-scopes; keyed to a scoped order
        Q(received_for_order=order) | Q(part__order=order), archived=False)


def reopen_order(order) -> bool:
    """New work planned onto an order: new demand, so even a Completed set by hand opens
    again (recheck_order)."""
    return recheck_order(order, new_demand=True)


def cascade_order_status(work_order: WorkOrder) -> None:
    """A job on an order ended or changed: its order reads its status again
    (recheck_order)."""
    recheck_order(work_order.related_order)


def cascade_schedule_slots(work_order: WorkOrder) -> None:
    """Close a WorkOrder's open ScheduleSlots when it ends: COMPLETED with it, or
    CANCELLED with it — a cancelled order's slots weren't worked.

    Only transitions SCHEDULED or IN_PROGRESS slots; already-completed
    or cancelled slots are left untouched.
    """
    from Tracker.models import WorkOrderStatus
    closed = 'COMPLETED' if work_order.workorder_status == WorkOrderStatus.COMPLETED else 'CANCELLED'
    updated = ScheduleSlot.objects.filter(
        work_order=work_order,
        status__in=['SCHEDULED', 'IN_PROGRESS'],
    ).update(
        status=closed,
        actual_end=timezone.now(),
    )

    if updated > 0:
        logger.info(
            "%s %d schedule slot(s) for WorkOrder %s",
            closed.capitalize(), updated, work_order.ERP_id,
        )


def apply_calibration_result_to_equipment(calibration_record) -> None:
    """Update equipment status based on a CalibrationRecord result.

    FAIL  → equipment set to OUT_OF_SERVICE (if not already).
    PASS / LIMITED → equipment returned to IN_SERVICE (only when it was
        previously OUT_OF_SERVICE, to avoid clobbering other statuses).
    """
    from Tracker.models.mes_standard import EquipmentStatus

    # Only the gauge's LATEST calibration decides: saving an older record (an edited
    # note, a history import, a back-dated entry) put a failed gauge back in service
    # (round-3 #20). The gauge is its current version; its calibrations may sit on an
    # earlier one.
    versions = calibration_record.equipment.get_version_history()
    equipment = next((v for v in reversed(versions) if v.is_current_version),
                     calibration_record.equipment)
    latest = equipment.get_latest_calibration()
    if calibration_record.archived:
        # Deleted: the record that now stands decides, as a new one would (pattern search
        # 12/17, 4) — archiving a failed latest left the gauge out of service on a record
        # that no longer counts.
        if latest is None:
            return
        calibration_record = latest
    elif latest is None or latest.pk != calibration_record.pk:
        return

    if calibration_record.result == 'FAIL':
        if equipment.status != EquipmentStatus.OUT_OF_SERVICE:
            old_status = equipment.status
            equipment.status = EquipmentStatus.OUT_OF_SERVICE
            equipment.save(update_fields=['status'])
            logger.info(
                "Equipment %s (%s) set to OUT_OF_SERVICE due to failed calibration (was: %s)",
                equipment.name,
                equipment.id,
                old_status,
            )

    elif calibration_record.result in ('PASS', 'LIMITED'):
        if equipment.status == EquipmentStatus.OUT_OF_SERVICE:
            equipment.status = EquipmentStatus.IN_SERVICE
            equipment.save(update_fields=['status'])
            logger.info(
                "Equipment %s (%s) returned to IN_SERVICE after %s calibration",
                equipment.name,
                equipment.id,
                'passing' if calibration_record.result == 'PASS' else 'limited',
            )


def change_priority(work_order: WorkOrder, new_priority: int, *, reason: str, user) -> bool:
    """Set a work order's priority, recording why.

    Expediting is a priority change — "Urgent" jumps the queue — and it is often a call
    someone is asked to justify weeks later, so like hold, scrap and reject it takes a
    reason. The reason goes on a RecordEdit (field, old, new, why, who, when) beside
    auditlog's who-and-when. Returns False when the priority is unchanged (nothing
    recorded); raises ValueError for no reason or an unknown level.
    """
    from django.contrib.contenttypes.models import ContentType
    from Tracker.models import RecordEdit
    from Tracker.models.mes_lite import WorkOrderPriority

    new_priority = int(new_priority)
    if new_priority not in WorkOrderPriority.values:
        raise ValueError(f"Unknown priority: {new_priority}")
    if new_priority == work_order.priority:
        return False
    # Planning authority (user ruling 2026-11-12): not every staff member who may edit
    # the order may reprioritise it.
    if user is not None and not user.has_tenant_perm('change_workorder_priority', work_order.tenant):
        from django.core.exceptions import PermissionDenied
        raise PermissionDenied("Changing a work order's priority is a planning call — ask a "
                               "planner or production manager.")
    reason = (reason or "").strip()
    if not reason:
        raise ValueError("Say why the priority is changing")
    with transaction.atomic():
        RecordEdit.objects.create(
            tenant=work_order.tenant,
            content_type=ContentType.objects.get_for_model(WorkOrder),
            object_id=work_order.id, field_name="priority",
            old_value=str(work_order.priority), new_value=str(new_priority),
            reason=reason, edited_by=user)
        work_order.priority = new_priority
        work_order.save(update_fields=["priority", "updated_at"])
    return True


def priority_changes(work_order: WorkOrder) -> list[dict]:
    """The work order's priority changes with their reasons, newest first."""
    from django.contrib.contenttypes.models import ContentType
    from Tracker.models import RecordEdit
    from Tracker.models.mes_lite import WorkOrderPriority

    labels = dict(WorkOrderPriority.choices)
    edits = (RecordEdit.objects  # tenant-safe: .objects auto-scopes to the request tenant
             .filter(content_type=ContentType.objects.get_for_model(WorkOrder),
                     object_id=work_order.id, field_name="priority")
             .select_related("edited_by").order_by("-edited_at"))

    def label(value):
        try:
            return labels.get(int(value), value)
        except (TypeError, ValueError):
            return value

    return [{
        "from_priority": label(e.old_value),
        "to_priority": label(e.new_value),
        "reason": e.reason,
        "changed_by": (e.edited_by.get_full_name() or e.edited_by.get_username()) if e.edited_by else None,
        "changed_at": e.edited_at,
    } for e in edits]


def place_on_hold(
    work_order: WorkOrder,
    reason: str,
    placed_by,
    notes: str = "",
    expected_clear_at=None,
) -> WorkOrderHold:
    """Open a new hold on the work order and transition WO status to ON_HOLD.

    Raises ValueError if an open hold already exists (caller should call clear_hold first),
    or the order has ended.
    """
    if reason not in WorkOrderHoldReason.values:
        raise ValueError(f"Invalid hold reason: {reason}")
    # A finished order isn't held: a stale page held one, and clearing the hold then
    # brought it back to work (shop-floor round 2, 2026-12-08). Read fresh — the page's
    # copy may be the stale one. The bulk hold comes through here too.
    work_order.refresh_from_db(fields=['workorder_status'])
    if work_order.is_ended:
        raise ValueError(f"{work_order.ERP_id} is {work_order.get_workorder_status_display().lower()}"
                         " — there's nothing to hold.")

    if WorkOrderHold.unscoped.open().filter(
        tenant_id=work_order.tenant_id,
        work_order=work_order,
    ).exists():
        raise ValueError("Work order already has an open hold")

    with transaction.atomic():
        try:
            hold = WorkOrderHold.objects.create(
                tenant=work_order.tenant,
                work_order=work_order,
                reason=reason,
                notes=notes,
                placed_by=placed_by,
                placed_at=timezone.now(),
                expected_clear_at=expected_clear_at,
            )
        except IntegrityError as exc:
            raise ValueError("Work order already has an open hold") from exc

        if work_order.workorder_status != WorkOrderStatus.ON_HOLD:
            work_order.workorder_status = WorkOrderStatus.ON_HOLD
            work_order.save(update_fields=['workorder_status', 'updated_at'])
        recheck_order(work_order.related_order)   # a hold isn't work done, nor undone

    return hold


# A hold for one of these stopped work over the product or the means of making it, so
# releasing it records what resolved it (user decision 2026-10-21). Others may say.
HOLD_REASONS_NEEDING_RESOLUTION = frozenset({
    WorkOrderHoldReason.QUALITY, WorkOrderHoldReason.TOOLING})


def clear_hold(work_order: WorkOrder, cleared_by, notes: str = "",
               authorized_by=None) -> WorkOrderHold | None:
    """Close the open hold on a work order, recording what resolved it. Returns the
    cleared hold, or None if nothing was open. The order returns to what it was doing.

    `authorized_by`: the supervisor who signed in for someone who may not clear holds
    (user ruling 2026-11-16) — recorded beside `cleared_by`. Checking that they may is
    the caller's (the viewset's second-person check).

    Raises:
        ValueError: a Quality or Tooling hold cleared without a resolution note.
    """
    hold = WorkOrderHold.unscoped.open().filter(
        tenant_id=work_order.tenant_id,
        work_order=work_order,
    ).first()
    if hold is None:
        return None
    notes = (notes or "").strip()
    if hold.reason in HOLD_REASONS_NEEDING_RESOLUTION and not notes:
        raise ValueError(
            f"{work_order.ERP_id}'s {hold.get_reason_display()} hold needs a resolution note "
            "— say what resolved it.")

    hold.cleared_at = timezone.now()
    hold.cleared_by = cleared_by
    hold.cleared_authorized_by = authorized_by
    hold.clear_notes = notes
    hold.save(update_fields=['cleared_at', 'cleared_by', 'cleared_authorized_by', 'clear_notes',
                             'updated_at'])
    # Back to what the order was doing. Clearing a hold used to leave the status at
    # ON_HOLD, so a cleared order still read "On hold" everywhere.
    if work_order.workorder_status == WorkOrderStatus.ON_HOLD:
        work_order.workorder_status = (WorkOrderStatus.IN_PROGRESS if _work_started(work_order)
                                       else WorkOrderStatus.PENDING)
        work_order.save(update_fields=['workorder_status', 'updated_at'])
        # Every unit ended while it was held (or before an older hold was placed on a
        # finished order): it is finished, not back at work.
        from Tracker.services.mes.parts import _cascade_work_order_completion_for_subject
        _cascade_work_order_completion_for_subject(work_order)
        # A lot staged while the order was held (a lot-mate scrapped or split off then)
        # waited on a move nothing re-offered.
        move_staged_lots_on(work_order, cleared_by)
    recheck_order(work_order.related_order)
    return hold


def _work_started(work_order: WorkOrder) -> bool:
    """Has work begun on any of the order's parts? (What `mark_started` records.) A visit
    actually started — not any visit: a refused start's PENDING arrival visit read as
    work begun, so clearing a hold set an unstarted order In progress (shop-floor hunt
    2026-12-08, F)."""
    return bool(_started_part_ids(work_order))


def end_work_order(work_order: WorkOrder, status: str, user=None, reason: str = "", *,
                   fields=(), cascade_order: bool = True) -> WorkOrder:
    """The one way a work order becomes COMPLETED or CANCELLED (pattern search 12/17):
    the status written (with the caller's `fields`), what's picked for it and never drawn
    released (E4), an open hold cleared — "ended: <status>" — and its customer order
    completed if this was its last open job (cascade_order_status; `cascade_order=False`
    for a caller ending its units first, which runs it after). A cancelled order, or one
    completed by its last unit, kept an open hold: the hourly scan kept raising
    workorder.held and its badge read On hold. Short-close refuses a held order before
    it gets here."""
    if status not in order_status_meaning.WO_ENDED:
        raise ValueError(f"{status} doesn't end a work order.")
    work_order.workorder_status = status
    work_order.save(update_fields=['workorder_status', 'updated_at', *fields])
    from Tracker.services.mes.consumption import release_job_picks
    release_job_picks(work_order)
    now = timezone.now()
    for hold in WorkOrderHold.unscoped.open().filter(  # tenant-safe: explicit tenant filter
            tenant_id=work_order.tenant_id, work_order=work_order):
        hold.cleared_at = now
        hold.cleared_by = user if getattr(user, 'is_authenticated', False) else None
        hold.clear_notes = f"ended: {work_order.get_workorder_status_display().lower()}" + (
            f" — {reason}" if reason else "")
        hold.save(update_fields=['cleared_at', 'cleared_by', 'clear_notes', 'updated_at'])
    if cascade_order:
        cascade_order_status(work_order)
    return work_order


def cancel_work_order(work_order: WorkOrder, user=None) -> WorkOrder:
    """Cancel a work order — it drops out of scheduling.

    Refused once any part has shipped or completed: delivered work can't be undone.
    Cascades to the parent order, which completes once all its work orders are
    terminal (the cancel action used to skip this).

    Its units never started (no visit actually started) are cancelled with it, the one
    way a unit leaves the work (part_status.end_unit; a core goes back to the bank). Units
    already in work stay on it, live, for someone to move, rework or scrap — listed on
    `work_order.units_in_work` so the canceller is told (user ruling 2026-12-08: they
    were all left on a cancelled order, silently stranded).
    """
    from Tracker.models import PartsStatus
    if work_order.is_ended:
        raise ValueError(f"The work order is already {work_order.get_workorder_status_display().lower()}.")
    # The table's: an INSTALLED unit was built and is fitted elsewhere (12/15).
    delivered = status_meaning.DELIVERED
    if work_order.parts.filter(part_status__in=delivered).exists():
        raise ValueError("Can't cancel — some parts have already shipped or completed.")
    # A customer return's work order holds a unit its NCR decides; cancelling the order
    # would leave the unit held and the return open for good (2026-11-30).
    open_return = work_order.customer_returns.filter(status='OPEN').first()
    if open_return is not None:
        raise ValueError(f"{open_return.return_number} is still open; its NCR decides the unit.")
    from Tracker.services.mes.part_status import end_unit
    from Tracker.services.mes.parts import _part_has_ended
    from Tracker.services.reman.core_part import release_from_order_if_core
    with transaction.atomic():
        # The order first: ending its units then neither re-offers their lots nor
        # completes it over the cancel.
        # Ended the one way (end_work_order): picks released, an open hold cleared; its
        # customer order after its units, below.
        end_work_order(work_order, WorkOrderStatus.CANCELLED, user, "cancelled",
                       cascade_order=False)
        started = _started_part_ids(work_order)
        in_work = []
        for p in (Parts.objects.live().filter(work_order=work_order)  # tenant-safe: FK-scoped
                  .order_by('ERP_id')):
            if _part_has_ended(p):
                continue
            if p.pk in started:
                in_work.append(p.ERP_id)
                continue
            if release_from_order_if_core(p):
                continue
            end_unit(p, PartsStatus.CANCELLED, user=user, reoffer=False,
                     reason=f"{work_order.ERP_id} cancelled")
        cascade_order_status(work_order)
    work_order.units_in_work = in_work
    return work_order


def _started_part_ids(work_order: WorkOrder) -> set:
    """The order's units with a visit actually started (`_work_started`'s rule, per unit)."""
    from django.db.models import Q
    from Tracker.models import StepExecution
    return set(StepExecution.objects  # tenant-safe: FK-scoped to the work order
               .filter(part__work_order=work_order)
               .filter(Q(started_at__isnull=False) | Q(status__in=('IN_PROGRESS', 'COMPLETED')))
               .values_list('part_id', flat=True))


SHORT_CLOSE_SCRAP = 'SCRAP'
SHORT_CLOSE_MOVE = 'MOVE'


def _customer_key(work_order):
    """Whose work `work_order` is: its order's company, else the order's customer user;
    None for a work order on no order (stock work)."""
    order = work_order.related_order if work_order is not None else None
    if order is None:
        return None
    if order.company_id:
        return ('company', order.company_id)
    if order.customer_id:
        return ('user', order.customer_id)
    return None


def move_refusal(part, source, target) -> str | None:
    """Why `part` can't move from work order `source` to `target` at a short-close, or
    None. A customer's own unit (a repair-and-return core) moves only to work for that
    customer — customer property stays ringfenced (ISO 9001 8.5.3). Any other unit moves
    to work for the same customer, or to work on no order (stock); never to another
    customer's job (user decision 2026-10-19)."""
    from Tracker.services.reman.core_steps import core_of
    core = core_of(part)
    if core is not None and core.returns_to_customer:
        owner = ('company', core.customer_id) if core.customer_id else _customer_key(source)
        if owner is not None and _customer_key(target) != owner:
            return (f"{part.ERP_id} is the customer's own unit (repair & return) — it can only "
                    f"move to a work order for that customer.")
        return None
    src, dst = _customer_key(source), _customer_key(target)
    if src is not None and dst is not None and src != dst:
        return (f"{target.ERP_id} is for a different customer — {part.ERP_id} can only move to a "
                f"work order for the same customer, or one on no order.")
    return None


def short_close_targets(work_order) -> dict:
    """Where each unfinished unit of `work_order` may move at a short-close: open work
    orders on the same process, narrowed per unit by `move_refusal`."""
    from Tracker.services.mes.parts import _part_has_ended
    targets = list(
        WorkOrder.objects.open().filter(process_id=work_order.process_id, tenant=work_order.tenant)
        .exclude(pk=work_order.pk)
        .select_related('related_order', 'related_order__company', 'related_order__customer')
        .order_by('ERP_id')
    ) if work_order.process_id else []
    allowed = {}
    for p in Parts.objects.live().filter(work_order=work_order):
        if _part_has_ended(p):
            continue
        allowed[str(p.id)] = [str(t.id) for t in targets if move_refusal(p, work_order, t) is None]

    def customer_name(wo):
        order = wo.related_order
        if order is None:
            return None
        if order.company_id:
            return order.company.name
        if order.customer_id:
            return order.customer.get_full_name() or order.customer.username
        return None

    return {
        'targets': [{'id': str(t.id), 'ERP_id': t.ERP_id, 'quantity': t.quantity or 0,
                     'order_line': str(t.order_line_id) if t.order_line_id else None,
                     'customer_name': customer_name(t)} for t in targets],
        'allowed': allowed,
    }


def short_close_work_order(work_order: WorkOrder, *, reason: str, user,
                           dispositions: dict, return_shortfall: bool | None = None,
                           raise_targets: dict | None = None) -> WorkOrder:
    """Close a work order with fewer built than planned, on purpose.

    Every unit that hasn't ended is dispositioned: scrapped, or moved to another open
    work order running the same process (it keeps its step and carries on there).
    `dispositions` maps part id -> {'action': 'SCRAP' | 'MOVE', 'target_work_order': id}.
    The order reads COMPLETED with `short_closed` and the reason, and its customer
    order completes once its other work orders are terminal.

    Two consequences are the closer's to decide, never defaulted:
    - `return_shortfall` (asked when the work order is on an order line and closes
      short): give the unbuilt units back to the line as unplanned demand. Units moved
      to a work order on the same line whose quantity is raised are already planned
      there, so they aren't given back twice.
    - `raise_targets` maps each receiving work order id -> bool: raise its quantity by
      the units moved in, or leave it.

    Refused: an order already ended or on hold; one where nothing finished (that is a
    cancel); a unit left without a disposition; a decision left unanswered; scrapping
    a unit that's quarantined (that's a disposition decision) or out at a vendor.

    Raises:
        ValueError: naming why.
    """
    from django.contrib.contenttypes.models import ContentType
    from django.db import transaction
    from Tracker.models import RecordEdit
    from Tracker.models.mes_lite import PROGRESS_DONE_STATUSES
    from Tracker.services.core.clock import tenant_today
    from Tracker.services.mes.part_status import end_unit
    from Tracker.services.mes.parts import _part_has_ended, status_set_refusal
    from Tracker.services.reman.core_part import scrap_if_core

    reason = (reason or '').strip()
    if not reason:
        raise ValueError("Short-closing needs a reason.")
    if work_order.is_ended:
        raise ValueError(f"The work order is already {work_order.get_workorder_status_display().lower()}.")
    if work_order.workorder_status == WorkOrderStatus.ON_HOLD:
        raise ValueError("The work order is on hold — clear the hold first.")

    with transaction.atomic():
        # Its units, not deleted ones: an archived unit isn't the closer's to dispose of.
        parts = list(Parts.objects.live().select_for_update().filter(work_order=work_order))
        open_parts = [p for p in parts if not _part_has_ended(p)]
        built = [p for p in parts if p.part_status in PROGRESS_DONE_STATUSES]
        if not built:
            raise ValueError("Nothing on this work order has finished — cancel it instead.")
        missing = [p.ERP_id for p in open_parts if str(p.id) not in dispositions]
        if missing:
            raise ValueError(f"Choose scrap or move for every unfinished unit: {', '.join(missing[:5])}"
                             + (f" and {len(missing) - 5} more." if len(missing) > 5 else "."))

        targets = {}
        for p in open_parts:
            d = dispositions[str(p.id)] or {}
            action = (d.get('action') or '').upper()
            if action == SHORT_CLOSE_SCRAP:
                if p.part_status == PartsStatus.QUARANTINED:
                    raise ValueError(f"{p.ERP_id} is quarantined — disposition it, or move it, rather than scrap it here.")
                if p.part_status == PartsStatus.AT_OUTSIDE_PROCESS:
                    raise ValueError(f"{p.ERP_id} is out at a vendor — it can be moved, not scrapped, until it's back.")
                # Any open disposition, not only a quarantine's: the decision is QA's. A
                # unit in rework was scrapped with its disposition left open (shop-floor
                # hunt 2026-12-08, M). Asked of every unit before anything is written.
                refusal = status_set_refusal(p, PartsStatus.SCRAPPED)
                if refusal:
                    raise ValueError(refusal)
            elif action == SHORT_CLOSE_MOVE:
                tid = str(d.get('target_work_order') or '')
                if tid not in targets:
                    # A deleted order isn't a target: the dialog's list excludes them, and so
                    # does this — a stale page could still name one.
                    target = (WorkOrder.objects.live().filter(pk=tid, tenant=work_order.tenant).first()
                              if tid else None)
                    if target is None or target.pk == work_order.pk:
                        raise ValueError(f"Choose another work order to move {p.ERP_id} to.")
                    if target.is_ended:
                        raise ValueError(f"{target.ERP_id} has ended — move units to an open work order.")
                    if target.process_id != work_order.process_id:
                        raise ValueError(f"{target.ERP_id} runs a different process — a unit can only move "
                                         f"to a work order on the same process, where its step exists.")
                    targets[tid] = target
                crossing = move_refusal(p, work_order, targets[tid])
                if crossing:
                    raise ValueError(crossing)
            else:
                raise ValueError(f"Unknown choice for {p.ERP_id}: scrap or move.")

        # The two decisions: answered, not assumed.
        raise_targets = {str(k): v for k, v in (raise_targets or {}).items()}
        moved_into = {tid: sum(1 for p in open_parts
                               if str(dispositions[str(p.id)].get('target_work_order') or '') == tid
                               and dispositions[str(p.id)]['action'].upper() == SHORT_CLOSE_MOVE)
                      for tid in targets}
        unanswered = [t.ERP_id for tid, t in targets.items() if not isinstance(raise_targets.get(tid), bool)]
        if unanswered:
            raise ValueError(f"Say whether to raise the quantity of {', '.join(unanswered)} "
                             f"for the units moved onto it.")
        # What it still owes is the GOOD units ordered, not the units started: started
        # counts a yield gross-up and make-up units, and gave the order line back units
        # it never asked for (shop-floor hunt 2026-12-08, E).
        owed = work_order.good_target
        shortfall = max(0, owed - len(built))
        covered = sum(n for tid, n in moved_into.items()
                      if raise_targets[tid] and work_order.order_line_id
                      and targets[tid].order_line_id == work_order.order_line_id)
        returnable = max(0, shortfall - covered)
        if work_order.order_line_id and returnable and not isinstance(return_shortfall, bool):
            raise ValueError("Say whether the units it didn't build go back to the order line "
                             "as demand still to plan.")

        part_ct = ContentType.objects.get_for_model(Parts)
        wo_ct = ContentType.objects.get_for_model(WorkOrder)
        for tid, target in targets.items():
            if raise_targets[tid] and moved_into[tid]:
                old_qty = target.quantity or 0
                target.quantity = old_qty + moved_into[tid]
                # What it covers too (WorkOrder.good_target): the units it now owes are
                # the ones the closer didn't give back to the line — raised in quantity
                # only, the line read them unplanned.
                if target.target_good_quantity is not None:
                    target.target_good_quantity += moved_into[tid]
                target.save(update_fields=['quantity', 'target_good_quantity', 'updated_at'])
                RecordEdit.objects.create(
                    tenant=target.tenant, content_type=wo_ct, object_id=target.id, field_name='quantity',
                    old_value=str(old_qty), new_value=str(target.quantity),
                    reason=f"{moved_into[tid]} unit(s) moved in from the short-close of {work_order.ERP_id}: {reason}",
                    edited_by=user)
        for p in open_parts:
            d = dispositions[str(p.id)]
            if d['action'].upper() == SHORT_CLOSE_SCRAP:
                old = p.part_status
                # A core says why as its own Scrap does: the row's category and, on a
                # destroy order, its destruction record (user ruling 2026-12-15).
                if scrap_if_core(p, reason=f"short-close: {reason}", user=user,
                                 core_scrap={'category': d.get('category'),
                                             'destruction': d.get('destruction')}):
                    RecordEdit.objects.create(
                        tenant=p.tenant, content_type=part_ct, object_id=p.id, field_name='part_status',
                        old_value=old, new_value=PartsStatus.SCRAPPED,
                        reason=f"Short-close of {work_order.ERP_id}: {reason}", edited_by=user)
                else:
                    # The one way a unit leaves the work: its visit ends (short-close left
                    # it open), recorded with the reason. Its order's completion is this
                    # function's own, below.
                    end_unit(p, PartsStatus.SCRAPPED, user=user, reoffer=False,
                             reason=f"Short-close of {work_order.ERP_id}: {reason}")
                    p.step = None
                    p.save(update_fields=['step', 'updated_at'])
            else:
                target = targets[str(d['target_work_order'])]
                p.work_order = target
                p.order = target.related_order
                p.save(update_fields=['work_order', 'order', 'updated_at'])
                RecordEdit.objects.create(
                    tenant=p.tenant, content_type=part_ct, object_id=p.id, field_name='work_order',
                    old_value=work_order.ERP_id, new_value=target.ERP_id,
                    reason=f"Short-close of {work_order.ERP_id}: {reason}", edited_by=user)

        work_order.short_closed = True
        work_order.short_close_reason = reason
        work_order.short_closed_by = user
        work_order.short_closed_at = timezone.now()
        work_order.short_close_returned_quantity = (
            returnable if (work_order.order_line_id and return_shortfall) else 0)
        # Units moved onto a job of the same line whose quantity was raised are that job's
        # to deliver now: their coverage moves with them. Left in this job's target, they
        # were covered twice — here and on the raised job — and the line read planned
        # when it wasn't (wo_covers).
        if covered:
            work_order.target_good_quantity = max(0, work_order.good_target - covered)
        work_order.true_completion = tenant_today(work_order.tenant)
        # Closed by the short-close, not by a unit's ending: a core scrapped in the loop
        # above let the completion cascade stamp it as the closer, and reopening that core
        # then reopened a short-closed order (shop-floor round 3, 5).
        work_order.auto_closed_by = None
        # Ended the one way (end_work_order): what's picked for the units it won't build
        # released (E4), its customer order completed if this was its last job.
        end_work_order(work_order, WorkOrderStatus.COMPLETED, user, f"short-closed: {reason}",
                       fields=['short_closed', 'short_close_reason', 'short_closed_by',
                               'short_closed_at', 'short_close_returned_quantity',
                               'true_completion', 'auto_closed_by', 'target_good_quantity'])
        # The orders units moved onto changed hands too (round 3, 3).
        from Tracker.services.mes.parts import recheck_work_order_completion
        for target in targets.values():
            recheck_work_order_completion(target)
            status_from_units(target)   # started units moved onto it: it's in progress
            # Units moved in staged may complete a lot waiting there (round 3, 2).
            move_staged_lots_on(target, user)
    return work_order


def reopen_short_closed(work_order: WorkOrder, *, user, reason: str) -> WorkOrder:
    """A work order short-closed by mistake: the production manager reopens it (user
    decision 2026-10-26, Corrections #41). It goes back to In progress and stops
    counting as closed short, so a shortfall it gave back to its order line is planned
    on it again; an order the close completed reopens too. What the close did to units
    stays done — a scrapped unit stays scrapped unless un-scrapped separately, and a
    moved one stays where it went. The reopen and its reason are kept as an edit of
    `workorder_status`.

    Raises:
        ValueError: no reason, or the work order wasn't short-closed.
    """
    from django.contrib.contenttypes.models import ContentType
    from django.db import transaction
    from Tracker.models import OrdersStatus, RecordEdit

    reason = (reason or '').strip()
    if not reason:
        raise ValueError("Say why the work order is being reopened.")
    with transaction.atomic():
        wo = WorkOrder.objects.select_for_update().get(pk=work_order.pk)  # tenant-safe: .objects auto-scopes
        if not (wo.short_closed and wo.workorder_status == WorkOrderStatus.COMPLETED):
            raise ValueError(f"{wo.ERP_id} wasn't closed short — there's nothing to reopen.")
        RecordEdit.objects.create(
            tenant=wo.tenant, content_type=ContentType.objects.get_for_model(WorkOrder),
            object_id=wo.id, field_name='workorder_status',
            old_value=f"COMPLETED (short-closed: {wo.short_close_reason})",
            new_value=WorkOrderStatus.IN_PROGRESS, reason=reason, edited_by=user)
        wo.workorder_status = WorkOrderStatus.IN_PROGRESS
        wo.short_closed = False
        wo.short_close_returned_quantity = 0
        wo.true_completion = None
        wo.save(update_fields=['workorder_status', 'short_closed', 'short_close_returned_quantity',
                               'true_completion', 'updated_at'])
        recheck_order(wo.related_order)   # a job reopened, not new demand
    work_order.refresh_from_db()
    return work_order


def manual_status_refusal(current: str, new: str) -> str | None:
    """Why `current` → `new` can't be written as a plain field edit, or None if it can.

    None of the moves can. Each has an action that does what the move means:
    a hold carries a reason (place_on_hold), resuming restores the right status
    (clear_hold), cancelling checks nothing has shipped and cascades to the order
    (cancel). In progress and Completed are facts the product derives — work started,
    every part finished — not choices. A plain PATCH used to write any of them.
    """
    if new == current:
        return None
    label = dict(WorkOrderStatus.choices)
    move = f"{label.get(current, current)} → {label.get(new, new)}"
    if new == WorkOrderStatus.ON_HOLD:
        return f"{move}: place the work order on hold, with a reason, instead of setting the status."
    if current == WorkOrderStatus.ON_HOLD:
        return f"{move}: clear the hold instead; the status returns to where the work is."
    if new == WorkOrderStatus.CANCELLED:
        return f"{move}: use Cancel, which checks nothing has shipped."
    return (f"{move} isn't a status you set: In progress follows the first work started, "
            f"and Completed follows every part finishing.")


def bulk_place_on_hold(
    tenant_id,
    work_order_ids: list,
    reason: str,
    placed_by,
    notes: str = "",
    expected_clear_at=None,
) -> list[BulkResult]:
    if reason not in WorkOrderHoldReason.values:
        raise ValueError(f"Invalid hold reason: {reason}")

    results: list[BulkResult] = []
    # By id as a string: request ids are strings, and a UUID-keyed map found none — every
    # row read "not found" (shop-floor hunt 2026-12-08).
    wos = by_id(WorkOrder.unscoped.filter(tenant_id=tenant_id, id__in=work_order_ids))
    with transaction.atomic():
        for wo_id in work_order_ids:
            wo = wos.get(wo_id)
            if wo is None:
                results.append(BulkResult(id=wo_id, ok=False, error="Work order not found"))
                continue
            sid = transaction.savepoint()
            try:
                place_on_hold(wo, reason, placed_by, notes=notes, expected_clear_at=expected_clear_at)
                transaction.savepoint_commit(sid)
                results.append(BulkResult(id=wo_id, ok=True))
            except Exception as exc:
                transaction.savepoint_rollback(sid)
                results.append(BulkResult(id=wo_id, ok=False, error=str(exc)))
    return results


def bulk_clear_hold(tenant_id, work_order_ids: list, cleared_by, notes: str = "") -> list[BulkResult]:
    """Clear each order's hold with the same resolution note. A Quality or Tooling hold
    with no note is refused on its own row; the others still clear."""
    results: list[BulkResult] = []
    wos = by_id(WorkOrder.unscoped.filter(tenant_id=tenant_id, id__in=work_order_ids))
    with transaction.atomic():
        for wo_id in work_order_ids:
            wo = wos.get(wo_id)
            if wo is None:
                results.append(BulkResult(id=wo_id, ok=False, error="Work order not found"))
                continue
            sid = transaction.savepoint()
            try:
                hold = clear_hold(wo, cleared_by, notes=notes)
                if hold is None:
                    transaction.savepoint_rollback(sid)
                    results.append(BulkResult(id=wo_id, ok=False, error="No open hold"))
                else:
                    transaction.savepoint_commit(sid)
                    results.append(BulkResult(id=wo_id, ok=True))
            except Exception as exc:
                transaction.savepoint_rollback(sid)
                results.append(BulkResult(id=wo_id, ok=False, error=str(exc)))
    return results


def _select_parts_for_split(
    parent_wo: WorkOrder,
    reason: str,
    part_ids: list | None,
    quantity: int | None,
) -> list[Parts]:
    # Its units, not deleted ones: a QUANTITY split moved archived units into the child
    # and counted them (shop-floor round 2; siblings of G / K).
    base = Parts.unscoped.live().filter(tenant_id=parent_wo.tenant_id, work_order=parent_wo)
    if reason == WorkOrderSplitReason.QUANTITY:
        if not quantity or quantity <= 0:
            raise ValueError("quantity is required and must be > 0 for QUANTITY split")
        unstarted = list(base.filter(part_status=PartsStatus.PENDING).order_by('ERP_id', 'id')[:quantity])
        if len(unstarted) < quantity:
            raise ValueError(
                f"Only {len(unstarted)} unstarted parts available; requested {quantity}"
            )
        return unstarted
    if reason in (WorkOrderSplitReason.OPERATION, WorkOrderSplitReason.REWORK):
        if not part_ids:
            raise ValueError("part_ids is required for OPERATION/REWORK split")
        parts = list(base.filter(id__in=part_ids))
        # A unit that has left the work isn't moved by a split of either kind — the one
        # rule the part split and a REWORK split read (shop-floor round 3, 6: an
        # OPERATION split moved shipped and scrapped units onto the child order).
        from Tracker.services.mes.parts import LEFT_THE_WORK, left_the_work_refusal
        gone = [p for p in parts if p.part_status in LEFT_THE_WORK]
        if gone:
            doing = "sent to rework" if reason == WorkOrderSplitReason.REWORK else "split off"
            raise ValueError(" ".join(left_the_work_refusal(p, doing) for p in gone))
        # A rework split restarts a unit from nothing, which a person's hold forbids until
        # Release (ruling 2026-11-30). An OPERATION split doesn't move it: it stays held at
        # its step on the child order — and splitting a held part off is the way out for
        # the lot it was holding (ruling 2026-10-21).
        if reason == WorkOrderSplitReason.REWORK:
            from Tracker.services.mes.parts import is_held_by_hand, on_hold_refusal, status_set_refusal
            held = [p for p in parts if is_held_by_hand(p)]
            if held:
                raise ValueError(" ".join(on_hold_refusal(p) for p in held))
            # One with an open disposition is QA's to move — the split restarted it
            # (shop-floor close-out 2026-12-09). The part split's rule, asked here too.
            refusals = [r for r in (status_set_refusal(p, PartsStatus.PENDING) for p in parts) if r]
            if refusals:
                raise ValueError(" ".join(refusals))
        if reason == WorkOrderSplitReason.REWORK:
            # A rework split restarts a part from nothing (PENDING, no step). A core's
            # part follows its reman stage, which that would leave behind; a core is
            # reworked inside its teardown or rebuild instead.
            from Tracker.models import Core
            cores = list(Core.unscoped.filter(tenant_id=parent_wo.tenant_id, part__in=parts)  # tenant-safe: explicit tenant filter
                         .values_list('core_number', flat=True))
            if cores:
                raise ValueError(
                    f"{', '.join(cores)} {'is a core' if len(cores) == 1 else 'are cores'}; "
                    "rework a core within its teardown or rebuild, not by a rework split"
                )
        if len(parts) != len(set(part_ids)):
            raise ValueError("One or more part_ids do not belong to this work order")
        return parts
    raise ValueError(f"Invalid split reason: {reason}")


def split_work_order(
    parent_wo: WorkOrder,
    reason: str,
    actor,
    new_erp_id: str,
    part_ids: list | None = None,
    quantity: int | None = None,
    target_process_id=None,
    notes: str = "",
) -> WorkOrder:
    """Move parts from `parent_wo` into a freshly-created child WorkOrder.

    QUANTITY: move first N PENDING parts, same process.
    OPERATION: move the given part_ids, same process.
    REWORK: move the given part_ids onto `target_process_id`; parts restart PENDING at its
    first step (their open visit closed).

    Parent retains provenance via child.parent_workorder. No merges. Parts keep their identity.

    Idempotency: guarded by `new_erp_id` uniqueness — a double-submit with the same
    new_erp_id is rejected (no duplicate child), so retries are safe; a different erp_id
    is a distinct, intentional split.

    Authorization is enforced at the viewset (IsAuthenticated + TenantModelPermissions →
    add_workorder), not here — the service takes `actor` only for provenance/audit.
    """
    if reason not in WorkOrderSplitReason.values:
        raise ValueError(f"Invalid split reason: {reason}")
    if not new_erp_id:
        raise ValueError("new_erp_id is required")
    # A held order is split only by someone who could clear its hold, saying why (kept as
    # the child's notes). The child starts workable; the parent stays held with the rest
    # (user ruling 2026-12-09).
    if parent_wo.workorder_status == WorkOrderStatus.ON_HOLD:
        if actor is None or not actor.has_tenant_perm('clear_workorder_hold', parent_wo.tenant):
            raise ValueError("Only someone who can clear this order's hold can split it.")
        if not (notes or '').strip():
            raise ValueError(f"{parent_wo.ERP_id} is on hold — say why it's being split.")
        notes = notes.strip()

    from Tracker.models import Processes

    target_process = parent_wo.process
    if reason == WorkOrderSplitReason.REWORK:
        if not target_process_id:
            raise ValueError("target_process_id is required for REWORK split")
        target_process = Processes.unscoped.filter(
            tenant_id=parent_wo.tenant_id, id=target_process_id,
        ).first()
        if target_process is None:
            raise ValueError("target_process_id not found in tenant")
        # The same units on another routing: it must make the same part type.
        if (parent_wo.process is not None
                and target_process.part_type_id != parent_wo.process.part_type_id):
            raise ValueError(f"{target_process.name} makes a different part type than "
                             f"{parent_wo.ERP_id}; rework its units on a process for the same part.")
        refusal = new_work_refusal(target_process)
        if refusal:
            raise ValueError(refusal)

    with transaction.atomic():
        parts = _select_parts_for_split(parent_wo, reason, part_ids, quantity)
        if not parts:
            raise ValueError("No parts selected for split")

        if WorkOrder.unscoped.filter(
            tenant_id=parent_wo.tenant_id, ERP_id=new_erp_id,
        ).exists():
            raise ValueError(f"ERP_id '{new_erp_id}' already exists")

        now = timezone.now()
        # The good units the moved ones were for: no more than the parent's target had —
        # a target below the units moved left the child covering units nobody ordered.
        before = parent_wo.target_good_quantity
        taken = min(before, len(parts)) if before is not None else None
        child = WorkOrder.objects.create(
            tenant=parent_wo.tenant,
            ERP_id=new_erp_id,
            workorder_status=WorkOrderStatus.PENDING,
            priority=parent_wo.priority,
            quantity=len(parts),
            related_order=parent_wo.related_order,
            # Still the same line's units, due when they were: without them the line read
            # the moved units as unplanned (planning re-offered them — built twice), and
            # delivery and shipping missed them.
            order_line=parent_wo.order_line,
            expected_completion=parent_wo.expected_completion,
            # Released and dated as its parent (under MANUAL release the moved units left
            # the board), and pegged as it (the assembly read short and re-explosion
            # built the components twice).
            released_at=parent_wo.released_at,
            expected_start=parent_wo.expected_start,
            pegged_to_workorder=parent_wo.pegged_to_workorder,
            pegged_to_bom_line=parent_wo.pegged_to_bom_line,
            process=target_process,
            notes=notes or "",
            parent_workorder=parent_wo,
            split_reason=reason,
            split_at=now,
            split_by=actor,
            target_good_quantity=taken,
            split_target_taken=taken,
        )

        from Tracker.models import ProcessStep
        from Tracker.services.mes.parts import end_open_executions, place_part_at_step
        first_ps = target_process.get_entry_process_step() if target_process else None   # the route's start

        # Reassign per-instance via save() rather than a bulk .update(): bulk update
        # fires no signals, so django-auditlog would record NO LogEntry for parts moving
        # between work orders (or their step/status reset) — a traceability hole for an
        # AS9100 product. A split moves a subset of the lot, not the whole thing, so one
        # save per moved part is acceptable. Parts has no custom post_save receiver
        # (only auditlog's), so this adds auditing without triggering other cascades.
        for p in parts:
            p.work_order = child
            p.updated_at = now
            fields = ['work_order', 'updated_at']
            if p.split_from_lot:
                # The part is a fresh member of the CHILD's cohort now; the parent-cohort
                # split flag is meaningless here (it would otherwise orphan the part out of
                # the child's cohort gating). Clear the functional flag; the genealogy
                # (lot_split_reason / lot_split_at) is retained on the record + in auditlog.
                p.split_from_lot = False
                fields.append('split_from_lot')
            if reason == WorkOrderSplitReason.REWORK:
                p.part_status = PartsStatus.PENDING
                fields += ['part_status']
            p.save(update_fields=fields)
            if reason == WorkOrderSplitReason.REWORK:
                # Starts the rework routing as any new order's unit starts — PENDING at
                # its first step (plan_work_order's rule). Reset to no step, it was
                # stranded (nothing places a unit with none) with its old visit still
                # open (shop-floor hunt 2026-12-08, I). Placing closes that visit.
                if first_ps is not None:
                    place_part_at_step(p, first_ps.step, user=actor, restart=True,
                                       reason=f"Split for rework onto {new_erp_id}")
                else:
                    end_open_executions(p)
                    p.step = None
                    p.save(update_fields=['step'])

        # The moved units are the child's to make now: the parent's count of units
        # started drops by them, or the planner loaded them twice, once unstarted on
        # each order (shop floor round 4, 3). undo_split gives them back.
        parent_wo.quantity = max(0, (parent_wo.quantity or 0) - len(parts))
        # Its good-unit target too, where it has one: the child now owes those units
        # (its quantity), and the line counted them on both orders.
        if taken is not None:
            parent_wo.target_good_quantity = before - taken
        parent_wo.save(update_fields=['quantity', 'target_good_quantity', 'updated_at'])

        # An assembly's pegged components go with their share of it (proportionally), or
        # the split is refused naming why: left on the parent, the child's assemblies had
        # no components gating them and the parent's were fed twice over.
        if reason != WorkOrderSplitReason.REWORK:
            _split_pegged_components(parent_wo, child, len(parts),
                                     before=before if before is not None else len(parts) + parent_wo.quantity,
                                     actor=actor, notes=notes)

        # Units changed hands: either order may now hold nothing but ended units, and
        # each one's status is read from the units it now has (started or not).
        from Tracker.services.mes.parts import recheck_work_order_completion
        recheck_work_order_completion(parent_wo)
        recheck_work_order_completion(child)
        status_from_units(parent_wo)
        status_from_units(child)
        from Tracker.services.scheduling.staleness import mark_active_schedule_stale
        mark_active_schedule_stale(parent_wo.tenant_id)

    return child


def status_from_units(work_order: WorkOrder) -> None:
    """An open, unheld work order reads In progress while any unit on it has been
    started, Pending while none has — after units change hands (a split, its undo), the
    order's status follows what it now holds. Its customer order rechecks."""
    if work_order.workorder_status not in order_status_meaning.WO_WORKING:
        return
    want = WorkOrderStatus.IN_PROGRESS if _work_started(work_order) else WorkOrderStatus.PENDING
    if want != work_order.workorder_status:
        work_order.workorder_status = want
        work_order.save(update_fields=['workorder_status', 'updated_at'])
    recheck_order(work_order.related_order)


def _split_pegged_components(parent_wo, child, moved: int, *, before: int, actor, notes: str = "") -> None:
    """Give `child` its share of the live component work orders pegged to `parent_wo`:
    each component job is split by quantity in proportion (`moved` of `before` good
    assemblies) and the split-off part pegged to the child. Refused — the whole split
    with it — when a component job hasn't that many unstarted units to give."""
    if before <= 0:
        return
    for comp in (WorkOrder.objects.live()  # tenant-safe: .objects auto-scopes
                 .filter(pegged_to_workorder=parent_wo).exclude(workorder_status__in=order_status_meaning.WO_ENDED)
                 .order_by('ERP_id')):
        share = (comp.good_target * moved + before // 2) // before
        if share <= 0:
            continue
        try:
            # The assembly split's reason goes with it: a held component asks for one.
            part = split_work_order(comp, WorkOrderSplitReason.QUANTITY, actor,
                                    new_erp_id=f"{comp.ERP_id}-{child.ERP_id}", quantity=share,
                                    notes=notes or f"With the split of {parent_wo.ERP_id} onto {child.ERP_id}")
        except ValueError as e:
            raise ValueError(f"Can't split {parent_wo.ERP_id}: its component order {comp.ERP_id} "
                             f"can't give {share} unit{'s' if share != 1 else ''} to the split ({e}). "
                             f"Split or unpeg the component first.") from e
        part.pegged_to_workorder = child
        part.save(update_fields=['pegged_to_workorder', 'updated_at'])


def move_staged_lots_on(work_order: WorkOrder, actor) -> list:
    """Move on any lot of `work_order` that was staged only because of a lot-mate that
    has since left (split off). Returns [(serial, step name moved to)].

    A part finished at a step whose lot moves together waits READY_FOR_NEXT_STEP for
    the rest. When the held lot-mate is split off, nothing re-checked, so the parts it
    was holding stayed put — "split it from the lot to let the rest move" wasn't true
    (Operator walk 2026-10-21). The staged parts were gated when they were staged; the
    move is advance_part_step's own lot move, run now that no lot-mate is pending.
    """
    from Tracker.models import Steps
    from Tracker.services.mes.advancement import move_staged_lot

    # Each step with a staged lot, moved by the one home (advancement.move_staged_lot) —
    # which also checks the order isn't held and no lot-mate is still pending.
    step_ids = set(Parts.objects.live()  # tenant-safe: .objects auto-scopes; scoped by the WO FK
                   .filter(work_order=work_order, part_status=PartsStatus.READY_FOR_NEXT_STEP,
                           step__isnull=False).values_list('step_id', flat=True))
    moved: list = []
    for step in Steps.objects.filter(pk__in=step_ids):  # tenant-safe: ids from this WO's parts
        ids = move_staged_lot(work_order, step, actor)
        for q in Parts.objects.filter(pk__in=ids).select_related('step'):  # tenant-safe: pks from this WO
            moved.append((q.ERP_id, q.step.name if q.step_id else "done"))
    return moved


def undo_split(child_wo: WorkOrder, actor) -> WorkOrder:
    """Reverse a split: reassign child's parts back to the parent and archive the child WO.

    Preserves audit trail — the original split entry on the child remains in django-auditlog.
    Authorization is enforced at the viewset (TenantModelPermissions), not here.
    """
    if child_wo.parent_workorder_id is None:
        raise ValueError("Work order is not the result of a split")
    # Already undone (an undo archives the child): a second undo gave its units back twice.
    if child_wo.archived:
        raise ValueError(f"The split onto {child_wo.ERP_id} has already been undone.")

    parent_wo = WorkOrder.unscoped.filter(
        tenant_id=child_wo.tenant_id, id=child_wo.parent_workorder_id,
    ).first()
    if parent_wo is None:
        raise ValueError("Parent work order not found")
    # Back onto a deleted order (an undone split of its own) the units would be lost; and
    # a child split again keeps units on its own children that the undo wouldn't bring
    # (shop floor round 4, 4).
    if parent_wo.archived:
        raise ValueError(f"Cannot undo split: {parent_wo.ERP_id} has been deleted.")
    grandchildren = list(WorkOrder.unscoped.filter(  # tenant-safe: explicit tenant filter
        tenant_id=child_wo.tenant_id, parent_workorder=child_wo, archived=False)
        .values_list('ERP_id', flat=True))
    if grandchildren:
        raise ValueError(f"Cannot undo split: {child_wo.ERP_id} was split again "
                         f"({', '.join(grandchildren)}) — undo that first.")
    # An ended child, or one whose units have left the work, isn't undone: the units
    # would come back onto the parent shipped or scrapped (round 4, 5) — the split's own
    # rule (_select_parts_for_split: LEFT_THE_WORK).
    if child_wo.is_ended:
        raise ValueError(f"Cannot undo split: {child_wo.ERP_id} is "
                         f"{child_wo.get_workorder_status_display().lower()}.")
    from Tracker.services.mes.parts import LEFT_THE_WORK, left_the_work_refusal
    gone = [p for p in Parts.unscoped.live().filter(tenant_id=child_wo.tenant_id, work_order=child_wo)
            if p.part_status in LEFT_THE_WORK]
    if gone:
        raise ValueError("Cannot undo split: " + " ".join(
            left_the_work_refusal(p, "returned to the parent") for p in gone))
    # Back onto an order that has ended, the units would sit on a closed job nothing picks
    # up; off a held child they'd escape its hold (shop-floor round 3, 4). start_refusal is
    # the one rule for both.
    if parent_wo.is_ended:
        raise ValueError(f"Cannot undo split: {start_refusal(parent_wo)} Reopen "
                         f"{parent_wo.ERP_id} first.")
    if child_wo.workorder_status == WorkOrderStatus.ON_HOLD:
        raise ValueError(f"Cannot undo split: {start_refusal(child_wo)}".replace(
            "before starting work", "before undoing the split"))

    with transaction.atomic():
        from Tracker.models import ProcessStep
        now = timezone.now()
        # live-ok: every unit returns with the undo, deleted ones too.
        child_parts = list(Parts.unscoped.filter(
            tenant_id=child_wo.tenant_id, work_order=child_wo))

        # MES rule: a split is reversible only while the split-off units are UNTOUCHED.
        # A REWORK split reroutes parts onto a DIFFERENT process; once a part has been
        # worked there, its current step is foreign to the parent's routing and can't be
        # cleanly restored (cross-routing step identity doesn't transfer). Refuse the undo
        # rather than fabricate a position — the shop should complete the rework and rejoin,
        # or disposition those parts. (QUANTITY/OPERATION splits keep parent-process steps;
        # an untouched REWORK part, still PENDING at the child's first step with no visit
        # opened, returns unstarted to the parent's first step; both pass.)
        parent_step_ids = set(
            ProcessStep.objects.filter(process=parent_wo.process)
            .values_list('step_id', flat=True)
        )
        # Untouched on the child's routing: still PENDING at the step it was placed at,
        # with no visit opened there (a rework split places its units at the child's
        # first step).
        # Opened = actually started, `_started_part_ids`' rule: a refused start's PENDING
        # arrival visit isn't work (shop-floor close-out 2026-12-09, sibling of 7).
        from django.db.models import Q
        from Tracker.models import StepExecution
        opened = set(StepExecution.objects.filter(  # tenant-safe: FK-correlated to the child's parts
            part__in=child_parts)
            .filter(Q(started_at__isnull=False) | Q(status__in=('IN_PROGRESS', 'COMPLETED')))
            .values_list('part_id', 'step_id'))
        foreign = [p for p in child_parts
                   if p.step_id is not None and p.step_id not in parent_step_ids]
        worked = [p for p in foreign
                  if p.part_status != PartsStatus.PENDING or (p.pk, p.step_id) in opened]
        if worked:
            raise ValueError(
                f"Cannot undo split: {len(worked)} part(s) have been worked in the child "
                f"work order's routing (e.g. {worked[0].ERP_id}). Complete the rework and "
                f"rejoin, or disposition those parts, instead of undoing the split."
            )

        # Per-instance save() so django-auditlog logs each part's return to the parent
        # (bulk .update() would bypass the signal and leave the move untraced).
        from Tracker.services.mes.parts import place_part_at_step
        parent_first = (parent_wo.process.get_entry_process_step()   # the route's start
                        if parent_wo.process_id else None)
        for p in child_parts:
            p.work_order = parent_wo
            p.updated_at = now
            fields = ['work_order', 'updated_at']
            if p.split_from_lot:
                p.split_from_lot = False   # back in the parent cohort
                fields.append('split_from_lot')
            p.save(update_fields=fields)
            if p in foreign and parent_first is not None:
                # An untouched rework unit goes back unstarted, at the parent's first step.
                place_part_at_step(p, parent_first.step, user=actor,
                                   reason=f"Split onto {child_wo.ERP_id} undone")

        # The component shares the split gave it go back to their component orders
        # (_split_pegged_components' reverse).
        for share in WorkOrder.objects.live().filter(  # tenant-safe: .objects auto-scopes
                pegged_to_workorder=child_wo, parent_workorder__isnull=False):
            undo_split(share, actor)

        child_wo.archived = True
        child_wo.save(update_fields=['archived', 'updated_at'])
        # Its units are the parent's to make again (round 4, 3).
        parent_wo.quantity = (parent_wo.quantity or 0) + (child_wo.quantity or 0)
        if parent_wo.target_good_quantity is not None:   # and its good-unit target (split_work_order)
            if child_wo.split_target_taken is not None:
                # Exactly what the split took — units added to the child since are added
                # quantity, not order quantity.
                parent_wo.target_good_quantity += child_wo.split_target_taken
            else:
                # An older split: by what the child owed, its target where it has one.
                parent_wo.target_good_quantity += child_wo.good_target
        parent_wo.save(update_fields=['quantity', 'target_good_quantity', 'updated_at'])
        status_from_units(parent_wo)
        from Tracker.services.scheduling.staleness import mark_active_schedule_stale
        mark_active_schedule_stale(parent_wo.tenant_id)   # units moved back: the plan changed
        # The parent's units changed hands (round 3, 3), and a lot staged on the child may
        # now be whole on the parent (round 3, 2).
        from Tracker.services.mes.parts import recheck_work_order_completion
        recheck_work_order_completion(parent_wo)
        move_staged_lots_on(parent_wo, actor)

    return parent_wo
