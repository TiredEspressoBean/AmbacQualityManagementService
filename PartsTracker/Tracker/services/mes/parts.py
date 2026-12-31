"""
Parts aggregate services.

State-machine operations for the Parts model. Model methods delegate here
so step advancement, rollback, and work-order cascade logic live in one place.
"""
from __future__ import annotations

import logging
from dataclasses import dataclass
from uuid import UUID

from django.db import transaction
from django.utils import timezone

logger = logging.getLogger(__name__)

from Tracker.models.mes_lite import (
    EdgeType,
    Parts,
    PartsStatus,
    StepEdge,
    StepExecution,
    WorkOrderStatus,
)
from Tracker.models import part_status_meaning as status_meaning
from Tracker.services.core.clock import tenant_today
from Tracker.services.mes.sampling_applier import SamplingFallbackApplier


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


def _get_operator_for_step(part: Parts, step, visit_number: int):
    """Who a new visit to ``step`` is assigned to, by the step's revisit rule.
    Returns a User, or None (unassigned: anyone can pick it up).

    The rule is about a part coming *back* to a step (a rework loop): SAME hands the
    revisit to whoever worked the step on the part's previous visit. A first visit is
    unassigned whatever the rule. DIFFERENT / ROLE leave it unassigned — whether they
    should be enforced at start/claim is undecided (2026-11-04).

    Choices are uppercase (ANY / SAME / DIFFERENT / ROLE); this compared lowercase,
    so SAME never took effect."""
    if visit_number <= 1 or (step.revisit_assignment or 'ANY').upper() != 'SAME':
        return None
    last = (StepExecution.objects.filter(part=part, step=step, status='COMPLETED')  # tenant-safe: scoped by the part FK
            .exclude(completed_by__isnull=True)
            .select_related('completed_by').order_by('-exited_at').first())
    return last.completed_by if last else None


def arrival_visit(part, step):
    """The PENDING visit a part gets on arriving at `step`: the next visit number (the
    step's executions locked while it's read), the operator the revisit rule assigns,
    its substep sampling decisions and its planned machine. Shared by advancement and
    by a refused start on a part that never got one (Add Parts places parts at their
    first step without a visit; scheduling review item 11)."""
    visit_number = StepExecution.get_visit_count_for_update(part, step) + 1
    new_exec = open_visit(
        part=part,
        step=step,
        visit_number=visit_number,
        assigned_to=_get_operator_for_step(part, step, visit_number),
        status='PENDING',
    )
    _stamp_production_equipment(new_exec)
    return new_exec


def arrival_cause(part, step_id) -> str:
    """Why a part arriving at a step (opened in the ordinary way) is there: a first visit
    is NORMAL; a revisit carries on whatever sent the part back — the cause of the visit
    it is leaving (a rollback's redo is part of the correction, re-inspection after rework
    part of the rework) — and a plain routing loop back is REWORK. Blank when the visit
    it is leaving predates the record."""
    O = StepExecution.OpenedBy
    visits = (StepExecution.objects  # tenant-safe: scoped by the part FK
              .filter(part=part, archived=False))
    if not visits.filter(step_id=step_id).exists():
        return O.NORMAL
    leaving = visits.order_by('-entered_at').first()
    if leaving.opened_by_cause in (O.ROLLBACK, O.REWORK, O.CORRECTION, ''):
        return leaving.opened_by_cause
    return O.REWORK


def open_visit(**fields) -> StepExecution:
    """Open a visit (StepExecution) — the one way one is created. Its substeps' sampling
    decisions are made as it opens: a visit opened without them read every rule-sampled
    substep as DESELECTED, so on a first-step batch no unit was ever inspected (start_load
    and add_parts_to_batch; DWI hunt 2026-12-09, O1). A visit with no part (a receiving
    lot's, a shipment's) has none to make. `test_dwi_hunt_1209` fails on a bare create
    elsewhere.

    `opened_by_cause` (StepExecution.OpenedBy) says why it opened: callers that know
    (a rollback, a rework routing, a correction) pass it; otherwise arrival_cause
    records it."""
    if 'opened_by_cause' not in fields:
        part = fields.get('part')
        step_id = fields.get('step_id') or getattr(fields.get('step'), 'pk', None)
        fields['opened_by_cause'] = (arrival_cause(part, step_id) if part is not None
                                     else StepExecution.OpenedBy.NORMAL)
    new_exec = StepExecution.objects.create(**fields)  # tenant-safe: callers pass tenant; open-visit-ok: this is the one place
    from Tracker.services.dwi.sampling_decisions import evaluate_substep_sampling
    evaluate_substep_sampling(new_exec)
    return new_exec


def _stamp_production_equipment(execution) -> None:
    """Attribute the step's production machine to a freshly-created execution as a
    PRODUCTION `StepExecutionEquipment` link — the as-built equipment record (plan
    #1, wiring #1).

    Source order:
      1. The highest-priority authored `StepEquipmentAffinity` (dialed_in > preferred).
      2. Fallback: the machine the live solver schedule assigned to this exact
         part+step (`ScheduledTask.machine` on the active `ScheduleResult`). Without
         this, a solver-chosen machine on a step with no *authored* single machine
         never lands in the as-built record, leaving the as-built equipment strip
         empty for the (common) case where the schedule — not authoring — picks the
         machine. Feeds genealogy / as-built.

    No-op when neither source yields a machine — the operator (DWI) sets the PRODUCTION
    link then. Run again (a load re-stamps its visits after a re-solve), the newly planned
    machine replaces the old one (equipment.set_production_machine): a visit has one.
    """
    from Tracker.services.mes.equipment import set_production_machine
    set_production_machine(execution, planned_production_machine(execution.step_id, execution.part_id))


def planned_production_machine(step_id, part_id):
    """The machine a visit of `part_id` to `step_id` runs on before anyone records one:
    what the live schedule assigned to this part+step (the solver may have moved it off
    the authored machine), else the step's authored machine — dialed-in, else
    preferred, by name. Deterministic. None when neither says (gate review
    2026-11-11: the start gates judge the machine actually planned)."""
    if part_id is not None:
        # "Live" is the current solve's slot for this part and step: the newest active,
        # committed schedule, and not one marked stale since — a stale slot doesn't beat
        # authoring (lead sign-off 2026-11-11).
        # tenant-safe: .objects auto-scopes to the current tenant.
        from Tracker.models import ScheduledTask, ScheduleResult
        current = (ScheduleResult.objects
                   .filter(archived=False, is_active=True, is_draft=False)
                   .order_by('-created_at').first())
        if current is not None and not current.is_stale:
            task = (
                ScheduledTask.objects
                .filter(archived=False, schedule=current, part_id=part_id, step_id=step_id,
                        machine__isnull=False)
                .select_related('machine')
                .order_by('-start_time')
                .first()
            )
            if task is not None:
                return task.machine
    return authored_machine(step_id)


def authored_machine(step_id):
    """The step's authored machine to run on when no fresh plan says: the first
    dialed-in / preferred one that can run work now, else the first of them so the
    start gate refuses with its real reason. A machine leaving service marks the plan
    stale; falling back to that same machine refused every start at the step
    (scheduling review 2026-11-13). ELIGIBLE machines are a candidate set, not an
    authored default: an eligible-only step has none, and the operator picks at Start
    Work."""
    from Tracker.services.mes.gates import machine_refusal
    preferred = production_machines(step_id, preferred_only=True)
    for m in preferred:
        if machine_refusal(m) is None:
            return m
    return preferred[0] if preferred else None


