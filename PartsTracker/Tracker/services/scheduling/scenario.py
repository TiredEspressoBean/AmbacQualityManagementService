"""What-if scenarios (Phase 5).

A solve can produce a **draft** schedule the planner reviews against the live one,
then **commits** (promotes it to the active schedule, superseding the old one) or
**discards** it. The live schedule is never disturbed until commit — the market's
top APS ask. Cross-aggregate state changes live here, not in the viewset.
"""
from __future__ import annotations

from datetime import timedelta

from django.db import transaction


def _latest_draft(tenant):
    from Tracker.models.scheduling import ScheduleResult
    return (ScheduleResult.objects.filter(archived=False, tenant=tenant, is_draft=True)
            .order_by('-created_at').first())


def _active(tenant):
    from Tracker.models.scheduling import ScheduleResult
    return ScheduleResult.objects.in_force().filter(tenant=tenant).first()


def _lock(tenant) -> None:
    """Serialise changes to which schedule is live: the tenant's row, locked to the end
    of the caller's transaction."""
    from Tracker.models import Tenant
    Tenant.objects.select_for_update().filter(pk=tenant.pk).first()


def go_live(tenant, schedule, *, superseded=None, fresh: bool = False, restamp: bool = True):
    """Make `schedule` the tenant's live one: retire whatever is live, then activate it
    and stamp when it went live (`activated_at`, which plan-vs-actual judges by).

    It carries its staleness (staleness.out_of_date): a draft solved before something
    changed, or a plan edited after solving, goes live stale — `fresh=True` for a solve
    that just finished. `restamp=False` keeps `activated_at` (a restored plan: when it
    first governed is history plan-vs-actual reads).

    Serialised on the tenant's row, so two solves (or a solve and a commit) finishing
    together can't both go live — each retired the other's predecessor and both stayed
    active. The one-active constraint backs this up. `superseded`, when given, records
    the plan this one replaced (a commit, so it can be taken back)."""
    from django.utils import timezone
    from Tracker.models.scheduling import ScheduleResult
    from Tracker.services.scheduling.staleness import out_of_date

    with transaction.atomic():
        _lock(tenant)
        ScheduleResult.objects.filter(tenant=tenant, is_active=True).exclude(
            pk=schedule.pk).update(is_active=False, is_stale=True)
        schedule.is_active = True
        schedule.is_draft = False
        schedule.is_stale = False if fresh else out_of_date(schedule)
        if restamp or schedule.activated_at is None:
            schedule.activated_at = timezone.now()
        fields = ['is_active', 'is_draft', 'is_stale', 'activated_at']
        if superseded is not None:
            schedule.superseded = superseded
            fields.append('superseded')
        schedule.save(update_fields=fields)
        # A running op keeps its real start and the plan it started on, whichever way
        # the plan went live (a solve, a commit, a restore), so plan-vs-actual still sees
        # it and judges it fairly.
        from Tracker.services.scheduling.actuals import carry_running_actuals
        carry_running_actuals(schedule)
        # And every visit since its data was read — started or finished while it solved,
        # or before a draft was committed — stamps its rows as it would have, had this
        # plan been live then (the visits decide, not the solver's in_progress flag).
        _stamp_visits_since(schedule)
    return schedule


def _stamp_visits_since(schedule) -> None:
    from django.db.models import Q
    from Tracker.models import StepExecution
    from Tracker.services.scheduling.actuals import record_execution_actuals
    since = schedule.data_read_at or schedule.horizon_start
    if since is None:
        return
    for se in StepExecution.objects.worked().filter(  # tenant-safe: explicit tenant filter
            Q(started_at__gte=since) | Q(exited_at__gte=since), tenant=schedule.tenant,
            part__isnull=False).order_by('started_at'):
        record_execution_actuals(se)


def _refuse_while_running(tenant) -> None:
    """Commit and restore wait for any run in flight (one activity at a time): a live solve
    landing replaced the commit, and a Dispatch wrote over it."""
    from Tracker.models import OptimizationConfig
    from Tracker.services.scheduling.run_status import activity_refusal
    refusal = activity_refusal(OptimizationConfig.objects.filter(tenant=tenant).first())  # tenant-safe: explicit tenant filter
    if refusal:
        raise ValueError(refusal)


