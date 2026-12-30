"""In-flight work — what someone started and hasn't finished, to pick it up again.

What the "Resume" picker on Operator Home and "Continue work" on a work order list.
Only resumable work (user decision 2026-11-03: "resume should only be for incomplete
steps, not steps that haven't started and not steps that are completed and are
assigned to someone else"):

  - **part visits**: a StepExecution someone holds (`assigned_to`) that they STARTED
    (IN_PROGRESS, `started_at` set) and haven't finished on their side. Left out:
      - not started (assigned, waiting in the queue) — queued work, not resumable;
      - done on the operator's side — every required per-part substep confirmed —
        and waiting on someone else (QA buy-off / FPI, a disposition, a hold, an
        approval). These are COUNTED (`waiting`), not listed, so they aren't lost;
      - a terminal (Ship) step — Shipping's queue, not unfinished operator work;
      - a part in an open load at that step — its work is the load's row.
  - **loads**: a BatchExecution not yet completed — loading (OPEN) or sealed and
    running (RUNNING): a running load still has its completion-phase substeps and its
    Complete to come. A load is HELD by whoever holds its member parts' visits at the
    step (walk 2026-11-03: a take-over moves the visits, and the load went with
    whoever had started it): it lists for each of them, under the one holding most
    (its starter on a tie), and its starter only when none of its visits is held.

Progress counts a substep as done when it is confirmed (a live completion) or has a
draft — "where the work has got to", not a quality figure. A part visit counts its
per-part substeps; a load its batch substeps.

`everyone=False` is the operator's own work. Seeing everyone's is the supervisor view;
the caller decides who may ask for it.

**Holder off the clock.** Work whose holder has no open attendance entry (SHIFT, or a
BREAK / LUNCH pause) is marked `holder_off_clock`: they clocked out, or never clocked
in, and left it open. It stays theirs, drafts and all; the mark is for a supervisor
deciding whether to take it over. It is read live from the clock rather than stamped
at clock-out, so a break never trips it and clocking back in clears it.
"""
from __future__ import annotations

from collections import Counter, defaultdict
from dataclasses import dataclass
from datetime import datetime, timezone as dt_timezone
from uuid import UUID

from django.db.models import Q

@dataclass(frozen=True)
class InFlightItem:
    kind: str  # 'part' | 'load'
    id: UUID  # the StepExecution, or the BatchExecution
    step_id: UUID
    step_name: str
    part_id: UUID | None
    part_erp_id: str | None
    part_count: int  # 1 for a part visit; the load's size for a load
    work_order_id: UUID | None
    work_order_erp_id: str | None
    status: str  # an execution status; a load's is 'OPEN' (loading) or 'RUNNING' (sealed)
    sealed_at: datetime | None  # a load's seal; None for a part visit
    holder_id: int | None
    holder_name: str
    started_at: datetime | None
    entered_at: datetime | None
    substeps_total: int
    substeps_done: int
    holder_off_clock: bool
    # Where "continue" opens the runtime: a load is worked from one of its parts.
    resume_execution_id: UUID | None
    resume_part_id: UUID | None


@dataclass(frozen=True)
class InFlight:
    """The resumable work, and how much more is done on the holder's side and
    waiting on someone else — by what it waits on."""
    items: list[InFlightItem]
    waiting_on_qa: int  # QA buy-off / FPI, or an approval
    waiting_on_disposition: int  # the part is quarantined for its disposition
    waiting_on_hold: int  # the work order is on hold
    waiting_on_lot: int = 0  # recorded, nothing holds it: it moves on with its lot

    @property
    def waiting(self) -> int:
        return (self.waiting_on_qa + self.waiting_on_disposition + self.waiting_on_hold
                + self.waiting_on_lot)