def production_machines(step_id, *, preferred_only=False) -> list:
    """The step's authored production machines, best first: dialed-in, then preferred,
    then (unless `preferred_only`) eligible — each by name. Tooling the step names is
    left out: a tool isn't the machine a step runs on (tool_life.py)."""
    from Tracker.models import StepEquipmentAffinity
    from Tracker.services.life_tracking.tool_life import is_tooling, life_limited_type_ids
    aff = StepEquipmentAffinity.Affinity
    rank = {aff.DIALED_IN: 0, aff.PREFERRED: 1, aff.ELIGIBLE: 2}
    wanted = [aff.DIALED_IN, aff.PREFERRED] + ([] if preferred_only else [aff.ELIGIBLE])
    links = list(StepEquipmentAffinity.objects.filter(  # tenant-safe: .objects auto-scopes
        archived=False, step_id=step_id, affinity__in=wanted).select_related('equipment'))
    if not links:
        return []
    limited = life_limited_type_ids()
    links = [l for l in links if not is_tooling(l.equipment, limited)]
    links.sort(key=lambda l: (rank.get(l.affinity, 9), l.equipment.name))
    return [l.equipment for l in links]


def _cascade_work_order_completion(part: Parts) -> None:
    """Convenience entry point for Parts-side callers — see _cascade_work_order_completion_for_subject.

    Every way a unit ends comes through here, so a customer return follows its unit here
    too (services/qms/customer_return.follow; no-op for other parts)."""
    from Tracker.services.qms.customer_return import follow
    follow(part)
    _cascade_work_order_completion_for_subject(part.work_order, by_part=part)


# What "ended" means for an ORDINARY part — unchanged by the core-as-part work. A reman
# core's part is judged by its reman stage instead (`core_part.ENDED_STAGES`).
# The table's (part_status_meaning): INSTALLED was missing from the hand-kept copy.
_ENDED_PART_STATUSES = status_meaning.ENDED

# A unit that has LEFT the work — gone to the customer, sent back unrepaired, scrapped,
# cancelled, taken apart. Nothing moves it or sends it to rework in place; a shipped one
# comes back through Receive return… (walk 2026-11-30). Finished-but-here units
# (COMPLETED, stock, awaiting pickup) aren't in it.
LEFT_THE_WORK = status_meaning.LEFT_THE_WORK


def left_the_work_refusal(part, doing: str) -> str:
    back = (" — receive it as a customer return."
            if part.part_status in status_meaning.AT_THE_CUSTOMER else ".")
    return f"{part.ERP_id} is {part.get_part_status_display()}; it can't be {doing}{back}"


def _part_has_ended(part) -> bool:
    from Tracker.services.reman.core_part import ENDED_STAGES
    from Tracker.services.reman.core_steps import core_of
    core = core_of(part)
    if core is not None:
        return core.status in ENDED_STAGES
    return part.part_status in _ENDED_PART_STATUSES


def _cascade_work_order_completion_for_subject(wo, by_part=None) -> None:
    """
    WorkOrder completion cascade.

    A WO is complete when every part on it has ended. A reman core is a part too
    (Documents/CORE_AS_PART_DESIGN.md), so there is one list to check, but "ended"
    is read differently for a core: by its reman stage, not its part status — a core
    rebuilt or declined has ended its order's work even while it waits to go back.
    Ordinary parts are judged exactly as before. (This used to run a separate cores
    branch that closed an order once its cores were DISASSEMBLED — closing a
    repair-and-return order before the rebuild it was opened for.)

    An order already COMPLETED or CANCELLED is left alone: running again — as it does
    when a core goes on from REBUILT to RETURNED — must not move its completion date.
    Its customer order is asked again (recheck_order): a unit ending after the close
    may change what the line is owed.

    Scrapped and cancelled units count as ended. When none was built — every unit
    scrapped or cancelled — the WO is CANCELLED (user ruling 2026-12-08: scrapped plus
    cancelled read COMPLETED, and its order read fulfilled); otherwise COMPLETED.

    A deleted (archived) unit isn't one of its units: one never ended blocked the order
    completing for good (shop-floor hunt 2026-12-08, K).
    """
    if not wo:
        return
    if wo.is_ended:
        # An ended job covers only the good units it delivered (12/30): a finished unit
        # scrapped after the close leaves its line owing one, so the order is asked again.
        if wo.related_order_id:
            from Tracker.services.mes.work_order import recheck_order
            recheck_order(wo.related_order)
        return

    parts = list(wo.parts.live().select_related('core_role'))
    if not parts:
        return
    if not all(_part_has_ended(p) for p in parts):
        return

    ending = (WorkOrderStatus.CANCELLED if all(p.part_status in status_meaning.DISCARDED for p in parts)
              else WorkOrderStatus.COMPLETED)
    wo.true_completion = tenant_today(wo.tenant)
    # Which unit's ending closed it: in the order's history (the save is audited), and
    # how reopening that unit knows to reopen the order (services/reman/core.reopen_core).
    wo.auto_closed_by = by_part
    # Ended the one way (work_order.end_work_order): what's still picked and never drawn
    # released (E4), an open hold cleared, its customer order completed if last.
    from Tracker.services.mes.work_order import end_work_order
    end_work_order(wo, ending, None, "its last unit ended",
                   fields=['true_completion', 'auto_closed_by'])


def recheck_work_order_completion(wo) -> None:
    """Re-check whether `wo` is complete now that its units changed hands — the one call
    for every path that moves units on or off an order (a split, its undo, a short-close
    move, a component fitted or taken out). Only a unit's ending ran the cascade, so an
    order left with nothing but ended units after a split stayed open for good
    (shop-floor round 3, 3). No unit's ending closed it, so nothing is stamped closer."""
    _cascade_work_order_completion_for_subject(wo, by_part=None)


def order_its_ending_closed(part, *, label: str | None = None):
    """`part`'s work order when it is closed (completed or cancelled), whoever closed it —
    this unit's ending, another unit's, a short-close: a unit put back to work on a closed
    order is work nothing can pick up, so putting it back reopens the order (user ruling
    2026-12-16, B; it used to be refused unless this unit's ending closed it). None when
    the order is open (or there is none). The one rule every "put a record back to work"
    path reads: a reopened core, a corrected decision, rework of a finished unit (D)."""
    wo = part.work_order if part is not None and part.work_order_id else None
    if wo is None or not wo.is_ended:
        return None
    return wo


def put_back_to_work(part, user, reason: str, *, reopen: bool = True,
                     cause: str = StepExecution.OpenedBy.CORRECTION) -> dict | None:
    """`part` goes back to work at its step — the one way every "put a record back"
    path does it (pattern search 12/17): a corrected decision, an undone return, a voided
    shipment, a reopened core. The order it stands on reopens if closed
    (order_its_ending_closed / reopen_order_closed_by; `reopen=False` when the caller
    restores that itself), and a PENDING visit opens at its step unless one is open —
    without it the unit dropped out of the queue and a rollback refused it (a reopened
    core). The visit records why it opened (`cause`). Returns what the reopened order was
    (restore_order's record), or None."""
    reopened = None
    if reopen:
        wo = order_its_ending_closed(part)
        if wo is not None:
            reopened = reopen_order_closed_by(part, wo, user, reason)
    if part.step_id and StepExecution.get_current_execution(part) is None:
        open_visit(part=part, step=part.step, status='PENDING',
                   visit_number=StepExecution.get_visit_count_for_update(part, part.step) + 1,
                   opened_by_cause=cause)
    return reopened