def commit_draft(tenant):
    """Promote the current draft to the live schedule, superseding the previous live
    one. Returns the promoted ScheduleResult, or None when there's no draft.

    Raises ValueError for a draft with no plan in it: committing it would blank the live
    board, which a failed live solve is never allowed to do (write_back)."""
    from Tracker.models.scheduling import ScheduleResult

    _refuse_while_running(tenant)
    with transaction.atomic():
        # The draft is read under the tenant's lock: two commits read it outside, and
        # the second committed a draft the first had already promoted.
        _lock(tenant)
        draft = _latest_draft(tenant)
        if draft is None:
            return None
        if not draft.tasks.exists():
            raise ValueError("This what-if found no plan, so there is nothing to commit. "
                             "Discard it, or solve again.")
        live = _active(tenant)
        # Any stray older drafts are dropped on commit (scratch, cascade-deletes tasks).
        ScheduleResult.objects.filter(tenant=tenant, is_draft=True).exclude(pk=draft.pk).delete()
        # Live from now: a draft governs nothing between its solve and its commit.
        go_live(tenant, draft, superseded=live)
    return draft


def restore_previous(tenant, user, reason: str):
    """A what-if committed by mistake: the live schedule it replaced goes live again,
    and the committed one goes back to being a draft to review (user decision
    2026-10-26, Corrections #38). One step back only. The reason is kept as an edit of
    the restored schedule's `is_active`.

    Raises ValueError when there's nothing to restore, or no reason."""
    from django.contrib.contenttypes.models import ContentType
    from Tracker.models import RecordEdit
    from Tracker.models.scheduling import ScheduleResult

    reason = (reason or '').strip()
    if not reason:
        raise ValueError("Say why the previous plan is being restored.")
    _refuse_while_running(tenant)
    with transaction.atomic():
        _lock(tenant)
        live = _active(tenant)
        previous = live.superseded if live is not None else None
        if previous is None or previous.archived:
            raise ValueError("The live schedule wasn't committed over another one — there's "
                             "no previous plan to restore.")
        if _latest_draft(tenant) is not None:
            raise ValueError("A what-if draft is waiting — commit or discard it first.")
        RecordEdit.objects.create(
            tenant=tenant, content_type=ContentType.objects.get_for_model(ScheduleResult),
            object_id=previous.id, field_name='is_active', old_value='False', new_value='True',
            reason=reason, edited_by=user)
        live.is_active = False
        live.is_draft = True
        live.superseded = None  # one step back: the restored plan isn't undone again
        live.save(update_fields=['is_active', 'is_draft', 'superseded'])
        # Live again; when it first governed stays as it was (plan-vs-actual history).
        go_live(tenant, previous, restamp=False)
        # One step back: restoring again would reach further into the past.
        previous.superseded = None
        previous.save(update_fields=['superseded'])
    return previous


def discard_draft(tenant) -> int:
    """Delete the current draft(s) — scratch data, cascade-deletes their tasks.
    Returns how many schedules were removed."""
    from Tracker.models.scheduling import ScheduleResult
    n, _ = ScheduleResult.objects.filter(tenant=tenant, is_draft=True).delete()
    return n


def _summarize(sched) -> dict | None:
    if sched is None:
        return None
    tasks = list(sched.tasks.all())
    if tasks:
        makespan = int(
            (max(t.end_time for t in tasks) - min(t.start_time for t in tasks)).total_seconds() // 60
        )
    else:
        makespan = 0
    uncovered = sum(1 for t in tasks if t.requires_operator and t.assigned_operator_id is None)
    return {
        'schedule_id': str(sched.id),
        'solver_status': sched.solver_status,
        # Both solves stop within a proven gap of optimal; a difference smaller than
        # that may be the solver, not the change — the comparison shows it.
        'relative_gap': sched.relative_gap,
        'weighted_lateness': sched.weighted_lateness,
        'makespan_minutes': makespan,
        'task_count': len(tasks),
        'uncovered': uncovered,
    }


def _moved_task_count(live, draft) -> int:
    """Tasks the draft reschedules vs live — matched by unit+step, counting a change
    of start time or machine (and any task the draft adds).

    Starts are compared in absolute time, within a minute. The one exception is the
    clock: a task live had starting before the draft's "now" can start no earlier than
    that now in the draft, so one the draft starts right at its now hasn't moved.
    Allowing the whole gap between the two solves' starts instead let an old live plan
    hide every move smaller than its age."""
    def key(t):
        return (t.part_id, t.step_id)

    tol = timedelta(minutes=1)
    now = draft.horizon_start
    live_map = {key(t): t for t in live.tasks.all()}
    moved = 0
    for t in draft.tasks.all():
        prev = live_map.get(key(t))
        if prev is None or prev.machine_id != t.machine_id:
            moved += 1
        elif abs(prev.start_time - t.start_time) > tol and not (
                prev.start_time <= now and t.start_time <= now + tol):
            moved += 1
    return moved


def compare_draft(tenant) -> dict:
    """Live vs draft: each schedule's summary plus how many tasks the draft moves."""
    live = _active(tenant)
    draft = _latest_draft(tenant)
    return {
        'live': _summarize(live),
        'draft': _summarize(draft),
        'moved': _moved_task_count(live, draft) if (live and draft) else 0,
    }