def _lot_holds(execution, work_order) -> bool:
    """A lot moves together (advancement: cohort path) — a part clear of its own holds
    still waits while a lot-mate at the step is held. Not on a per-part or load step,
    nor for a part split off its lot: those move alone."""
    from Tracker.models import Parts, StepExecution
    from Tracker.services.mes.advancement import lot_moves_per_part
    from Tracker.services.mes.gates import release_blockers
    from Tracker.services.mes.parts import TERMINAL_PART_STATUSES
    from Tracker.services.mes.step_override import clear_bypassed
    step, part = execution.step, execution.part
    # The engine's own branch choice (a threshold lot step moves per part too).
    if part.split_from_lot or work_order is None or lot_moves_per_part(step):
        return False
    mates = (Parts.objects.live()  # tenant-safe: .objects auto-scopes
             .filter(work_order=work_order, step=step, split_from_lot=False)
             .exclude(pk=part.pk).exclude(part_status__in=TERMINAL_PART_STATUSES))
    for mate in mates:
        visit = (StepExecution.objects.open()  # tenant-safe: FK-correlated to a scoped part
                 .filter(part=mate, step=step)
                 .order_by('-visit_number').first())
        if visit is None or clear_bypassed(visit, release_blockers(step, visit, work_order)):
            return True
    return False


def _name(user) -> str:
    return (user.get_full_name() or user.get_username()) if user else ''


