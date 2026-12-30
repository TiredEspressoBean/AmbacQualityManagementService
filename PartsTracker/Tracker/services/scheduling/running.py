"""What is running on the floor now — the one reading the solver, Dispatch and write-back
share (user rulings 12/29).

A running op is a fact, not a plan: it runs where it was started (the production machine
recorded at Start Work), from when it actually started, by whoever started it. The board
never moves it (edits.task_refusal), a solve holds it without letting it make the plan
infeasible, and Dispatch keeps its operator busy until it's expected to end.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta
from uuid import UUID


@dataclass(frozen=True)
class Running:
    started_at: datetime
    machine_id: UUID | None     # the production machine recorded at Start Work, if any
    operator_id: int | None     # whoever started it


def running_now(tenant, part_ids=None) -> dict:
    """{(part_id, step_id): Running} — open visits that have started. Arrival is not a
    start: a visit waiting in the queue isn't running."""
    from Tracker.models import StepExecution
    from Tracker.models.qms import EquipmentRole, StepExecutionEquipment
    qs = StepExecution.objects.open().filter(  # tenant-safe: explicit tenant filter
        tenant=tenant, part__isnull=False, started_at__isnull=False)
    if part_ids is not None:
        qs = qs.filter(part_id__in=list(part_ids))
    rows = list(qs.order_by('started_at').values('id', 'part_id', 'step_id', 'started_at', 'assigned_to_id'))
    machines = dict(StepExecutionEquipment.objects.filter(  # tenant-safe: keyed to in-tenant visits
        step_execution_id__in=[r['id'] for r in rows], role=EquipmentRole.PRODUCTION)
        .values_list('step_execution_id', 'equipment_id'))
    # The latest start per unit and step (a revisit running now over an older open row).
    return {(r['part_id'], r['step_id']): Running(r['started_at'], machines.get(r['id']), r['assigned_to_id'])
            for r in rows}


def available(windows, start, end, blocked=()) -> bool:
    """Whether an operator is free to keep work at [start, end): inside one of their
    `windows` (minutes — their shift less leave, sickness and training,
    calendars.get_operator_shift_windows) and clear of `blocked` (clock-outs, breaks).
    The one test of "on shift for the slot": the solve's fence and write-back carry
    (Shop.operator_unfit) and Dispatch's keep both read it (user ruling 12/30)."""
    if end <= start:
        return True
    return (any(ws <= start and end <= we for ws, we in windows)
            and not any(bs < end and start < be for bs, be in blocked))


def qualified_operators(tenant, step, process, machines, cache: dict) -> set:
    """Operators qualified to run `step` for the work order's own `process` on any of
    `machines` — their types' training included (9B). For work on no machine, pass the
    step's production machines (parts.production_machines): qualified on any of them,
    as Start Work lets them pick; none listed, the step's own training alone. The one
    source of "qualified" the solve's fit test and Dispatch both read (user ruling
    12/30). `cache` keeps one query per (step, process, machine type)."""
    from Tracker.services.training import get_qualified_users_for_step
    types = {getattr(m, 'equipment_type', None) for m in machines} or {None}
    out: set = set()
    for eq_type in types:
        key = (step.id, getattr(process, 'id', None), getattr(eq_type, 'id', None))
        if key not in cache:
            cache[key] = {u.id for u in get_qualified_users_for_step(
                step, process=process, equipment_type=eq_type, tenant=tenant)}
        out |= cache[key]
    return out


def plan_fits(booked, span) -> bool:
    """Whether a planned op may keep (or take) a person for `span`: clear of everything
    already booked for them — their running work and the plans already kept. Only
    RUNNING work is a fact that may overlap other facts; a held or frozen op not yet
    started is still a plan, and two plans of one person never overlap, whether they slid
    or not (user ruling 12/30). The one test write-back's carry and Dispatch's keep both
    read, each deciding earliest-first so the first plan keeps the person."""
    s, e = span
    return e <= s or not any(a < e and s < b for a, b in booked)


def held_operator(rows) -> tuple:
    """`(operator_id, chosen_by_hand)` a lot's rows hold: the hand-chosen row's operator
    first (operator_pinned), else the first with one. Write-back's carry and Dispatch's
    keep read it, so a lot with mixed operators keeps the same person in both."""
    chosen = next((r for r in rows if r.operator_pinned and r.assigned_operator_id), None)
    if chosen is not None:
        return chosen.assigned_operator_id, True
    return next((r.assigned_operator_id for r in rows if r.assigned_operator_id), None), False


RUNNING, FINISHED, AT_VENDOR, CANT_RUN, TO_DO = 'running', 'finished', 'at_vendor', 'cant_run', 'to_do'
FIXED = (RUNNING, FINISHED, AT_VENDOR)   # facts, not plans: never moved, merged or reassigned


