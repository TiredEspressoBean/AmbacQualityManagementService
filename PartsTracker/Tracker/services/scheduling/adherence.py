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

    # Each op is counted ONCE, against the plan in force when it fell due: from when that
    # plan went live until the next one did (now, for the live one). Went live, not
    # solved: a committed draft governed nothing before its commit, and a solve that found
    # no plan never went live, so it ends nobody's window.
    schedules = list(ScheduleResult.objects  # tenant-safe: explicit tenant filter
                     .filter(tenant=tenant, is_draft=False, activated_at__isnull=False,
                             activated_at__lte=now)
                     .order_by('activated_at').values_list('id', 'activated_at', 'created_at'))
    # Started, not merely arrived: a part waiting in the queue past its slot is missed.
    # A visit COMPLETED without ever being started counts as worked (StepExecution.worked).
    # Its start as actuals stamp it (actuals.execution_start): started, else arrival for a
    # visit finished without being started.
    from Tracker.services.scheduling.actuals import execution_start
    visits: dict[tuple, list] = {}
    for vid, part_id, step_id, started_at, entered_at, exited_at, status in (
            StepExecution.objects.worked()  # tenant-safe: explicit tenant filter
            .filter(Q(started_at__lte=now) | Q(exited_at__lte=now), tenant=tenant, part_id__isnull=False)
            .values_list('id', 'part_id', 'step_id', 'started_at', 'entered_at', 'exited_at', 'status')):
        began = execution_start(started_at=started_at, entered_at=entered_at, exited_at=exited_at,
                                status=status)
        visits.setdefault((part_id, step_id), []).append((began, exited_at, vid))
    for vs in visits.values():
        vs.sort(key=lambda v: v[0])
    # A plan's due task is the op of the first visit still under way when that plan was
    # SOLVED (not finished before it — work already done when it was planned isn't its).
    # A visit that ended between the solve and go-live is done, not missed; one started
    # after the plan retired, re-planned by the next, is LATE against this plan's slot,
    # not "never started" plus a second row. No such visit: missed — a planned rework
    # revisit never started included (bounded by the solve, the first visit doesn't hide
    # it).
    # A re-solve never hides a slip (board ruling 10/26): a slot that had already BEGUN
    # when the next plan landed is one the op was due in, even though it hadn't ended; and
    # a plan solved after the visit started only re-pinned it at "now" — that task is
    # never its due task.
    due_of_visit: dict = {}             # visit id -> the due task it is judged against
    missed: dict[tuple, object] = {}
    for i, (sid, activated, solved) in enumerate(schedules):
        retired = schedules[i + 1][1] if i + 1 < len(schedules) else now
        if retired < since:
            continue
        cut = min(retired, now)
        for t in base.filter(schedule_id=sid, end_time__gte=max(since, activated), start_time__lt=cut):
            key = (t.part_id, t.step_id)
            v = next((v for v in visits.get(key, ()) if v[0] is not None
                      and (v[1] is None or v[1] >= solved)), None)
            if v is None:
                if t.actual_start is None and t.end_time < cut:
                    missed[key] = t   # a later schedule's miss replaces an earlier one
                continue
            if v[0] < solved:
                missed.pop(key, None)
                continue        # running when this plan was solved: a re-pin, not its slot
            held = due_of_visit.get(v[2])
            if held is None or t.end_time < held.end_time:
                due_of_visit[v[2]] = t   # the earliest plan it fell due under
            missed.pop(key, None)

    # Started in the window, or running: one row per visit. Judged against the slot it
    # fell due in where it had one (above); else the plan it started on.
    by_start = {(t.part_id, t.step_id, t.actual_start): t for t in started.values()}
    out = []
    for key, vs in visits.items():
        for began, ended, vid in vs:
            t = by_start.get((key[0], key[1], began))
            due = due_of_visit.get(vid)
            if t is None and due is None:
                continue
            if t is None and not (began >= since or ended is None):
                continue
            row_task = t or due
            out.append({
                'id': str((due or t).id), 'state': 'done' if ended else 'running',
                # False: it started before any schedule had it, so there is no plan to
                # judge it by — the board shows it uncoloured, outside adherence.
                'judged': due is not None or (t is not None and t.planned_end_at_start is not None),
                'planned_start': due.start_time if due is not None else (t.planned_start_at_start or t.start_time),
                'planned_end': due.end_time if due is not None else (t.planned_end_at_start or t.end_time),
                'actual_start': began, 'actual_end': ended,
                **_unit(row_task),
            })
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
