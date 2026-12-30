"""Capture execution actuals onto the schedule (capture-only).

When work on a part starts or finishes at a step, stamp the matching active-schedule
`ScheduledTask` with the real start/end. This is planned-vs-actual data for the
board and variance reporting — it deliberately does NOT re-time the plan or mark
the schedule stale: the solver already pins in-progress ops at solve time, and
routine step advances are intentionally not a re-solve trigger (see the reactive
signals in `Tracker/signals.py`).
"""
from __future__ import annotations


def execution_start(step_execution=None, *, started_at=None, entered_at=None, exited_at=None, status=None):
    """When work began: `started_at`. A visit COMPLETED without ever being started (an
    advance straight from the queue) falls back to its arrival — the best there is. Only
    a completion: a cancelled or rolled-back visit that never started did no work, and
    counting it put a phantom "done" in front of the real visit."""
    if step_execution is not None:
        started_at, entered_at = step_execution.started_at, step_execution.entered_at
        exited_at, status = step_execution.exited_at, step_execution.status
    if started_at is not None:
        return started_at
    return entered_at if exited_at is not None and status == 'COMPLETED' else None


def record_execution_actuals(step_execution) -> None:
    """Stamp `actual_start` / `actual_end` on the live schedule's task for this
    part/core + step, from the StepExecution's start/exit times.

    The start is `started_at`, when work began — not `entered_at`, which is arrival: a
    PENDING execution is a part waiting in the queue, and waiting is not running.

    No-op when there is no live schedule or no matching task. Bulk `.update()`
    (so no ScheduledTask post_save / auditlog / staleness) — capture only.
    """
    from Tracker.models.scheduling import ScheduledTask, ScheduleResult

    tenant_id = step_execution.tenant_id
    if not tenant_id or not step_execution.step_id:
        return
    if not step_execution.part_id:
        return
    unit = {'part_id': step_execution.part_id}

    # all_tenants + explicit tenant_id: fired from a signal, so the tenant
    # ContextVar isn't set. Only the live committed schedule carries actuals —
    # drafts are what-ifs.
    from django.db.models import Max, Q
    from Tracker.models import StepExecution
    live = ScheduledTask.all_tenants.filter(
        tenant_id=tenant_id, step_id=step_execution.step_id,
        # The schedule in force (ScheduleResult.in_force), across the FK.
        schedule__in=ScheduleResult.all_tenants.in_force().filter(tenant_id=tenant_id), **unit,
    )
    started = execution_start(step_execution)
    # A revisit has a plan of its own only in a schedule solved after the visit before it
    # ended (one that knew the part was coming back); with none it stays unjudged. And a
    # task already carrying another visit's actuals keeps them: a revisit took over the
    # first visit's task, its plan and its on-time result.
    prev_exit = (StepExecution.all_tenants.filter(  # tenant-safe: explicit tenant_id filter
        tenant_id=tenant_id, part_id=step_execution.part_id, step_id=step_execution.step_id,
        visit_number__lt=step_execution.visit_number or 1, archived=False)
        .aggregate(m=Max('exited_at'))['m'])
    if prev_exit is not None:
        live = live.filter(schedule__created_at__gt=prev_exit)
    live = live.filter(Q(actual_start__isnull=True) | Q(actual_start=started))
    if started is None:
        # Not work (execution_start, the worked() rule): a visit cancelled or rolled
        # back without ever starting stamps nothing — an end with no start read as
        # finished, and Dispatch skipped the op when the part came back.
        return
    live.update(actual_start=started, actual_end=step_execution.exited_at)
    # Freeze the plan as it stood when the op started: the task in the schedule that was
    # live at its start, which a re-solve since may have replaced — a running op is
    # re-pinned at "now" with a new end, and the finish is judged against the old one.
    if started is not None:
        # The plan LIVE at its start: by when each went live, not when it was solved —
        # a draft committed after the start wasn't the plan it ran under.
        started_on_qs = (ScheduledTask.all_tenants  # tenant-safe: explicit tenant_id filter
                         .filter(tenant_id=tenant_id, step_id=step_execution.step_id,
                                 schedule__is_draft=False,
                                 schedule__activated_at__lte=started, **unit))
        if prev_exit is not None:   # a revisit: only a plan made for it
            started_on_qs = started_on_qs.filter(schedule__created_at__gt=prev_exit)
        started_on = started_on_qs.order_by('-schedule__activated_at').values('start_time', 'end_time').first()
        # None: it started before any plan had it. There is no honest plan to judge it
        # against — the live task was solved around it — so the plan stays unset and the
        # board shows the op uncoloured, outside the adherence figure.
        if started_on is not None:
            live.filter(planned_end_at_start__isnull=True).update(
                planned_start_at_start=started_on['start_time'],
                planned_end_at_start=started_on['end_time'])


def carry_running_actuals(schedule) -> None:
    """After a re-solve: a task the solver marked running (`in_progress`) gets its real
    start, and the plan it started on, from the schedule it ran under — otherwise the new
    task has no actuals until the op finishes, and plan-vs-actual loses it meanwhile.

    Work already running before any schedule had it (a shop's first solve, a regenerate)
    has no prior task: its start comes from the open step execution, with no plan."""
    from Tracker.models import StepExecution
    from Tracker.models.scheduling import ScheduledTask

    for task in ScheduledTask.all_tenants.filter(  # tenant-safe: one schedule's own rows
            schedule=schedule, in_progress=True, part_id__isnull=False):
        # The running visit's own start: the prior task is THIS visit's (its actual start
        # is this start) — not an earlier visit's, whose plan and actuals a revisit
        # inherited by (part, step).
        started = (StepExecution.all_tenants.open()  # tenant-safe: explicit tenant_id filter
                   .filter(tenant_id=task.tenant_id, part_id=task.part_id, step_id=task.step_id,
                           started_at__isnull=False)
                   .order_by('-started_at').values_list('started_at', flat=True).first())
        if started is None:
            continue
        prior = (ScheduledTask.all_tenants  # tenant-safe: explicit tenant_id filter
                 .filter(tenant_id=task.tenant_id, part_id=task.part_id, step_id=task.step_id,
                         schedule__is_draft=False, actual_start=started)
                 .exclude(schedule=schedule)
                 .order_by('-schedule__created_at')
                 .values('actual_start', 'planned_start_at_start', 'planned_end_at_start')
                 .first())
        if prior is None:
            ScheduledTask.all_tenants.filter(pk=task.pk).update(  # tenant-safe: by pk of a scoped row
                actual_start=started)
            continue
        ScheduledTask.all_tenants.filter(pk=task.pk).update(  # tenant-safe: by pk of a scoped row
            actual_start=prior['actual_start'],
            planned_start_at_start=prior['planned_start_at_start'],
            planned_end_at_start=prior['planned_end_at_start'])