def work_now(tenant, rows, *, since) -> dict:
    """{(part_id, step_id): (state, Running | None)} — what each plan row's work IS now,
    from the visits, never from the row's own solve-time flags (in_progress is a snapshot
    nobody clears). Per PART: a rework revisit is that one part's, not its lot's.

    - AT_VENDOR: an open visit on a shipment still out (SENT) — the part is at the
      vendor, back when the vendor sends it; nobody here is on it;
    - RUNNING: an open started visit (with its starter and actual start) — whatever its
      order's hold: it is physically running;
    - FINISHED: a visit that counts as work (StepExecution.worked) exited since `since`
      (when the plan read the shop) — a cancelled or rolled-back visit never started
      isn't a finish;
    - CANT_RUN: its order held, or the unit gone, scrapped, quarantined (the solver's
      unschedulable set);
    - TO_DO: everything else."""
    from Tracker.models import Parts, StepExecution, WorkOrder
    from Tracker.services.scheduling.data import _UNSCHEDULABLE_PART_STATUSES
    keys = {(t.part_id, t.step_id) for t in rows if t.part_id}
    part_ids = {k[0] for k in keys}
    running = running_now(tenant, part_ids)
    away = set(StepExecution.objects.open().filter(  # tenant-safe: keyed to in-tenant parts
        part_id__in=part_ids, outside_process_shipment__status='SENT').values_list('part_id', 'step_id'))
    finished = set(StepExecution.objects.worked().filter(  # tenant-safe: keyed to in-tenant parts
        part_id__in=part_ids, exited_at__isnull=False, exited_at__gte=since).values_list('part_id', 'step_id'))
    parts = {p['id']: p for p in Parts.objects.filter(id__in=part_ids).values(  # tenant-safe: keyed to in-tenant parts
        'id', 'part_status', 'archived', 'work_order_id')}
    held = set(WorkOrder.objects.filter(  # tenant-safe: keyed to in-tenant parts' orders
        id__in={p['work_order_id'] for p in parts.values()}, workorder_status='ON_HOLD').values_list('id', flat=True))
    out = {}
    for key in keys:
        p = parts.get(key[0])
        if key in away:
            out[key] = (AT_VENDOR, None)
        elif key in running:
            out[key] = (RUNNING, running[key])
        elif key in finished:
            out[key] = (FINISHED, None)
        elif (p is None or p['archived'] or p['part_status'] in _UNSCHEDULABLE_PART_STATUSES
              or p['work_order_id'] in held):
            out[key] = (CANT_RUN, None)
        else:
            out[key] = (TO_DO, None)
    return out


def running_busy(tenant, timings: dict, labor_models: dict, now: datetime) -> dict:
    """{operator: [(start, end)]} datetimes each person is on running work they started:
    every open started visit (running_now), plan row or not, whatever its order's hold —
    grouped by (work order, step, start) as one load, timed as the machine runs that many
    pieces (or the attended part of it), ended no sooner than a minute from now. A step
    needing nobody books nobody. The span the solve, the carry and Dispatch all use."""
    from collections import defaultdict
    from datetime import timedelta
    from Tracker.models import Parts
    running = running_now(tenant)
    wo_of = dict(Parts.objects.filter(id__in={k[0] for k in running}).values_list('id', 'work_order_id'))  # tenant-safe: keyed to running visits
    loads: dict = defaultdict(int)
    for (part_id, step_id), r in running.items():
        if r.operator_id is not None:
            loads[(wo_of.get(part_id), step_id, r.started_at, r.operator_id)] += 1
    out: dict = defaultdict(list)
    for (_wo, step_id, started_at, op), n in loads.items():
        if labor_models.get(step_id, 'pool') == 'off':
            continue
        timing = timings.get(step_id)
        minutes = 0.0
        if timing is not None:
            minutes = (timing.operator_attended_time(n) if timing.attention_type != 'full'
                       else timing.machine_wall_time(n))
        end = started_at + timedelta(minutes=minutes)
        if timing is not None and timing.attention_type != 'full':
            if end > now:   # the attended part only: done with it, they're free
                out[op].append((now, end))
        else:
            out[op].append((now, expected_end(end, now)))
    return dict(out)


def done_at(row, now: datetime) -> datetime | None:
    """When a plan row's work is (or is expected to be) done: its actual end; running, its
    actual start plus its own length — a late start ends late — and never sooner than a
    minute from now; otherwise its planned end. What a successor waits for (a board move,
    an undo)."""
    if row.actual_end is not None:
        return row.actual_end
    if row.actual_start is not None:
        return expected_end(row.actual_start + (row.end_time - row.start_time), now)
    return row.end_time


def expected_end(planned_end: datetime, now: datetime) -> datetime:
    """When running work is expected to finish: as planned from its actual start, or —
    overrunning — a minute from now (the least the solver books for it, too)."""
    return max(planned_end, now + timedelta(minutes=1))