def reopen_order_closed_by(part, wo, user, reason: str, *, label: str | None = None) -> dict:
    """Reopen `wo` (order_its_ending_closed) for `part`, put back to work, recording who
    and why as an edit of its status. A short-closed order is reopened the way a mistaken
    short-close is (work_order.reopen_short_closed): the quantity the close gave back to its
    order line is taken back, so the shortfall isn't planned twice — once on the line, once
    on this order (shop-floor round 3, #5). Either way its customer order, completed by it,
    is back in progress. Returns what both were, for restore_order to put back exactly."""
    from django.contrib.contenttypes.models import ContentType
    from Tracker.models import OrdersStatus, RecordEdit, WorkOrder
    order = wo.related_order if wo.related_order_id else None
    was = {'id': str(wo.id), 'status': wo.workorder_status,
           'true_completion': wo.true_completion.isoformat() if wo.true_completion else None,
           'auto_closed_by': str(wo.auto_closed_by_id) if wo.auto_closed_by_id else None,
           'short_closed': bool(wo.short_closed),
           'short_close_returned_quantity': wo.short_close_returned_quantity,
           'order_id': str(order.pk) if order is not None else None,
           'order_status': order.order_status if order is not None else None}
    if wo.short_closed:
        from Tracker.services.mes.work_order import reopen_short_closed
        reopen_short_closed(wo, user=user, reason=f"Reopened with {label or part.ERP_id}, put "
                                                  f"back to work: {reason}")
        WorkOrder.objects.filter(pk=wo.pk).update(auto_closed_by=None)  # tenant-safe: by pk
        wo.refresh_from_db()
        part.work_order = wo
        return was
    RecordEdit.objects.create(
        tenant=wo.tenant, content_type=ContentType.objects.get_for_model(WorkOrder),
        object_id=wo.id, field_name='workorder_status', old_value=wo.workorder_status,
        new_value=WorkOrderStatus.IN_PROGRESS, edited_by=user,
        reason=f"Reopened with {label or part.ERP_id}, put back to work: {reason}")
    wo.workorder_status = WorkOrderStatus.IN_PROGRESS
    wo.true_completion = None
    wo.auto_closed_by = None
    wo.save(update_fields=['workorder_status', 'true_completion', 'auto_closed_by'])
    # Its order reads its status again. A job reopened isn't new demand: an order someone
    # completed by hand stays as they set it (recheck_order).
    from Tracker.services.mes.work_order import recheck_order
    recheck_order(order)
    part.work_order = wo  # the part's cached order is the reopened one
    return was


def restore_order(was: dict, user, reason: str) -> None:
    """Put back what reopen_order_closed_by reopened (`was`, what it returned) — a
    corrected rework decision undoing its reopen: the work order closed again as it was
    (short-closed with its returned quantity, when it had been), and its customer order
    back to the status it had. The pair is symmetric. Left alone if anything has closed
    or changed the work order since. Recorded as an edit of its status."""
    from django.contrib.contenttypes.models import ContentType
    from django.utils.dateparse import parse_date
    from Tracker.models import Orders, RecordEdit, WorkOrder
    wo = WorkOrder.objects.filter(pk=was['id']).first()  # tenant-safe: .objects auto-scopes
    if wo is None or wo.workorder_status != WorkOrderStatus.IN_PROGRESS:
        return
    RecordEdit.objects.create(
        tenant=wo.tenant, content_type=ContentType.objects.get_for_model(WorkOrder),
        object_id=wo.id, field_name='workorder_status', old_value=wo.workorder_status,
        new_value=was['status'], edited_by=user, reason=f"Closed again as it was: {reason}")
    wo.workorder_status = was['status']
    wo.true_completion = parse_date(was['true_completion']) if was.get('true_completion') else None
    wo.auto_closed_by_id = was.get('auto_closed_by')
    wo.short_closed = bool(was.get('short_closed'))
    wo.short_close_returned_quantity = was.get('short_close_returned_quantity') or 0
    wo.save(update_fields=['workorder_status', 'true_completion', 'auto_closed_by', 'short_closed',
                           'short_close_returned_quantity'])
    if was.get('order_id'):
        # Read again from its lines and work (recheck_order), not put back from the
        # snapshot: anything that changed its demand meanwhile counts.
        from Tracker.services.mes.work_order import recheck_order
        recheck_order(Orders.objects.filter(pk=was['order_id']).first())  # tenant-safe: .objects auto-scopes


def _log_bulk_part_moves(parts, before: dict, actor) -> None:
    """One audit-log entry per part a lot move changed with bulk_update — which skips
    save(), so the audit log (save-driven) recorded nothing for the lot-mates that rode
    along (user ruling 2026-11-30: every status change leaves a per-part record). One
    insert for the whole lot, in the move's own transaction; the shape the audit log
    writes for a save, with the step and status before and after."""
    from auditlog.cid import get_cid
    from auditlog.models import LogEntry
    from django.contrib.contenttypes.models import ContentType
    if not parts:
        return
    ct = ContentType.objects.get_for_model(Parts)
    cid = get_cid()
    entries = []
    for p in parts:
        old_step, old_status = before.get(p.pk, (None, None))
        changes = {}
        if old_step != p.step_id:
            changes['step'] = [str(old_step) if old_step else 'None', str(p.step_id)]
        if old_status != p.part_status:
            changes['part_status'] = [str(old_status), str(p.part_status)]
        if changes:
            entries.append(LogEntry(
                content_type=ct, object_pk=str(p.pk), object_repr=str(p)[:200],
                action=LogEntry.Action.UPDATE, changes=changes,
                actor=actor if getattr(actor, 'is_authenticated', False) else None, cid=cid))
    from Tracker.services.core.audit_visibility import stamp_entries
    stamp_entries(entries)   # bulk_create skips the pre_save stamp
    LogEntry.objects.bulk_create(entries)


def _consume_step_material(part, step, operator) -> None:
    """Record the BOM material this step consumed. Never raises — see
    `services/mes/consumption.py` for why consumption doesn't gate advancement.

    Idempotent within one visit: a part that re-enters a step on a rework loop
    consumes again (it really does use more material), but re-running the advance for
    the same visit must not double-draw. The current execution's `entered_at` bounds
    the visit.

    A part that was never *advanced into* its current step has no execution to bound
    — a freshly created part sitting on step 1, which is the common case for a new
    work order. There the guard falls back to "has this part ever drawn here", which
    is safe precisely because re-entry via rework DOES create an execution
    (`advance_part_step` opens one on entry), so the strict form can't suppress a
    legitimate second draw.
    """
    from Tracker.models import MaterialUsage, StepExecution
    from Tracker.services.mes.consumption import consume_for_step_safely

    if operator is None or step is None:
        return
    drawn_here = MaterialUsage.objects.filter(part=part, step=step)
    execution = StepExecution.get_current_execution(part)
    if execution is not None and execution.entered_at is not None:
        drawn_here = drawn_here.filter(consumed_at__gte=execution.entered_at)
    if drawn_here.exists():
        return
    consume_for_step_safely(part, step, operator)


def _escalation_into(part, dest):
    """(capped step, visits) when `part` reaches `dest` because a step's visit cap sent it
    there along an escalation route — read from its own record, as
    Parts._check_cycle_limit decided it — else None."""
    from Tracker.models import EdgeType, StepEdge
    from Tracker.services.qms.mrb import extra_visits
    process = part.work_order.process if part.work_order_id else None
    if process is None or dest is None:
        return None
    for edge in (StepEdge.objects  # tenant-safe: FK-correlated to the part's own process
                 .filter(process=process, to_step=dest, edge_type=EdgeType.ESCALATION)
                 .select_related('from_step')):
        capped = edge.from_step
        if capped.max_visits is None:
            continue
        visits = StepExecution.get_attempt_count(part, capped)
        if visits >= capped.max_visits + extra_visits(part, capped):
            return capped, visits
    return None