def in_flight(tenant, *, user, everyone=False, work_order_id=None,
              off_clock=False) -> InFlight:
    """Resumable part visits and loads, most recently started first, plus the count
    of started visits that are done on the holder's side and waiting on someone else."""
    from Tracker.models import (
        BatchExecution, StepExecution, Substep, SubstepCompletion, WorkOrderHold,
    )

    # Started and still at the step; never a terminal (Ship) step, nor a part out at a
    # vendor — nothing to resume until it's back (the outside-process list tracks it).
    execs = (StepExecution.objects.open()
             .filter(tenant=tenant, status='IN_PROGRESS', started_at__isnull=False,
                     assigned_to__isnull=False)
             .exclude(step__is_terminal=True).exclude(step__step_type='TERMINAL')
             .exclude(outside_process_shipment__status='SENT')
             .select_related('step', 'part', 'part__work_order', 'assigned_to'))
    loads = (BatchExecution.objects
             .filter(tenant=tenant, archived=False, completed_at__isnull=True)
             .select_related('step', 'work_order', 'started_by'))
    if not everyone:
        execs = execs.filter(assigned_to=user)
    if work_order_id:
        execs = execs.filter(part__work_order_id=work_order_id)
        loads = loads.filter(work_order_id=work_order_id)
    execs, loads = list(execs), list(loads)

    # Who holds each load: the holders of its member parts' visits at its step.
    members = defaultdict(list)
    for b_id, part_id in (BatchExecution.parts.through.objects  # tenant-safe: keyed to scoped loads
                          .filter(batchexecution_id__in=[b.id for b in loads])
                          .values_list('batchexecution_id', 'parts_id')):
        members[b_id].append(part_id)
    member_visit = {
        (v.part_id, v.step_id): v
        for v in (StepExecution.objects.open()
                  .filter(tenant=tenant, part_id__in={p for ps in members.values() for p in ps})
                  .select_related('assigned_to'))
    }
    load_holder, load_holder_ids = {}, {}
    for b in loads:
        held = [member_visit[(p, b.step_id)].assigned_to for p in members[b.id]
                if (p, b.step_id) in member_visit and member_visit[(p, b.step_id)].assigned_to_id]
        if not held:
            load_holder[b.id], load_holder_ids[b.id] = b.started_by, {b.started_by_id}
            continue
        counts = Counter(u.id for u in held)
        top = max(counts.values())
        leaders = [u for u in held if counts[u.id] == top]
        load_holder[b.id] = next((u for u in leaders if u.id == b.started_by_id), leaders[0])
        load_holder_ids[b.id] = set(counts)
    if not everyone:
        loads = [b for b in loads if user.id in load_holder_ids[b.id]]

    from Tracker.models import TimeEntry
    from Tracker.services.mes.labor_report import ATTENDANCE_TYPES
    holders = {e.assigned_to_id for e in execs} | {load_holder[b.id].id for b in loads}
    on_clock = set(TimeEntry.objects
                   .filter(tenant=tenant, archived=False, user_id__in=holders,
                           end_time__isnull=True, entry_type__in=ATTENDANCE_TYPES)
                   .values_list('user_id', flat=True))
    if off_clock:
        execs = [e for e in execs if e.assigned_to_id not in on_clock]
        loads = [b for b in loads if load_holder[b.id].id not in on_clock]

    # A part in an open load at its step is worked as the load: fold its visit in.
    in_open_load = set(BatchExecution.parts.through.objects  # tenant-safe: keyed to scoped loads
                       .filter(batchexecution__tenant=tenant, batchexecution__archived=False,
                               batchexecution__completed_at__isnull=True,
                               parts_id__in={e.part_id for e in execs if e.part_id})
                       .values_list('parts_id', 'batchexecution__step_id'))
    execs = [e for e in execs if (e.part_id, e.step_id) not in in_open_load]

    step_ids = {e.step_id for e in execs} | {b.step_id for b in loads}
    per_part, per_load = defaultdict(set), defaultdict(set)
    required_part = defaultdict(set)
    for sid, scope, sub_id, optional in (Substep.objects
                                         .filter(tenant=tenant, archived=False, step_id__in=step_ids)
                                         .values_list('step_id', 'scope', 'id', 'is_optional')):
        (per_load if scope == 'batch' else per_part)[sid].add(sub_id)
        if scope != 'batch' and not optional:
            required_part[sid].add(sub_id)

    done_by_exec, done_by_load = defaultdict(set), defaultdict(set)
    for ex_id, b_id, sub_id in (SubstepCompletion.objects
                                .filter(tenant=tenant, is_voided=False)
                                .filter(Q(step_execution_id__in=[e.id for e in execs])
                                        | Q(batch_execution_id__in=[b.id for b in loads]))
                                .values_list('step_execution_id', 'batch_execution_id', 'substep_id')):
        if ex_id:
            done_by_exec[ex_id].add(sub_id)
        if b_id:
            done_by_load[b_id].add(sub_id)

    def progress(subs, done, draft):
        drafted = {UUID(k) for k in (draft or {}) if _is_uuid(k)}
        return len(subs), len(subs & (done | drafted))

    # Done on the holder's side: every required per-part substep confirmed (a step
    # with none has nothing to wait behind). What it then waits on, roughly.
    held_wos = set(WorkOrderHold.objects.open()
                   .filter(tenant=tenant,
                           work_order_id__in={e.part.work_order_id for e in execs if e.part_id})
                   .values_list('work_order_id', flat=True))
    # What it waits on is what the release decision says — the same reasons the
    # operator's Complete gets (user ruling 2026-11-17). Nothing holding it and still in
    # progress is the holder's own to complete (QA cleared it, say): it stays resumable.
    from Tracker.services.mes.gates import release_blockers
    from Tracker.services.mes.step_override import clear_bypassed
    from Tracker.services.qms.nonconformance import nonconformance_hold
    waiting = {'qa': 0, 'disposition': 0, 'hold': 0, 'lot': 0}
    resumable = []
    for e in execs:
        required = required_part[e.step_id]
        if required and required <= done_by_exec[e.id]:
            if e.part_id and nonconformance_hold(e.part):
                waiting['disposition'] += 1
                continue
            if e.part_id and e.part.work_order_id in held_wos:
                waiting['hold'] += 1
                continue
            wo = e.part.work_order if e.part_id else None
            if clear_bypassed(e, release_blockers(e.step, e, wo)):
                waiting['qa'] += 1
                continue
            if e.part_id and _lot_holds(e, wo):
                waiting['lot'] += 1
                continue
        resumable.append(e)

    out: list[InFlightItem] = []
    for e in resumable:
        total, done = progress(per_part[e.step_id], done_by_exec[e.id], e.capture_draft)
        wo = e.part.work_order if e.part_id else None
        out.append(InFlightItem(
            kind='part', id=e.id, step_id=e.step_id, step_name=e.step.name,
            part_id=e.part_id, part_erp_id=e.part.ERP_id if e.part_id else None, part_count=1,
            work_order_id=wo.id if wo else None, work_order_erp_id=wo.ERP_id if wo else None,
            status=e.status, sealed_at=None,
            holder_id=e.assigned_to_id, holder_name=_name(e.assigned_to),
            started_at=e.started_at, entered_at=e.entered_at,
            substeps_total=total, substeps_done=done,
            holder_off_clock=e.assigned_to_id not in on_clock,
            resume_execution_id=e.id, resume_part_id=e.part_id,
        ))

    # A load opens on one of its parts' visits at the step, where the batch panel is —
    # one the asker holds, when they hold any.
    for b in loads:
        total, done = progress(per_load[b.step_id], done_by_load[b.id], b.capture_draft)
        visits = [member_visit[(p, b.step_id)] for p in members[b.id] if (p, b.step_id) in member_visit]
        pick = next((v for v in visits if v.assigned_to_id == user.id), visits[0] if visits else None)
        resume = (pick.part_id, pick.id) if pick else (None, None)
        holder = load_holder[b.id]
        out.append(InFlightItem(
            kind='load', id=b.id, step_id=b.step_id, step_name=b.step.name,
            part_id=None, part_erp_id=None, part_count=len(members[b.id]),
            work_order_id=b.work_order_id, work_order_erp_id=b.work_order.ERP_id,
            status='RUNNING' if b.sealed_at else 'OPEN', sealed_at=b.sealed_at,
            holder_id=holder.id, holder_name=_name(holder),
            started_at=b.started_at, entered_at=b.started_at,
            substeps_total=total, substeps_done=done,
            holder_off_clock=holder.id not in on_clock,
            resume_execution_id=resume[1], resume_part_id=resume[0],
        ))

    # Most recently started first.
    out.sort(key=lambda i: (i.started_at or i.entered_at or _EPOCH), reverse=True)
    return InFlight(items=out, waiting_on_qa=waiting['qa'],
                    waiting_on_disposition=waiting['disposition'], waiting_on_hold=waiting['hold'],
                    waiting_on_lot=waiting['lot'])


