"""Late-cause attribution (E7) — a post-solve heuristic.

For every task that finishes after its work order's due date, tag the single binding
constraint that best explains it, so a planner can see *why* an order is late and act on
it. This is a heuristic (not a formal critical-path proof): it picks the highest-priority
reason among material, labor, machine contention, release date, and lead time.

Runs after the schedule is written (`solve_schedule`), reading the persisted tasks + their
work orders. On-time tasks get an empty `late_cause`.
"""
from __future__ import annotations

from collections import defaultdict
from datetime import timedelta

# How close a preceding op on the same machine must end to this op's start for the delay to
# read as machine contention (covers back-to-back runs + changeover). Beyond this the
# machine sat idle, so the cause is elsewhere (release / lead time).
_CONTENTION_GAP = timedelta(minutes=60)


def attribute_late_causes(schedule) -> int:
    """Set `late_cause` on the schedule's late tasks (clear it on on-time ones). Returns the
    number of rows updated. tenant-safe: .objects auto-scopes to the request tenant, and
    every task belongs to `schedule` (already tenant-scoped)."""
    from Tracker.models import ScheduledTask

    tasks = list(
        # tenant-safe: `schedule` is a tenant-scoped row; its tasks belong to the same tenant.
        ScheduledTask.objects.filter(schedule=schedule).select_related(
            'part__work_order', 'step', 'machine')
    )
    if not tasks:
        return 0

    # The plant's day the schedule starts on — UTC's is already tomorrow on a New York
    # evening (batch 61, 2; line ~75 below already read the end this way).
    from Tracker.services.core.clock import plant_date
    horizon_start_date = plant_date(schedule.horizon_start, schedule.tenant)

    # A start tried and refused (a gate held it) is the plainest reason it runs late:
    # the refusal kept on the open visit (services/mes/start_refusals.py; item 11).
    from Tracker.models import StepExecution
    from Tracker.services.mes.start_refusals import as_cause
    refused = {(r['part_id'], r['step_id']): as_cause(r['last_refused_at'], r['last_refusal_message'])
               for r in StepExecution.objects.open()  # tenant-safe: parts from this schedule's tasks
               .filter(status='PENDING', last_refused_at__isnull=False,
                       part_id__in={t.part_id for t in tasks if t.part_id})
               .values('part_id', 'step_id', 'last_refused_at', 'last_refusal_message')}

    # Immediately-preceding op end per task on the same machine (for contention detection).
    # Per LOT, not per row: a lot is one row per part at one machine and time, and its own
    # siblings read as the job before it — every late multi-part lot blamed contention.
    by_machine: dict = defaultdict(dict)
    for t in tasks:
        if t.machine_id:
            key = (t.part.work_order_id if t.part_id else t.id, t.step_id,
                   t.start_time, t.end_time)
            by_machine[t.machine_id].setdefault(key, []).append(t)
    prev_end: dict = {}
    for lots in by_machine.values():
        ordered = sorted(lots.values(), key=lambda lot: lot[0].start_time)
        for i in range(1, len(ordered)):
            for t in ordered[i]:
                prev_end[t.id] = ordered[i - 1][0].end_time

    def _wo(t):
        return t.part.work_order if t.part_id else None

    # A due date is the plant's day: a task ending at 21:00 in New York on it is on time,
    # though UTC's date has already rolled (the sibling of inventory hunt 2026-12-08, P).
    from Tracker.services.core.clock import plant_tz
    tz = plant_tz(schedule.tenant)
    updated = []
    for t in tasks:
        wo = _wo(t)
        due = wo.expected_completion if wo else None
        late = bool(due and t.end_time and t.end_time.astimezone(tz).date() > due)

        cause = ""
        if late:
            if (t.part_id, t.step_id) in refused:
                cause = refused[(t.part_id, t.step_id)][:200]
            elif t.material_shortage:
                cause = "Material short — no incoming receipt"
            elif t.requires_operator and t.assigned_operator_id is None:
                cause = "Uncovered — no operator assigned"
            elif (t.machine_id and t.id in prev_end
                  and (t.start_time - prev_end[t.id]) <= _CONTENTION_GAP):
                cause = (f"Machine contention — {t.machine.name} busy"
                         if t.machine else "Machine contention")
            elif wo and wo.expected_start and wo.expected_start > horizon_start_date:
                cause = f"Late release — WO released {wo.expected_start:%b %d}"
            else:
                cause = "Tight lead time vs due date"

        if t.late_cause != cause:
            t.late_cause = cause
            updated.append(t)

    if updated:
        ScheduledTask.objects.bulk_update(updated, ['late_cause'])
    return len(updated)