def advance_part_step(
    part: Parts, operator=None, decision_result=None, skip_gate_check: bool = False,
    decided_by=None, finish_held: bool = False, _resume_after_hold: bool = False,
) -> str:
    """
    Advance part to next step using workflow engine logic.

    Supports:
    - Linear flow (legacy order+1)
    - Decision branching (qa_result, measurement, manual)
    - Cycle limits with escalation
    - StepExecution lifecycle tracking
    - Batch advancement for work orders

    Args:
        part: Parts instance to advance.
        operator: User who performed the transition. If None, logged as system/automated.
        decision_result: For decision points — 'PASS', 'FAIL', 'DEFAULT', 'ALTERNATE',
            or a measurement value.
        skip_gate_check: When True, skip the per-part `can_advance_from_step`
            gate. Set only by callers (the lot-cohesion engine) that have
            ALREADY gated this part — avoids re-running the gate, the dominant
            cost when advancing a large cohort (3d). Direct callers leave False.
        finish_held: The operator's completion (the lot engine). A part on hold has its
            visit finished as normal but stays ON_HOLD at its step; every other mover
            is refused (user ruling 2026-11-30). Release carries it on from there.
        decided_by: Who *authorized* the transition, when that differs from who
            was at the keyboard. Under a co-signature — a lead resolving a
            MANUAL decision at an operator's station — the authorizer chose the
            branch but the *operator* performed the move and keeps the work.
            Pass the authorizer here and the operator as `operator`: the
            transition log records `operator` as the performer (consistent with
            its documented meaning) and `authorized_by` as the lead, while the
            next StepExecution stays assigned to `operator`. Defaults to None,
            so single-actor callers log `authorized_by=None` and are unaffected.

    Returns:
        "completed"    — terminal/final step reached
        "marked_ready" — waiting for other parts in batch
        "advanced"     — step advanced
        "escalated"    — routed to escalation due to cycle limit
        "held"         — on hold: its visit finished, the part stays where it is

    Raises:
        ValueError: If step advancement is blocked by validation requirements.
        ValidationError: The unit is a core waiting on the customer's authorisation.
    """
    from Tracker.models.qms import StepTransitionLog

    if part.part_status in LEFT_THE_WORK:
        raise ValueError(left_the_work_refusal(part, "moved on"))
    if not part.step or not part.part_type:
        raise ValueError("Current step or part type is missing.")
    # Nothing moves on an order that's on hold — here, the lowest mover, so every path
    # inherits it: force advance went straight here and moved units on a held order
    # (shop-floor round 2, 2026-12-08). An ended order is the lot engine's to refuse
    # (movement_frozen): a correction can reopen a unit on one (reman).
    from Tracker.models import WorkOrderStatus
    from Tracker.services.mes.advancement import movement_frozen
    if part.work_order is not None and part.work_order.workorder_status == WorkOrderStatus.ON_HOLD:
        raise ValueError(f"{movement_frozen(part.work_order)} — nothing moves on it until "
                         "its hold is cleared.")

    # A hold is cleared by Release and nothing else (user ruling 2026-11-30): the
    # operator's completion finishes the visit and leaves the part held; any other mover
    # (force advance, MRB, a decision's routing…) is refused before anything is written.
    held = not _resume_after_hold and is_held_by_hand(part)
    if held and not finish_held:
        raise ValueError(on_hold_refusal(part))

    # Reman hooks (services/reman/core_steps.py) — each a no-op for a part that plays no
    # core role. A core finishing its first step having never been "started" still
    # begins its teardown.
    from Tracker.services.reman import core_steps as reman
    # A unit parked for the customer's authorisation does not move (see assert_workable).
    reman.assert_workable(part)
    reman.on_step_started(part, operator)

    # The transition log records the *performer* as `operator` (consistent
    # meaning) and the co-signing authorizer, if any, as `authorized_by`. When
    # nobody co-signed (decided_by is None, or the authorizer IS the operator),
    # authorized_by is null — identical to the pre-co-sign behaviour.
    authorizer = decided_by if (decided_by is not None and decided_by != operator) else None

    # 2e: remember whether the part is leaving a rework step, so a successful
    # advance (rework + re-inspection passed) can auto-close its open disposition.
    leaving_rework_step = (part.step.step_type == 'REWORK'
                           or is_at_rework_destination(part))
    leaving_step = part.step  # for a fail edge into an MRB hold: the check that failed

    current_execution = StepExecution.get_current_execution(part)

    # Gated whether or not the unit has a visit recorded: one placed at the step (or a
    # new order's unit nobody opened) has done nothing there, and the step's gates
    # hold it as they would an opened unit with nothing recorded. It used to skip
    # every gate (walk 2026-11-24, user ruling).
    if not skip_gate_check and part.work_order:
        # A person moving this unit on records its work here (shipping, a return
        # accepted, a force advance); the engine passes skip_gate_check instead.
        can_advance, blockers = part.step.can_advance_from_step(
            current_execution,
            part.work_order,
            part=part,
            acted=True,
        )
        from Tracker.services.qms.first_piece import note_ready_for_buyoff
        note_ready_for_buyoff(current_execution, blockers)   # only the buy-off holds it: the hand-off
        if not can_advance:
            raise ValueError(f"Cannot advance: {', '.join(blockers)}")
    # An unanswered "used?" question on an optional part is a release blocker
    # (gates.release_blockers), so every path that gates the release meets it — the
    # operator's Complete gates before it calls here with skip_gate_check.

    # A reman check with Repair nodes routes inside get_next_step (repair_routing):
    # every op on the main line runs, and a repair is a branch the unit takes or not.
    # Resolved before anything is written: it refuses (ValueError) when a visit cap is
    # reached with no escalation route, and that must leave the part untouched.
    #
    # A unit staged at a lot step (READY, its visit closed) was routed when its visit
    # finished: it moves by that recorded next step, never re-decides. Re-deciding with no
    # result asked a MANUAL decision step for a decision ("Manual decision required" —
    # blocking a hold's clear and a Release), and overrode the routing a QA result or a
    # gate had already made (shop-floor round 2, 2026-12-08).
    recorded = None
    if current_execution is None and part.part_status == PartsStatus.READY_FOR_NEXT_STEP:
        staged = (StepExecution.objects  # tenant-safe: keyed to an in-tenant part
                  .completed().filter(part=part, step=part.step, next_step__isnull=False)
                  .select_related('next_step').order_by('-visit_number').first())
        recorded = staged.next_step if staged else None
    next_step = recorded or part.get_next_step(decision_result)

    if current_execution:
        # The release went through: log each gate it was cleared on (passed, or the
        # approved bypass that cleared it) — services/mes/gates.py.
        if part.work_order:
            from Tracker.services.mes.gates import record_release
            record_release(current_execution, part.work_order, by=operator)
        current_execution.exited_at = timezone.now()
        # Who did the work, not who moved the part on: a QA sign-off, an override
        # approval, a batch seal, a split, auto-advance or a cohort's Complete step all
        # pass whoever *triggered* the move, which named the signer as operator of work
        # someone else did (traveler, day recap). The visit's holder did it; the trigger
        # only stands in when nobody held it. The mover is on the StepTransitionLog.
        current_execution.completed_by = current_execution.assigned_to or operator
        current_execution.status = 'COMPLETED'
        current_execution.decision_result = str(decision_result) if decision_result else ''
        from Tracker.services.life_tracking.tool_life import on_complete as tools_on_complete
        tools_on_complete(current_execution)  # its tools accrue the run's hours

    # Draw the material this step consumes, now that the step is done. Hooked to the
    # step the part is LEAVING (not the one it enters) because that's the work that
    # actually used it. Deliberately after the gate check and execution close, and
    # deliberately un-raising: bookkeeping must never strand a finished part.
    if not _resume_after_hold:   # drawn when the visit finished, before its hold's release
        _consume_step_material(part, part.step, operator)

    if held:
        # Done here, and held here. The visit keeps where it would have gone; Release
        # carries the part on from it (part_status.release_part).
        if current_execution:
            current_execution.next_step = next_step
            current_execution.save()
        return "held"

    if next_step is None:
        # Preserve HELD statuses at the terminal boundary. A QUARANTINED or
        # REWORK-in-flight part reaching a terminal step shouldn't be
        # silently marked COMPLETED/SHIPPED; the terminal marking should
        # happen only after the hold is resolved (by an explicit
        # disposition — SCRAP for terminal, REWORK back into flow).
        reworked = finishes_rework(part, leaving_rework_step)
        if reman.finish_route(part, operator):
            # A core ended its teardown or rebuild; its part status was derived from
            # the new stage and must not be overwritten by the step's terminal status.
            pass
        elif part.part_status not in HELD_PART_STATUSES or reworked:
            if part.step.is_terminal:
                # Keyed as Steps.TERMINAL_STATUS_CHOICES stores them (upper case). The
                # map was lower-case, so every terminal step fell through to COMPLETED
                # and a Ship step never produced SHIPPED.
                status_map = {
                    'COMPLETED': PartsStatus.COMPLETED,
                    'SHIPPED': PartsStatus.SHIPPED,
                    'STOCK': PartsStatus.IN_STOCK,
                    'SCRAPPED': PartsStatus.SCRAPPED,
                    'RETURNED': PartsStatus.CANCELLED,
                    'AWAITING_PICKUP': PartsStatus.AWAITING_PICKUP,
                    'CORE_BANKED': PartsStatus.CORE_BANKED,
                    'RMA_CLOSED': PartsStatus.RMA_CLOSED,
                }
                part.part_status = status_map.get(
                    (part.step.terminal_status or '').upper(),
                    PartsStatus.COMPLETED,
                )
            else:
                part.part_status = PartsStatus.COMPLETED

        if current_execution:
            current_execution.save()

        part.save()

        StepTransitionLog.objects.create(part=part, step=part.step, operator=operator)

        if reworked:
            # The rework routed to the route's last step is done: its disposition closes,
            # as on the other two paths (rework_done counts the completed visit there).
            _close_open_rework_disposition(part, operator)

        _cascade_work_order_completion(part)

        return "completed"

    # Check if next step is via an alternate or escalation edge
    was_escalated = False
    if part.step.is_decision_point or part.step.max_visits:
        process = part.work_order.process if part.work_order else None
        if process:
            # A planned repair (an edge to a Repair node) is not a rework escalation.
            alt_edge = StepEdge.objects.filter(
                process=process, from_step=part.step, edge_type=EdgeType.ALTERNATE,
                to_step__repair_code__isnull=True,
            ).first()
            esc_edge = StepEdge.objects.filter(
                process=process, from_step=part.step, edge_type=EdgeType.ESCALATION
            ).first()
            was_escalated = (
                (alt_edge and alt_edge.to_step == next_step) or
                (esc_edge and esc_edge.to_step == next_step)
            )

    if current_execution:
        current_execution.next_step = next_step
        current_execution.save()

    # A part split off its lot moves on its own, at a lot-moves-together step too: staged
    # there, it waited on a lot it no longer belongs to, reported "moved" (shop-floor
    # hunt 2026-12-08, L).
    if (part.work_order and getattr(part.step, 'requires_batch_completion', False)
            and not part.split_from_lot):
        # Preserve HELD statuses through batch-completion staging. A
        # QUARANTINED part in a batch shouldn't be marked READY_FOR_NEXT_STEP
        # — it's on hold pending disposition, not ready to move. Leaving a rework step,
        # though, the rework is done (the step's inspection gated it), as on the per-part
        # path below: kept REWORK_*, the units never read ready and the lot never moved
        # (P).
        if part.part_status not in HELD_PART_STATUSES or finishes_rework(part, leaving_rework_step):
            part.part_status = PartsStatus.READY_FOR_NEXT_STEP
        part.save()

        # The lot is its live cohort, as the lot advancer reads it (advancement.py 3c):
        # a terminal part left at the step (scrapped, cancelled…) is never "ready", and
        # a part split off the lot moves on its own — counting either stranded the
        # lot-mates at "marked ready" for good (hunt 2026-11-05).
        other_parts_pending = Parts.objects.live().filter(
            work_order=part.work_order,
            part_type=part.part_type,
            step=part.step,
            split_from_lot=False,
        ).exclude(part_status=PartsStatus.READY_FOR_NEXT_STEP).exclude(
            part_status__in=TERMINAL_PART_STATUSES)

        # A lot-mate still pending holds the lot — unless the step's pass threshold is met
        # (user ruling 2026-12-08: make it work). Below 1, the ready units move on once
        # enough are ready; the rest follow, as their own small group, when they finish.
        # It never could: this returned first, so the threshold was never read.
        threshold = part.step.pass_threshold
        if other_parts_pending.exists() and (threshold is None or threshold >= 1):
            return "marked_ready"

        if hasattr(part.step, 'can_advance_step') and not part.step.can_advance_step(
            work_order=part.work_order, step=part.step
        ):
            return "marked_ready"

        ready_parts = list(Parts.objects.live().filter(
            work_order=part.work_order,
            part_type=part.part_type,
            step=part.step,
            split_from_lot=False,   # a split part isn't the lot's to carry
            part_status=PartsStatus.READY_FOR_NEXT_STEP,
        ))

        # Each part goes where ITS OWN visit here routed it — the next step its
        # completion recorded. A decision step that moves its lot as a unit sent every
        # part where the last one's decision went: a pass followed a fail to rework
        # (shop-floor hunt 2026-12-08, J).
        own_next = {}
        for se in (StepExecution.objects  # tenant-safe: FK-correlated to the lot's parts
                   .filter(part__in=ready_parts, step=part.step, next_step__isnull=False)
                   .select_related('next_step').order_by('part_id', '-visit_number')):
            own_next.setdefault(se.part_id, se.next_step)
        own_next[part.pk] = next_step
        dest = {p.pk: own_next.get(p.pk, next_step) for p in ready_parts}

        transition_logs = []
        step_executions = []

        # Move the cohort first. Sampling counts the parts at the target step from the
        # database, so judging each part before its siblings' moves were saved left
        # the cohort out of the count: every-Nth never fired on a lot advance.
        before = {p.pk: (p.step_id, p.part_status) for p in ready_parts}
        for p in ready_parts:
            # arrive-ok: the cohort moves first and each is judged for sampling below
            # (apply_arrival_sampling — arrive_at_step's other half).
            p.step = dest[p.pk]
            p.part_status = PartsStatus.IN_PROGRESS
        Parts.objects.bulk_update(ready_parts, ["step", "part_status"])
        _log_bulk_part_moves(ready_parts, before, operator)

        for p in ready_parts:
            apply_arrival_sampling(p)

            to = dest[p.pk]
            transition_logs.append(StepTransitionLog(part=p, step=to, operator=operator, authorized_by=authorizer))

            # Lock the target step's executions for this part while assigning the
            # visit number — two advances converging on the same step (e.g. from
            # different source steps) would otherwise both read the same count and
            # mint duplicate visit numbers. Held until the enclosing transaction
            # commits, covering the bulk_create below.
            visit_number = StepExecution.get_visit_count_for_update(p, to) + 1
            assigned_operator = _get_operator_for_step(p, to, visit_number)
            # open-visit-ok: bulk-created below, each one's sampling evaluated right after.
            step_executions.append(StepExecution(
                part=p,
                step=to,
                visit_number=visit_number,
                assigned_to=assigned_operator,
                status='PENDING',
                opened_by_cause=arrival_cause(p, to.pk),
            ))

        Parts.objects.bulk_update(ready_parts, [
            "requires_sampling", "sampling_rule", "sampling_ruleset", "sampling_context",
        ])
        for p in ready_parts:
            reman.after_advance(p)
            if leaving_rework_step:
                # The rework passed its re-inspection: its disposition closes, as for a
                # unit leaving a rework step on its own.
                _close_open_rework_disposition(p, operator)

        # tenant-safe: each row's part / step FKs constrain it to the same tenant
        StepTransitionLog.objects.bulk_create(transition_logs)
        created_execs = StepExecution.objects.bulk_create(step_executions)

        # Phase 3: write per-substep SamplingDecision rows for each new exec.
        from Tracker.services.dwi.sampling_decisions import evaluate_substep_sampling
        for se in created_execs:
            evaluate_substep_sampling(se)
            _stamp_production_equipment(se)

        # Each unit by its own route: one whose visit cap sent it to MRB Review is held
        # there for a decision, one a failed check sent to a hold step for that — the
        # rest just move on. The triggering unit's escalation was applied to the whole
        # lot, quarantining passing lot-mates with a "visit cap" decision; and a unit
        # escalated when it was staged lost its escalation (shop-floor round 2). Read
        # from each unit's own record: where its visit routed it, and its visit count.
        from Tracker.services.qms.mrb import is_hold_step, open_for_escalation, open_for_failure
        escalated = 0
        for p in ready_parts:
            esc = ((getattr(part, '_escalated_from', None) if p.pk == part.pk else None)
                   or _escalation_into(p, dest[p.pk]))
            if esc is not None:
                open_for_escalation(p, capped_step=esc[0], visits=esc[1])
                escalated += 1
            elif is_hold_step(part.work_order.process, dest[p.pk]):
                open_for_failure(p, failed_step=leaving_step)
                escalated += 1
        if escalated:
            return "escalated"

        return "escalated" if was_escalated else "advanced"

    # Individual part advancement. Lock the target step's executions for this
    # part while assigning the visit number (see batch path above) so concurrent
    # advances into the same step can't mint duplicate visit numbers.
    arrival_visit(part, next_step)

    arrive_at_step(part, next_step, save=False)   # saved with the status below
    # Preserve HELD statuses through the step transition. A QUARANTINED
    # or REWORK-in-flight part physically routed to a rework staging area
    # / next-step position still carries its hold; only an explicit
    # disposition (via apply_disposition_to_part) or rework-flow transition
    # should clear it. Overwriting to IN_PROGRESS here silently healed
    # quarantined parts as they walked through non-quarantine-blocking
    # steps.
    if part.part_status not in HELD_PART_STATUSES:
        part.part_status = PartsStatus.IN_PROGRESS
    elif finishes_rework(part, leaving_rework_step):
        # Leaving the rework step means the rework was re-inspected and passed (the
        # step's inspection gates the advance), so the part is no longer held for
        # rework. It kept REWORK_NEEDED and read as held at the step it re-entered.
        part.part_status = PartsStatus.IN_PROGRESS

    part.save()

    StepTransitionLog.objects.create(part=part, step=next_step, operator=operator, authorized_by=authorizer)
    reman.after_advance(part)

    # Escalated by a visit cap, or sent by a failed check, to an MRB hold: held there
    # with a decision opened (services/qms/mrb.py).
    escalated_from = getattr(part, '_escalated_from', None)
    if escalated_from is not None:
        from Tracker.services.qms.mrb import open_for_escalation
        open_for_escalation(part, capped_step=escalated_from[0], visits=escalated_from[1])
        return "escalated"
    from Tracker.services.qms.mrb import is_hold_step, open_for_failure
    if part.work_order_id and is_hold_step(part.work_order.process, next_step):
        open_for_failure(part, failed_step=leaving_step)
        return "escalated"

    if leaving_rework_step:
        _close_open_rework_disposition(part, operator)

    # Multi-shot re-convergence: a split part rejoins its cohort as soon as it advances
    # into a step where its siblings now sit — attempted on EVERY advance, not only at
    # rework-exit. With the lock-step hold removed the cohort races ahead, so the exact
    # rework-exit step rarely still holds the cohort; retrying on each advance lets the
    # straggler catch up and reconverge. No-op for non-split parts.
    _attempt_lot_rejoin(part, operator)

    return "escalated" if was_escalated else "advanced"


