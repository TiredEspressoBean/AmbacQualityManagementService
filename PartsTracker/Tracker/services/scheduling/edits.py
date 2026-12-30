"""Undo for direct manipulation of the board.

Before rippling, every Gantt edit was self-reversing: a drag moved one bar and dragging
it back restored it. A cascade breaks that — one drag can move a dozen downstream
operations, and no planner can reconstruct twelve positions by hand.

So each edit records the prior state of every task it touched, and undo puts them back.
Scoped to the schedule, most-recent-first, and an undone edit is marked rather than
deleted: what somebody tried is part of the record.

Undo restores POSITIONS, not the solver's opinion. The schedule stays stale afterwards,
because reversing a manual edit does not re-derive the plan any more than making one did.
"""
from __future__ import annotations

from django.db import transaction
from django.utils import timezone
from django.utils.dateparse import parse_datetime


class NothingToUndo(Exception):
    """No un-undone edit on this schedule."""


def edit_refusal(schedule) -> str | None:
    """Why a board edit on `schedule` can't be made now, or None. The one check every
    edit path reads (move, batch move, pin, regroup, reassign, undo), so no edit can
    silently vanish:

    - a solve or draft solve is running for the tenant: its go-live replaces the task
      rows, and the edit was lost with them;
    - the schedule is no longer in force (and isn't the draft being edited) — another
      plan went live since it was loaded.
    """
    from Tracker.models import OptimizationConfig, ScheduleResult
    from Tracker.services.scheduling.run_status import activity_refusal
    cfg = OptimizationConfig.objects.filter(tenant=schedule.tenant).first()  # tenant-safe: explicit tenant filter
    # A solve or a Dispatch truly in flight (run_status.in_flight): its write replaces or
    # overwrites the board, and the edit would be lost.
    refusal = activity_refusal(cfg)
    if refusal:
        return refusal.replace("wait for it to land", "edit when it lands")
    if schedule.is_draft and not schedule.archived:
        return None
    current = ScheduleResult.objects.in_force().filter(tenant=schedule.tenant).first()  # tenant-safe: explicit tenant filter
    if current is None or current.pk != schedule.pk:
        return "This plan is no longer the one in force — reload the board."
    return None


AT_VENDOR_REFUSAL = "That part is out at a vendor; its return can't be moved."


def work_states(tasks) -> dict:
    """What each task's work is now (running.work_now), read once for a set of tasks —
    pass it to task_refusal when checking many."""
    from Tracker.services.scheduling.running import work_now
    tasks = [t for t in tasks if t.part_id]
    if not tasks:
        return {}
    schedule = tasks[0].schedule
    return work_now(schedule.tenant, tasks, since=schedule.data_read_at or schedule.horizon_start)


def task_refusal(task, states=None) -> str | None:
    """Why `task` can't be put anywhere else, or None: running work is what's happening
    on the floor (its machine, its start, whoever started it), finished work is history,
    and a part at a vendor comes back when the vendor sends it. None is moved, merged,
    split, reassigned or undone into a new place. Read from the visits
    (running.work_now) as well as the row's own actuals."""
    from Tracker.services.scheduling import running
    state = (states if states is not None else work_states([task])).get((task.part_id, task.step_id),
                                                                       (running.TO_DO, None))[0]
    if state == running.AT_VENDOR:
        return AT_VENDOR_REFUSAL
    if task.actual_end is not None or state == running.FINISHED:
        return "That operation is finished; it can't be changed."
    if task.in_progress or task.actual_start is not None or state == running.RUNNING:
        return "That operation is running; it can't be changed."
    return None


def _plan_changed(schedule) -> None:
    """An edit to the live plan (an undo too) is a plan change: a draft solved before it
    doesn't carry it, so committing that draft goes live out of date
    (staleness.out_of_date)."""
    if schedule.is_draft:
        return
    from Tracker.models import OptimizationConfig
    OptimizationConfig.objects.filter(tenant=schedule.tenant).update(  # tenant-safe: explicit tenant filter
        plan_changed_at=timezone.now())