_EPOCH = datetime(1970, 1, 1, tzinfo=dt_timezone.utc)


def _is_uuid(s) -> bool:
    try:
        UUID(str(s))
        return True
    except ValueError:
        return False


@dataclass(frozen=True)
class HandOffCandidate:
    user_id: int
    name: str
    trained: bool  # passes the step's training gate (on its machine), as a start reads it
    at_station: bool  # rostered at the step's work center
    revisit_refusal: str = ''  # why the step's repeat-visit rule refuses them, if it does


def takes_floor_work(user, tenant) -> bool:
    """Whether `user` can be handed a step in `tenant`: an active internal account that
    records substeps here — not a customer-portal account, not a read-only role. The one
    rule for the hand-off list and the reassign itself (batch 61, 17)."""
    from Tracker.services.core.tenant_membership import is_active_staff
    from Tracker.services.core.user import is_portal_user
    # Working staff here (active, internal, a member not suspended here) who records
    # substeps; a customer account by its type, never a group's name.
    return bool(is_active_staff(user, tenant)
                and user.has_tenant_perm('add_substepcompletion', tenant)
                and not is_portal_user(user))


def hand_off_candidates(execution) -> list[HandOffCandidate]:
    """Who a supervisor can hand a step to: the tenant's own active staff who record
    substeps (not customer-portal accounts, not read-only roles), minus its holder.
    Trained for the step first, then rostered at its station, then the rest — a
    hand-off to someone untrained needs the training override (lifecycle.reassign)."""
    from Tracker.models import User, UserWorkCenterMembership
    from Tracker.services.mes.gates import competence_gates, context_for_execution
    from Tracker.services.mes.lifecycle import NotQualified, RevisitRefused

    tenant = execution.tenant
    step = execution.step
    station = set()
    if getattr(step, 'work_center_id', None):
        station = set(UserWorkCenterMembership.objects
                      .filter(tenant=tenant, work_center_id=step.work_center_id, archived=False)
                      .values_list('user_id', flat=True))
    from Tracker.services.core.tenant_membership import active_staff
    out = []
    # The tenant's working staff (members, not only by home tenant; not suspended here).
    for u in (active_staff(tenant)
              .exclude(pk=execution.assigned_to_id).order_by('first_name', 'last_name', 'username')):
        if not takes_floor_work(u, tenant):
            continue
        # As the hand-off itself judges them (gates.competence_gates): training only where
        # the step carries the gate, on its machine; the repeat-visit rule named.
        ctx = context_for_execution(execution, u)
        try:
            competence_gates(ctx, revisit=False)
            trained = True
        except NotQualified:
            trained = False
        try:
            competence_gates(ctx, training=False)
            refusal = ''
        except RevisitRefused as exc:
            refusal = str(exc.detail)
        out.append(HandOffCandidate(
            user_id=u.id, name=_name(u), trained=trained,
            at_station=u.id in station, revisit_refusal=refusal,
        ))
    out.sort(key=lambda c: (bool(c.revisit_refusal), not c.trained, not c.at_station))
    return out