def is_held_by_hand(part) -> bool:
    """On a person's hold (Hold / Release). A core's ON_HOLD is its stage's (waiting on
    the release call or the customer) and follows the reman flow instead."""
    if part.part_status != PartsStatus.ON_HOLD:
        return False
    from Tracker.services.reman.core_steps import core_of
    return core_of(part) is None


def on_hold_refusal(part) -> str:
    return f"{part.ERP_id} is on hold — release the hold first."


def is_at_rework_destination(part) -> bool:
    """`part`, in rework, is at the step its rework was sent to — the failing step's Fail
    branch (nonconformance.fail_destination), whatever that step's type. Completing it
    is the rework done: a Fail edge into an ordinary step carried REWORK_NEEDED to the end
    of the route, never closing its disposition (shop-floor round 3, 10). The process
    editor doesn't require a Fail target to be a REWORK-type step."""
    if part.part_status not in status_meaning.IN_REWORK or not part.work_order_id:
        return False
    from Tracker.models import QuarantineDisposition
    from Tracker.services.qms.nonconformance import fail_destination_from
    disp = (QuarantineDisposition.objects  # tenant-safe: keyed to an in-tenant part
            .open().filter(part=part, disposition_type__in=('REWORK', 'REPAIR'),
                           step__isnull=False)
            .order_by('-created_at').first())
    if disp is None:
        return False
    if disp.step_id == part.step_id:
        # Decided at the rework step itself — a second loop there (quality hunt 1 round 8,
        # 1): in rework at it, it is at its destination.
        return True
    dest = fail_destination_from(disp.step_id, part.work_order.process)
    return dest is not None and dest.pk == part.step_id