def record_edit(schedule, tasks, *, user=None, kind: str) -> None:
    """Snapshot `tasks` as they are ON DISK, before the caller's writes land.

    Called inside the caller's transaction with the in-memory objects already mutated —
    their rows are not, so a fresh read is exactly the prior state. That is the whole
    trick, and it is why this must be called before `save()` rather than after.

    Refuses (MoveRejected) an edit that would put running or finished work anywhere else
    (task_refusal) — every edit path records, so every path is checked here.
    """
    from Tracker.models.scheduling import ScheduledTask, ScheduleEdit

    ids = [t.id for t in tasks if t.id]
    if not ids:
        return
    # tenant-safe: explicit tenant filter
    prior = list(ScheduledTask.objects.filter(tenant=schedule.tenant, id__in=ids)
                 .values('id', 'start_time', 'end_time', 'is_pinned', 'machine_id',
                         'assigned_operator_id', 'operator_pinned'))
    # Every edit but a pin moves, merges, splits or reassigns what it records — some paths
    # record before they write, so the state is checked, not a before/after. Dispatch
    # writes the operator of a running op (whoever started it) on purpose.
    if kind not in ('pin', 'unpin', 'dispatch'):
        from Tracker.services.scheduling.manual_move import MoveRejected
        states = work_states(tasks)
        for t in tasks:
            if (why := task_refusal(t, states)):
                name = t.step.name if t.step_id else "That operation"
                raise MoveRejected(why.replace("That operation", f"'{name}'", 1))
    _plan_changed(schedule)
    # Machine and operator too: every board edit is recorded (moves, batches, pins,
    # reassignments, regroups), so Undo reverses the last one — it used to see only
    # single moves and, after a reassignment, undid an older move instead.
    payload = [{
        'task': str(r['id']),
        'start_time': r['start_time'].isoformat() if r['start_time'] else None,
        'end_time': r['end_time'].isoformat() if r['end_time'] else None,
        'is_pinned': r['is_pinned'],
        'machine': str(r['machine_id']) if r['machine_id'] else None,
        'operator': r['assigned_operator_id'],
        'operator_pinned': r['operator_pinned'],
    } for r in prior]
    if not payload:
        return
    ScheduleEdit.objects.create(
        tenant=schedule.tenant, schedule=schedule, kind=kind,
        payload=payload, created_by=user)


def last_undoable(schedule):
    """The most recent edit on this schedule that has not been undone, or None."""
    from Tracker.models.scheduling import ScheduleEdit
    # tenant-safe: reverse FK from an in-tenant ScheduleResult.
    return schedule.edits.filter(undone_at__isnull=True).order_by('-created_at').first()


def undo_last(schedule, *, user=None) -> dict:
    """Reverse the most recent edit. Returns `{kind, task_count}`.

    Tasks that no longer exist are skipped rather than failing the undo: a solve between
    the edit and the undo replaces the task rows wholesale, so some ids in an older
    payload may be gone. Restoring the ones that remain is better than refusing — and
    the schedule is marked stale either way, so the next solve reconciles.
    """
    from Tracker.models.scheduling import ScheduledTask

    edit = last_undoable(schedule)
    if edit is None:
        raise NothingToUndo("Nothing to undo on this schedule.")

    restored = 0
    with transaction.atomic():
        for row in (edit.payload or []):
            # tenant-safe: explicit tenant filter
            task = ScheduledTask.objects.filter(
                tenant=schedule.tenant, id=row['task']).first()
            if task is None:
                continue
            # Running or finished work is never changed by an undo (user ruling 12/30):
            # skipped, as a row a solve has since replaced is — not the whole undo refused.
            if task_refusal(task):
                continue
            # Nor into the past, or before a predecessor is done (a running one: its
            # actual start plus its length) — the checks a move makes (_validate_move).
            if row['start_time'] and parse_datetime(row['start_time']) != task.start_time:
                from Tracker.services.scheduling.manual_move import MoveRejected, _validate_move
                try:
                    _validate_move(task, parse_datetime(row['start_time']), schedule, check_successors=False)
                except MoveRejected:
                    continue
            # Parse back to datetimes. Django would accept the ISO strings on the way
            # to the database, but the in-memory instance would keep them — and the
            # next `str(task)` (auditlog does one on every save) formats start_time
            # with a datetime spec and dies on a str.
            task.start_time = parse_datetime(row['start_time']) if row['start_time'] else None
            task.end_time = parse_datetime(row['end_time']) if row['end_time'] else None
            task.is_pinned = row['is_pinned']
            fields = ['start_time', 'end_time', 'is_pinned']
            if 'machine' in row:   # recorded since 2026-12-07; older edits didn't carry it
                task.machine_id = row['machine']
                task.assigned_operator_id = row['operator']
                fields += ['machine', 'assigned_operator']
            if 'operator_pinned' in row:
                task.operator_pinned = row['operator_pinned']
                fields.append('operator_pinned')
            task.save(update_fields=fields)
            restored += 1

        edit.undone_at = timezone.now()
        edit.save(update_fields=['undone_at'])
        schedule.is_stale = True
        schedule.save(update_fields=['is_stale'])
        _plan_changed(schedule)   # an undo is a live edit like any other

    return {'kind': edit.kind, 'task_count': restored}
