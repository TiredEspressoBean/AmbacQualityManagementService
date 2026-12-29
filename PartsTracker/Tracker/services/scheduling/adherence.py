"""Plan vs actual — did the floor follow the schedule? (Planner track module 8.)

Each operation in the window, judged against the plan as it stood when it started
(`planned_*_at_start`, frozen when the actual start is stamped), never the current
re-solved plan — a re-solve pins a running op at "now" and would hide its slip.

Ops come from every schedule that was live, not only today's: a re-solve books only
the remaining work, so finished ops fall off the live schedule. Three kinds:

- done:    started and finished (actual start and end);
- running: started, not finished;
- missed:  due under the schedule that was live when it fell due, and never started.

Colouring (on time / early / late / very late) is the board's, from a tolerance the
planner sets; this returns the times only.
"""
from __future__ import annotations

from datetime import timedelta

from django.db.models import Q
from django.utils import timezone

MAX_DAYS = 31


def _unit(task) -> dict:
    part = task.part
    wo = part.work_order if part is not None and part.work_order_id else None
    return {
        'part_id': str(task.part_id) if task.part_id else None,
        'part_erp': part.ERP_id if part is not None else None,
        'work_order': wo.ERP_id if wo is not None else None,
        'step_name': task.step.name if task.step_id else None,
        'machine_name': task.machine.name if task.machine_id else None,
        'operator_name': (task.assigned_operator.get_full_name() or task.assigned_operator.username)
                         if task.assigned_operator_id else None,
    }


def adherence_ops(tenant, *, days: int = 7, now=None) -> list[dict]:
    """Every op started, running, or due-and-never-started in the last `days`."""
    from Tracker.models import StepExecution
    from Tracker.models.scheduling import ScheduledTask, ScheduleResult

    now = now or timezone.now()
    since = now - timedelta(days=max(1, min(days, MAX_DAYS)))
    base = (ScheduledTask.objects  # tenant-safe: explicit tenant filter
            .filter(tenant=tenant, schedule__is_draft=False, part_id__isnull=False)
            .select_related('part__work_order', 'step', 'machine', 'assigned_operator', 'schedule'))

    # Started in the window — or still running on the live schedule, however long ago it
    # started: the latest visit per part and step, a finished row first.
    started: dict[tuple, object] = {}
    in_window = Q(actual_start__gte=since) | Q(
        actual_start__isnull=False, actual_end__isnull=True,
        # The schedule in force (ScheduleResult.in_force), across the FK.
        schedule__in=ScheduleResult.objects.in_force().filter(tenant=tenant))
    for t in base.filter(in_window).order_by('actual_start', 'schedule__created_at'):
        key = (t.part_id, t.step_id)
        held = started.get(key)
        if held is None or t.actual_start > held.actual_start or (
                t.actual_start == held.actual_start and (t.actual_end is not None or held.actual_end is None)):
            started[key] = t

    out = []
    for t in started.values():
        out.append({
            'id': str(t.id), 'state': 'done' if t.actual_end else 'running',
            # False: it started before any schedule had it, so there is no plan to judge
            # it by — the board shows it uncoloured and leaves it out of adherence.
            'judged': t.planned_end_at_start is not None,
            'planned_start': t.planned_start_at_start or t.start_time,
            'planned_end': t.planned_end_at_start or t.end_time,
            'actual_start': t.actual_start, 'actual_end': t.actual_end,
            **_unit(t),
        })

    # Due and never started: judged by the schedule live when the op fell due — from
    # when it went live until the next one did (now, for the live one). Went live, not
    # solved: a committed draft governed nothing before its commit, and a solve that
    # found no plan never went live, so it ends nobody's window.
    schedules = list(ScheduleResult.objects  # tenant-safe: explicit tenant filter
                     .filter(tenant=tenant, is_draft=False, activated_at__isnull=False,
                             activated_at__lte=now)
                     .order_by('activated_at').values_list('id', 'activated_at'))
    # Started, not merely arrived: a part waiting in the queue past its slot is missed.
    # A visit advanced without ever being started counts as worked. A visit counts for a
    # schedule only if it was under way in that schedule's window (begun before the
    # window closed, not finished before it opened) — not "ever": a planned rework
    # revisit never started hid behind the first visit.
    visits: dict[tuple, list] = {}
    for part_id, step_id, started_at, exited_at in (
            StepExecution.objects  # tenant-safe: explicit tenant filter
            .filter(Q(started_at__lte=now) | Q(exited_at__lte=now), tenant=tenant, part_id__isnull=False)
            .values_list('part_id', 'step_id', 'started_at', 'exited_at')):
        visits.setdefault((part_id, step_id), []).append((started_at or exited_at, exited_at))
    missed: dict[tuple, object] = {}
    for i, (sid, activated) in enumerate(schedules):
        retired = schedules[i + 1][1] if i + 1 < len(schedules) else now
        if retired < since:
            continue
        # Judged only from the schedule's own going-live until the next one's: a
        # committed draft's tasks due before its commit governed nothing, and a plan
        # re-activated later is judged from then.
        for t in base.filter(schedule_id=sid, actual_start__isnull=True,
                             end_time__gte=max(since, activated), end_time__lt=min(retired, now)):
            key = (t.part_id, t.step_id)
            # Not "started at all in the window" (`started`): a task's actual start comes
            # from its visit, and the first visit's started task hid the revisit's miss.
            if any(began < retired and (ended is None or ended >= activated)
                   for began, ended in visits.get(key, ())):
                continue
            missed[key] = t   # a later schedule's miss replaces an earlier one
    # Why a missed op didn't begin, when a start was tried and refused: the refusal kept
    # on its open visit (services/mes/start_refusals.py; scheduling review item 11).
    from Tracker.services.mes.start_refusals import as_cause
    refused = {(r['part_id'], r['step_id']): as_cause(r['last_refused_at'], r['last_refusal_message'])
               for r in StepExecution.objects.open()  # tenant-safe: explicit tenant filter
               .filter(tenant=tenant, status='PENDING',
                       part_id__in={k[0] for k in missed}, last_refused_at__isnull=False)
               .values('part_id', 'step_id', 'last_refused_at', 'last_refusal_message')}
    for key, t in missed.items():
        out.append({
            'id': str(t.id), 'state': 'missed', 'judged': True,
            'planned_start': t.start_time, 'planned_end': t.end_time,
            'actual_start': None, 'actual_end': None,
            'missed_cause': refused.get(key),
            **_unit(t),
        })
    return out