def finishes_rework(part, leaving_rework_step: bool) -> bool:
    """Finishing this step ends the rework routed here (shop floor round 4, 2): the part
    is in rework and leaving its rework step — the step's inspection gated the move, so
    the rework passed. The one answer the staged-lot, per-part and route-end paths of
    advance_part_step read; each then closes the rework (_close_open_rework_disposition).
    The route-end path kept REWORK_NEEDED and the disposition open, and a part reworked
    at the last step was stranded with its order."""
    return leaving_rework_step and part.part_status in status_meaning.IN_REWORK


def _close_open_rework_disposition(part, operator) -> None:
    """2e: a reworked part just left its rework step (rework + re-inspection
    passed), so auto-close its open REWORK/REPAIR dispositions: the newest (the
    rework this pass finishes) and every other one whose rework is done
    (part_decisions.rework_done) — a first rework whose re-inspection failed, then a
    second decided and done, left the first open for good (batch 47). Best-effort —
    one that still has blockers (e.g. containment not recorded) is left open; recording
    containment retries it (ncr.close_done_reworks). Closing also re-runs the
    disposition's rework-routing, but that's a no-op here since the part is already
    split."""
    from Tracker.models import QuarantineDisposition
    from Tracker.services.qms.disposition import complete_disposition_resolution
    from Tracker.services.qms.part_decisions import rework_done

    open_reworks = list(
        QuarantineDisposition.objects.open().filter(  # tenant-safe: part FK
            part=part,
            disposition_type__in=('REWORK', 'REPAIR'),
        )
        .order_by('-created_at')
    )
    for i, disp in enumerate(open_reworks):
        if i > 0 and not rework_done(disp):
            continue
        try:
            with transaction.atomic():
                complete_disposition_resolution(disp, operator, rework_verified=True)
        except Exception:
            logger.warning(
                "Could not auto-close rework disposition %s for part %s (left open).",
                disp.pk, part.id,
            )


def _attempt_lot_rejoin(part, operator) -> None:
    """A reworked part that just re-entered the nominal flow re-converges with its lot's
    cohort IF its siblings are at the same step (rejoin_part_to_lot's precondition). If
    the cohort has moved on, the part stays split and reconverges later / at finished
    goods — the batch is never held for it. Best-effort: rejoin is a convenience for lot
    cohesion + scheduling, not an advancement gate, so failures are swallowed."""
    if operator is None or not getattr(part, 'split_from_lot', False):
        return
    from django.core.exceptions import ValidationError
    from Tracker.services.mes.splits import rejoin_part_to_lot
    try:
        # cascade=False: we're inside advance_part_step's advancement flow already;
        # re-running try_advance_lot here would grab cross-step locks (deadlock risk).
        rejoin_part_to_lot(part=part, user=operator, cascade=False)
    except ValidationError:
        pass  # no cohort siblings at this step yet — reconverge later / at FG
    except Exception:
        logger.warning("Lot rejoin attempt failed for part %s (left split).", part.id)


def _settle_dispositions_on_rollback(part, operator, from_step, to_step, reason: str) -> None:
    """Close the held part's UNDECIDED dispositions with the rollback as their resolution —
    no decision taken, the rollback and its reason on the record, closed by whoever
    rolled it back. A decided one stands: its decision is a signed record, and blanking
    it closed the NCR with nothing decided."""
    from Tracker.models import QuarantineDisposition
    from Tracker.services.qms.ncr import ROLLBACK_SETTLED   # the reading matches on it
    who = (operator.get_full_name() or operator.get_username()) if operator else 'someone'
    note = (f"{ROLLBACK_SETTLED} from {from_step.name} to {to_step.name} by {who}"
            + (f": {reason.strip()}" if (reason or '').strip() else "."))
    from django.db.models import Q
    for d in (QuarantineDisposition.objects.open()  # tenant-safe: scoped by the part FK
              .filter(part=part).undecided()):
        d.disposition_type = ''
        d.resolution_notes = f"{d.resolution_notes}\n{note}".strip() if d.resolution_notes else note
        d.resolution_completed = True
        d.resolution_completed_by = operator
        d.resolution_completed_at = timezone.now()
        d.current_state = 'CLOSED'
        d.save()


def rollback_part_step(
    part: Parts,
    operator,
    reason: str | None = None,
    override_id=None,
) -> dict:
    """
    Roll back this part to the previous step in the workflow.

    This is configurable per step via:
    - undo_window_minutes: Time window during which rollback is allowed
    - rollback_requires_approval: Whether supervisor approval is required

    Args:
        part: Parts instance to roll back.
        operator: User performing the rollback.
        reason: Justification for the rollback (required if no override).
        override_id: ID of pre-approved StepOverride (optional).

    Returns:
        dict: {
            'success': bool,
            'message': str,
            'previous_step': Steps instance if successful,
            'requires_approval': bool (if rollback needs approval)
        }

    Raises:
        ValueError: If rollback is not allowed or required data is missing.
    """
    from Tracker.models.qms import StepTransitionLog, StepOverride, OverrideStatus, BlockType

    # Rollback moves the part back to IN_PROGRESS — i.e. out of any terminal status,
    # which no rollback does: a finished or scrapped unit changes through its own action.
    if part.part_status in TERMINAL_PART_STATUSES:
        raise ValueError(
            f"Cannot roll back a part in terminal status {part.part_status}."
        )

    # A core is rolled back only WITHIN a teardown or rebuild, where its stage does not
    # change. Past the end of one (awaiting release, rebuilt, harvested...) the stage
    # would stay put while the part went back to work — two answers to one question.
    from Tracker.services.reman.core_steps import core_of
    core = core_of(part)
    from Tracker.models.core_stage_meaning import MID_WORK
    if core is not None and core.status not in MID_WORK:
        raise ValueError(
            f"{core.core_number} is a core at '{core.get_status_display()}'; a step can "
            "only be rolled back while its teardown or rebuild is under way"
        )

    can_rollback, message, requires_approval = part.can_rollback_step(operator)

    if not can_rollback:
        raise ValueError(f"Cannot rollback: {message}")

    # The open visit at the part's step — what the rollback ends (see can_rollback_step).
    current_execution = StepExecution.get_current_execution(part)

    # The finished visit that led here and still stands (StepExecutionQuerySet.completed).
    previous_execution = StepExecution.objects.completed().filter(
        part=part,
        next_step=part.step,
    ).order_by('-exited_at').first()

    if not current_execution or not previous_execution:
        raise ValueError("Cannot determine step execution history for rollback")

    previous_step = previous_execution.step
    rollback_reason = (reason or '').strip()

    if requires_approval:
        if override_id:
            try:
                override = StepOverride.objects.get(
                    id=override_id,
                    step_execution=current_execution,
                    block_type=BlockType.ROLLBACK,
                    status=OverrideStatus.APPROVED,
                    used=False,
                )
                if override.expires_at and override.expires_at < timezone.now():
                    raise ValueError("Rollback approval has expired")

                override.used = True
                override.used_at = timezone.now()
                override.save(update_fields=['used', 'used_at'])
                rollback_reason = rollback_reason or (override.reason or '').strip()

            except StepOverride.DoesNotExist:
                raise ValueError("Invalid or expired rollback override")
        else:
            if not reason or len(reason.strip()) < 10:
                raise ValueError(
                    "Reason required for rollback approval request (minimum 10 characters)"
                )

            override_expiry_hours = getattr(part.step, 'override_expiry_hours', 24)
            expires_at = timezone.now() + timezone.timedelta(hours=override_expiry_hours)

            StepOverride.objects.create(
                step_execution=current_execution,
                block_type=BlockType.ROLLBACK,
                requested_by=operator,
                reason=reason,
                status=OverrideStatus.PENDING,
                expires_at=expires_at,
            )

            return {
                'success': False,
                'message': 'Rollback request submitted for approval',
                'requires_approval': True,
                'previous_step': previous_step,
            }

    # Perform the rollback: the open visit ends the one way visits end (close_open_visits
    # — audited, and its pending overrides expire with it).
    close_open_visits(part, 'ROLLED_BACK', step=part.step)
    current_execution.refresh_from_db(fields=['status', 'exited_at'])
    if current_execution.exited_at is None:
        # An open visit in a status close_open_visits doesn't end (none expected): ended
        # here all the same, as the rollback always has.
        current_execution.status, current_execution.exited_at = 'ROLLED_BACK', timezone.now()
        current_execution.save(update_fields=['status', 'exited_at', 'updated_at'])
    # The finished visit it undoes: still worked, no longer a step done — out of every
    # count of completions (StepExecutionQuerySet.completed); saved, so the part's
    # history shows it undone and by whom.
    previous_execution.undone_at = current_execution.exited_at or timezone.now()
    previous_execution.undone_by = operator if getattr(operator, 'pk', None) else None
    previous_execution.save(update_fields=['undone_at', 'undone_by', 'updated_at'])

    visit_number = StepExecution.get_visit_count(part, previous_step) + 1
    # The part waits at the step, not started and nobody's: whoever works it presses
    # Start Work and the start decision runs for them — repeat-visit rule, training,
    # holds (user ruling 2026-11-11). The rollback is a correction and is never refused
    # for a start gate; that includes an approved late rollback (same path).
    rolled_back_exec = open_visit(
        part=part,
        step=previous_step,
        visit_number=visit_number,
        status='PENDING',
        opened_by_cause=StepExecution.OpenedBy.ROLLBACK,
    )

    # Phase 3: rollback creates a new StepExecution; its substeps need
    # fresh decisions since prior-visit decisions don't apply.
    from Tracker.services.dwi.sampling_decisions import evaluate_substep_sampling
    evaluate_substep_sampling(rolled_back_exec)

    old_step = part.step
    # A rollback may clear a hold (user decision 2026-11-05); it settles the part's open
    # disposition too, so the record doesn't say "awaiting decision" while the part is
    # worked again.
    from Tracker.services.mes.locations import HELD_PART_STATUSES
    if part.part_status in HELD_PART_STATUSES:
        _settle_dispositions_on_rollback(part, operator, old_step, previous_step, rollback_reason)
    arrive_at_step(part, previous_step, save=False)
    part.part_status = PartsStatus.IN_PROGRESS

    part.save()

    StepTransitionLog.objects.create(
        part=part,
        step=previous_step,
        operator=operator,
        reason=(reason or '').strip(),
    )

    return {
        'success': True,
        'message': f'Rolled back from "{old_step.name}" to "{previous_step.name}"',
        'previous_step': previous_step,
        'requires_approval': False,
    }


TERMINAL_PART_STATUSES = status_meaning.TERMINAL

def end_open_executions(part) -> int:
    """Close the visit a part was on when it left the flow without finishing it —
    scrapped, or returned to its supplier. Marked CANCELLED, not COMPLETED: the step's
    work wasn't done. Left open, the traveler reads the step "In Progress" forever and
    the unit still counts in that step's queue. Returns how many were closed."""
    return len(close_open_visits(part, 'CANCELLED'))


def close_open_visits(part, status: str, *, step=None) -> list:
    """End the part's open visits with `status` (CANCELLED when it left the flow or was
    placed elsewhere, ROLLED_BACK when a rework split or an undone correction sends it
    back, COMPLETED when MRB routes it on) — the one way a visit is ended other than by
    working it through. Saved one by one, so the
    audit log and the part's history show each visit ending; a bulk update wrote no
    entry. An override still pending on an ended visit can't be used any more: it expires
    with it (pattern search 12/17), rather than waiting in a supervisor's queue to be
    approved for a visit that's gone. `step`: only the visits at that step. Returns the
    closed visits' ids."""
    from Tracker.models import StepExecution
    from Tracker.models.qms import OverrideStatus, StepOverride
    now = timezone.now()
    closed = []
    visits = (StepExecution.objects.open()  # tenant-safe: keyed to an in-tenant part
              .filter(part=part, status__in=['PENDING', 'CLAIMED', 'IN_PROGRESS']))
    if step is not None:
        visits = visits.filter(step=step)
    for visit in visits:
        visit.status, visit.exited_at = status, now
        visit.save(update_fields=['status', 'exited_at', 'updated_at'])
        closed.append(visit.pk)
    for override in StepOverride.objects.filter(  # tenant-safe: keyed to the part's own visits
            step_execution_id__in=closed, status=OverrideStatus.PENDING):
        override.status = OverrideStatus.EXPIRED
        override.save(update_fields=['status'])
    return closed


# Statuses that must survive a step transition intact. `advance_part_step`
# writes part_status on transition (IN_PROGRESS on the destination step,
# READY_FOR_NEXT_STEP for batch-completion holds, or a terminal status on the
# last step). Those writes are correct for a workable part but wrong for one
# that's on hold — QUARANTINED and REWORK_NEEDED/REWORK_IN_PROGRESS mark
# lifecycle states set by the disposition cascade / rework routing that
# should NOT be silently healed by a step change.
#
# Practical case: a QUARANTINED part at a step whose block_on_quarantine=False
# used to advance and get its status flipped to IN_PROGRESS by the transition,
# undoing the quarantine. The destination step's block_on_quarantine gate then
# saw part.part_status=IN_PROGRESS and let it advance further. Preserving the
# held status here keeps the gate honest at every subsequent step.
HELD_PART_STATUSES = status_meaning.PRESERVED_ON_TRANSITION


def status_set_refusal(part, new_status) -> str | None:
    """Why `part`'s status may not be set directly to `new_status`, or None.

    A part with an open disposition is QA's to release: the decision moves it (use as
    is, rework, scrap, return), and its close records who and why. A direct set, by
    an edit or in bulk, took a quarantined part to Completed or In Stock with the
    disposition still undecided, and shipping, which reads only the status, then
    offered it."""
    from Tracker.models import QuarantineDisposition
    if new_status == part.part_status:
        return None
    open_disposition = (QuarantineDisposition.objects.open()  # tenant-safe: keyed to an in-tenant part
                        .filter(part=part).order_by('created_at').first())
    if open_disposition is None:
        return None
    return (f"{part.ERP_id} has an open disposition ({open_disposition.disposition_number}); "
            f"its status changes through that disposition.")


def _blocks_terminal_exit(current_status, new_status, allow_terminal_exit: bool) -> bool:
    """True when a transition would leave a terminal status without authorization.

    Terminal states (especially SCRAPPED) must not be reversed as a casual status
    change. Reversal is allowed only when an elevated caller passes
    `allow_terminal_exit=True` (gated at the viewset). Scrap should not be easy to undo.
    """
    return (
        not allow_terminal_exit
        and current_status in TERMINAL_PART_STATUSES
        and new_status != current_status
    )


def _load_parts_scoped(tenant_id, part_ids: list, *, lock: bool = False) -> dict:
    """Fetch parts for the given tenant, keyed by **str(id)**. Missing ids are absent.

    Keyed by string, and looked up with `str(pid)`, so it does not matter whether the
    caller passes `UUID`s (service callers, which hold ORM values) or strings (the API,
    where ids arrive as JSON). Django coerces either for the `id__in` query, so the rows
    always came back — but keying by `p.id` made every string lookup miss, and the three
    bulk actions reported `{"ok": false, "error": "Part not found"}` for parts that were
    sitting right there. HTTP 200, nothing written. Every test called these services
    directly with `UUID`s, so only the API path was ever broken.

    `lock=True` takes SELECT ... FOR UPDATE (must run inside a transaction) so a
    bulk mutation serializes against concurrent advancement / disposition writes
    to the same parts' status — the read-modify-write below can't lose updates."""
    qs = Parts.unscoped.filter(tenant_id=tenant_id, id__in=part_ids)
    if lock:
        qs = qs.select_for_update()
    return {str(p.id): p for p in qs}


def apply_arrival_sampling(part) -> list[str]:
    """A part arriving at its step is judged for sampling there — requires_sampling and
    the rule / ruleset / context it was judged on. Returns the fields set (the caller
    saves). Half of arrive_at_step; a lot advance moves its cohort first (sampling counts
    the parts at the step) and then judges each one with this."""
    result = SamplingFallbackApplier(part=part).evaluate()
    part.requires_sampling = result.get("requires_sampling", False)
    part.sampling_rule = result.get("rule")
    part.sampling_ruleset = result.get("ruleset")
    part.sampling_context = result.get("context", {})
    return ['requires_sampling', 'sampling_rule', 'sampling_ruleset', 'sampling_context']


def arrive_at_step(part, step, *, save: bool = True) -> list[str]:
    """`part` arrives at `step`: the step is set and the part judged for sampling there —
    the one way every path puts a part at a step (shop floor round 4, 6): placing, a
    split and its undo, advancing, a rollback, a rework routing, MRB, a correction. Some
    set the step and kept the sampling judged at the step before. The visit it opens
    there records why (open_visit / StepExecution.opened_by_cause). Returns the fields
    changed; `save=False` leaves saving to a caller writing others too.
    `test_arrive_at_step_lint` fails on a step written any other way."""
    part.step = step   # arrive-ok: the one place
    fields = ['step'] + apply_arrival_sampling(part)
    if save:
        part.save(update_fields=fields + ['updated_at'])
    return fields


def place_part_at_step(part, step, *, user=None, reason: str, restart: bool = False) -> bool:
    """Put `part` at `step` without running the steps between — loading in-flight work
    (the Parts import's `step` column). Recorded as a move: any open visit is closed as
    CANCELLED (left, not done), one StepTransitionLog names who placed it and why, and
    no visits are invented for the steps it skips. Returns False when it's already
    there. It used to set the step with no log and leave the old visit open (audit
    2026-11-24).

    `restart`: the unit starts over at `step` even when it's already there — a rework
    split onto a routing whose first step is the one it stands at. Returning early left
    its old visit open (shop-floor close-out 2026-12-09)."""
    from Tracker.models import StepExecution, StepTransitionLog
    if part.step_id == step.id and not restart:
        return False
    with transaction.atomic():
        close_open_visits(part, 'CANCELLED')
        arrive_at_step(part, step)
        StepTransitionLog.objects.create(tenant=part.tenant, part=part, step=step,
                                         operator=user, reason=reason)
    return True


def bulk_increment(tenant_id, part_ids: list, operator) -> list[BulkResult]:
    """Advance each listed part one step. Per-id errors are captured, not raised."""
    results: list[BulkResult] = []
    with transaction.atomic():
        parts = _load_parts_scoped(tenant_id, part_ids, lock=True)
        for pid in part_ids:
            part = parts.get(str(pid))
            if part is None:
                results.append(BulkResult(id=pid, ok=False, error="Part not found"))
                continue
            sid = transaction.savepoint()
            try:
                advance_part_step(part, operator=operator, decision_result=None)
                transaction.savepoint_commit(sid)
                results.append(BulkResult(id=pid, ok=True))
            except Exception as exc:
                transaction.savepoint_rollback(sid)
                results.append(BulkResult(id=pid, ok=False, error=str(exc)))
    return results


def bulk_rollback(
    tenant_id,
    part_ids: list,
    operator,
    reason: str = "",
    override_id=None,
) -> list[BulkResult]:
    """Rollback each listed part one step. Parts needing approval are reported as not ok."""
    results: list[BulkResult] = []
    with transaction.atomic():
        parts = _load_parts_scoped(tenant_id, part_ids, lock=True)
        for pid in part_ids:
            part = parts.get(str(pid))
            if part is None:
                results.append(BulkResult(id=pid, ok=False, error="Part not found"))
                continue
            sid = transaction.savepoint()
            try:
                result = rollback_part_step(
                    part, operator=operator, reason=reason, override_id=override_id,
                )
                if result.get('success'):
                    transaction.savepoint_commit(sid)
                    results.append(BulkResult(id=pid, ok=True))
                else:
                    transaction.savepoint_commit(sid)
                    results.append(BulkResult(
                        id=pid, ok=False,
                        error=result.get('message') or "Rollback requires approval",
                    ))
            except Exception as exc:
                transaction.savepoint_rollback(sid)
                results.append(BulkResult(id=pid, ok=False, error=str(exc)))
    return results
