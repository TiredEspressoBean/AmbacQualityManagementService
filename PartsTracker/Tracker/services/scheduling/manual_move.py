"""Manual task move (Gantt drag-to-reschedule) — Layer 1.

Hybrid guard. On a drag-drop we re-check only the three *cheap, local* hard
constraints — horizon bounds, the work order's earliest-release gate, and route
precedence against this unit's already-scheduled neighbours — so an obviously
bad drop snaps back instantly with a reason. If those pass we pin the task at
the new time and mark the schedule stale; the next Solve is the authority on the
*global* constraints (machine no-overlap, sequence-dependent changeover,
cumulative capacity, operator shifts). A pin it can't keep there is freed and
reported with its reason, like any held operation.

Why not validate everything here: the solver already encodes those global
constraints (see solver.py); duplicating them in a standalone validator would
drift as the model evolves. Precedence reuses the solver's own `resolve_route`
for exactly that reason.
"""
from __future__ import annotations

from datetime import datetime, timedelta

from django.db import transaction
from django.utils import timezone

from .data import process_graph
from .routing import resolve_route


def _step_setup_cycle(step_id):
    """(setup_minutes, cycle_minutes) for a step from its `StepTiming`, or None when
    there's no usable timing. Used to size batch bars in the merge/break PREVIEW: a lot
    of N ≈ setup + N×cycle (one setup); a broken part ≈ setup + cycle. Approximate — the
    solver refines the exact number (PFD / machine-override / continuous) on re-solve."""
    from Tracker.models import StepTiming
    # archived=False — a cleared timing is soft-deleted, not removed. See data.py.
    t = StepTiming.objects.filter(step_id=step_id, archived=False).first()
    if t is None or not t.cycle_time_minutes:
        return None
    return (float(t.setup_minutes or 0), float(t.cycle_time_minutes))


def _lock_order(tasks) -> list:
    """The same rows in the same order, every time — so concurrent bulk writes take
    their row locks in one consistent sequence.

    Without this, each caller updated rows in whatever order its client happened to
    list them. Two overlapping writes then grabbed each other's rows and Postgres
    killed one with `deadlock detected` mid-transaction, which surfaced as a 500 on a
    perfectly ordinary drag. Ordering makes them queue instead of collide.
    """
    return sorted(tasks, key=lambda t: str(t.pk))


class MoveRejected(Exception):
    """A drag-drop violated a cheap local constraint; the move is refused."""


def _aware_start_of_day(d, tenant=None) -> datetime:
    """Midnight on date `d` on the plant's clock (clock.plant_midnight) — the active
    zone was UTC outside a request, putting a New York midnight at 19:00."""
    from Tracker.services.core.clock import plant_midnight
    return plant_midnight(d, tenant)


def _unit_sibling_tasks(task):
    """This unit's other scheduled tasks in the same schedule, keyed by step id."""
    from Tracker.models.scheduling import ScheduledTask

    qs = ScheduledTask.objects.filter(schedule_id=task.schedule_id).exclude(pk=task.pk)
    if not task.part_id:
        return {}
    qs = qs.filter(part_id=task.part_id)
    return {t.step_id: t for t in qs.select_related('step')}


def _route_successors(wo):
    """`step_id -> [successor step_ids]` along the unit's nominal route."""
    from collections import defaultdict
    nodes, edges = process_graph(wo.process_id)
    _, prec = resolve_route(None, nodes, edges)
    succ = defaultdict(list)
    for f, t in prec:
        succ[f].append(t)
    return succ


def ripple_forward(task, schedule) -> list:
    """Push this unit's UNPINNED downstream operations so precedence still holds
    after `task` moved later. Returns the tasks that moved (unsaved).

    This is what makes a forward move possible at all. The local guard used to REFUSE
    a move that would finish after a successor starts, which is every forward move on
    a job with downstream work already scheduled — i.e. the planner's most ordinary
    action was the one the board said no to. Shoving a step right and having the rest
    follow is the expected behaviour of every APS Gantt.

    The rule it establishes: **a pin is the only thing that stops a ripple.** That
    matches what a pin already means everywhere else here — a planner decided this, and
    the solver pays to break it. A pinned successor therefore rejects the move and says
    which one, so the planner can unpin it deliberately rather than being told "no".

    Scope is deliberately the ROUTE, not the resource. A rippled task can land on top of
    another job on the same machine; that is a global resource problem and CP-SAT owns
    it. Re-implementing no-overlap here would duplicate the solver badly and drift from
    it — the same reasoning the module header gives for not validating everything
    locally. The overlap is surfaced instead (see `violations.py`) so the planner can
    see what they made, and the next solve resolves it.

    Rippled tasks are NOT pinned: they moved as a consequence, not as a decision.
    Pinning them would freeze a knock-on effect and stop the solver improving it.
    """
    unit = task.part
    wo = getattr(unit, 'work_order', None) if unit else None
    if not (wo and wo.process_id and task.step_id):
        return []

    succ = _route_successors(wo)
    siblings = _unit_sibling_tasks(task)

    # A step is pushed again whenever a predecessor ends after it starts — not only the
    # first time it's reached. At a merge (split → parallel → merge) the short branch
    # pushed it once; marking it done there left the longer branch unable to push it,
    # and the merge started before its predecessor ended. Pushes only ever go later, so
    # on an acyclic route this ends; the origin step is never re-entered (cycle guard).
    moved: dict = {}
    queue = [task]
    while queue:
        cur = queue.pop(0)
        for sid in succ.get(cur.step_id, ()):
            if sid == task.step_id:
                continue
            nb = siblings.get(sid)
            if nb is None or nb.start_time is None or nb.end_time is None:
                continue
            if nb.start_time >= cur.end_time:
                continue            # already clear of its predecessor
            from .edits import task_refusal
            if task_refusal(nb):    # running or finished work never moves
                raise MoveRejected(
                    f"'{nb.step.name}' has already started, so nothing before it can move "
                    f"past its start.")
            if nb.is_pinned:
                raise MoveRejected(
                    f"'{nb.step.name}' is pinned at "
                    f"{timezone.localtime(nb.start_time):%b %d %H:%M} and would have to "
                    f"move. Unpin it, or move it first."
                )
            duration = nb.end_time - nb.start_time
            nb.start_time = cur.end_time
            nb.end_time = nb.start_time + duration
            if nb.end_time > schedule.horizon_end:
                raise MoveRejected(
                    f"That would push '{nb.step.name}' past the schedule horizon."
                )
            moved[nb.pk] = nb
            queue.append(nb)
    return list(moved.values())


def _validate_move(task, new_start: datetime, schedule, *, check_successors=True) -> datetime:
    """Run the cheap local checks (horizon, release, route precedence against this
    unit's already-scheduled neighbours) for a proposed move of `task` to `new_start`.
    Returns the resulting end time. Raises `MoveRejected(reason)`.

    `check_successors=False` when the caller is going to RIPPLE them instead — see
    `ripple_forward`. The predecessor check always stands: nothing may start before the
    operation it depends on has finished, and no amount of rippling downstream changes
    that.
    """
    duration = task.end_time - task.start_time
    new_end = new_start + duration

    # 0) Running or finished work stays where it is (edits.task_refusal, the one rule).
    from .edits import task_refusal
    if (why := task_refusal(task)):
        raise MoveRejected(why)

    # 1) Not in the past, and inside the horizon. The horizon's start is when the plan
    #    was solved, not a bound: the past is (nothing can be planned to have started
    #    already); the planner reads it on the plant's clock, an instant is the same.
    from django.utils import timezone
    if new_start < timezone.now():
        raise MoveRejected("That start is in the past.")
    if new_end > schedule.horizon_end:
        raise MoveRejected("That would push the task past the schedule horizon.")

    unit = task.part
    wo = getattr(unit, 'work_order', None) if unit else None

    # 2) Earliest-release gate: nothing starts before its work order is released.
    if wo and wo.expected_start and new_start < _aware_start_of_day(wo.expected_start, wo.tenant_id):
        raise MoveRejected(
            f"That start is before the work order's release date ({wo.expected_start:%b %d})."
        )

    # 3) Route precedence against this unit's already-scheduled neighbours.
    if wo and wo.process_id and task.step_id:
        nodes, edges = process_graph(wo.process_id)
        _, prec = resolve_route(None, nodes, edges)  # full nominal-route adjacency
        preds = {f for (f, t) in prec if t == task.step_id}
        succs = {t for (f, t) in prec if f == task.step_id}
        siblings = _unit_sibling_tasks(task)
        for sid in preds:
            nb = siblings.get(sid)
            # When it actually finished, if it has: one done early frees the slot after it.
            done_at = None
            if nb is not None:
                done_at = nb.actual_end or nb.end_time
                if nb.actual_end is None and (nb.in_progress or nb.actual_start is not None):
                    # Running: done when it's expected to be — an overrunning one isn't
                    # done at its planned end (running.expected_end).
                    from Tracker.services.scheduling.running import expected_end
                    done_at = expected_end(nb.end_time, timezone.now())
            if done_at and new_start < done_at:
                raise MoveRejected(
                    f"That would start before its predecessor step "
                    f"'{nb.step.name}' finishes."
                )
        if check_successors:
            for sid in succs:
                nb = siblings.get(sid)
                if nb and nb.start_time and new_end > nb.start_time:
                    raise MoveRejected(
                        f"That would finish after its successor step "
                        f"'{nb.step.name}' starts."
                    )
    return new_end


def move_task(task, new_start: datetime, *, ripple: bool = True, user=None):
    """Validate a drag-drop of `task` to `new_start`; on success pin it there, push any
    unpinned downstream operations that would now overlap it, mark the schedule stale,
    and return `(task, rippled_tasks)`. The task keeps its processing duration (a move
    shifts it, it does not resize). Raises `MoveRejected(reason)`.

    `ripple=False` restores the older behaviour — refuse rather than move successors —
    for a caller that wants the move judged in isolation.
    """
    from .edits import record_edit

    schedule = task.schedule
    new_end = _validate_move(task, new_start, schedule, check_successors=not ripple)

    task.start_time = new_start
    task.end_time = new_end
    rippled = ripple_forward(task, schedule) if ripple else []

    with transaction.atomic():
        # Snapshot BEFORE writing. The in-memory objects are already mutated, but their
        # rows are not, so a fresh read is the prior state. One undo then restores the
        # whole cascade — without it a drag that moved a dozen bars is irreversible by
        # hand, which is the property rippling takes away.
        record_edit(schedule, [task, *rippled], user=user, kind='move')
        task.is_pinned = True
        task.save(update_fields=['start_time', 'end_time', 'is_pinned'])
        for nb in rippled:
            nb.save(update_fields=['start_time', 'end_time'])
        schedule.is_stale = True
        schedule.save(update_fields=['is_stale'])
    return task, rippled


def move_batch(tasks, new_start: datetime, user=None):
    """Re-anchor a work-order batch (many parts of one WO at one operation) so its
    earliest part starts at `new_start`; every part shifts by the same delta, keeping
    the batch's internal spacing. Validates each part against its own neighbours and
    rejects the WHOLE move if any part fails (atomic). Pins the parts and marks the
    schedule stale. Returns the number of parts moved. Raises `MoveRejected`."""
    tasks = _lock_order(tasks)
    if not tasks:
        raise MoveRejected("No tasks in the batch.")
    schedule = tasks[0].schedule
    delta = new_start - min(t.start_time for t in tasks)

    # Validate every part at its shifted time before touching anything. Successors are
    # rippled, as move_task ripples them (one path): validating them refused every
    # forward move of a batch with downstream work scheduled.
    planned = []
    for task in tasks:
        ns = task.start_time + delta
        ne = _validate_move(task, ns, schedule, check_successors=False)
        planned.append((task, ns, ne))
    for task, ns, ne in planned:
        task.start_time, task.end_time = ns, ne
    batch_ids = {t.id for t in tasks}
    rippled: dict = {}
    for task in tasks:
        for nb in ripple_forward(task, schedule):
            if nb.id not in batch_ids:
                rippled[nb.id] = nb

    from .edits import record_edit
    with transaction.atomic():
        record_edit(schedule, [*tasks, *rippled.values()], user=user, kind='batch move')
        for task in tasks:
            task.is_pinned = True
            task.save(update_fields=['start_time', 'end_time', 'is_pinned'])
        for nb in rippled.values():
            nb.save(update_fields=['start_time', 'end_time'])
        schedule.is_stale = True
        schedule.save(update_fields=['is_stale'])
    return len(planned)


def pin_batch(tasks, is_pinned: bool, user=None):
    """Pin or unpin every part of a batch and mark the schedule stale. Returns the
    count."""
    from .edits import record_edit
    tasks = _lock_order(tasks)
    if not tasks:
        return 0
    schedule = tasks[0].schedule
    with transaction.atomic():
        record_edit(schedule, tasks, user=user, kind='pin' if is_pinned else 'unpin')
        for task in tasks:
            task.is_pinned = is_pinned
            task.save(update_fields=['is_pinned'])
        schedule.is_stale = True
        schedule.save(update_fields=['is_stale'])
    return len(tasks)


def reassign_machine(task, machine, user=None) -> dict:
    """Direct-manipulation machine reassignment: put `task` on `machine` and pin it so
    the solver keeps it there (machine-pin) on re-solve. Applies immediately. The choice
    is free within the step's machine list (ruling 11/16 c): one outside it is refused —
    accepted with a warning, the next solve freed it and Start Work refused it there.
    Marks the schedule stale. Returns {'warning': None}. Raises `MoveRejected`."""
    from Tracker.models import StepEquipmentAffinity

    from .edits import record_edit
    eligible = StepEquipmentAffinity.objects.filter(archived=False,  # tenant-safe: keyed to an in-tenant step
        step_id=task.step_id, equipment=machine).exists()
    if not eligible:
        raise MoveRejected(f"{machine.name} isn't one of the machines for '{task.step.name}'.")
    schedule = task.schedule
    with transaction.atomic():
        record_edit(schedule, [task], user=user, kind='machine change')
        task.machine = machine
        task.is_pinned = True
        task.save(update_fields=['machine', 'is_pinned'])
        schedule.is_stale = True
        schedule.save(update_fields=['is_stale'])
    return {'warning': None}


def reassign_operator(task, operator, user=None) -> dict:
    """Direct-manipulation operator (re)assignment / manual coverage of an attended task.
    `operator=None` clears the assignment. Applies immediately; warns — but does NOT
    block — if the operator isn't qualified for the step. Marks the schedule stale.
    Returns {'warning': str | None}."""
    warning = None
    if operator is not None:
        from Tracker.services.training import get_qualified_users_for_step
        # On this task's machine: its type may need its own training (item 9).
        from Tracker.services.mes.parts import authored_machine
        wo = task.part.work_order if task.part_id else None
        machine = task.machine or authored_machine(task.step_id)   # the gate's machine
        qualified = get_qualified_users_for_step(
            task.step, process=getattr(wo, 'process', None),
            equipment_type=getattr(machine, 'equipment_type', None), tenant=task.tenant)
        if not qualified.filter(pk=operator.pk).exists():
            name = operator.get_full_name() or operator.username
            warning = (f"{name} isn't trained for '{task.step.name}' — assigned anyway; "
                       f"verify qualification.")
    from .edits import record_edit
    schedule = task.schedule
    with transaction.atomic():
        record_edit(schedule, [task], user=user, kind='operator change')
        task.assigned_operator = operator
        # A hand choice is a pin for the operator: Dispatch keeps it. Clearing it hands
        # the op back to Dispatch.
        task.operator_pinned = operator is not None
        task.save(update_fields=['assigned_operator', 'operator_pinned'])
        schedule.is_stale = True
        schedule.save(update_fields=['is_stale'])
    return {'warning': warning}


def _merge_group(schedule, group, wo_id, step_id) -> int:
    """Merge one WO+step cohort's selected parts: unpin them and snap them onto the
    cohort's existing slot so the cell collapses now; the solver forms the final lot on
    re-solve. `group` is pre-sorted by start_time."""
    from Tracker.models import ScheduledTask

    rep = group[0]
    sel_ids = {t.id for t in group}
    # Target = an unpinned, scheduled sibling of the same WO+step NOT in this selection.
    # Fall back to the earliest selected task when the whole cell is being merged.
    # tenant-safe: schedule/part FKs constrain to the tenant.
    # Not a running or finished sibling: its slot is the floor's, already past — snapped
    # there, the next solve froze the cohort in the past (edits.task_refusal).
    cohort = (
        ScheduledTask.objects
        .filter(schedule=schedule, step_id=step_id,
                part__work_order_id=wo_id, is_pinned=False,
                actual_start__isnull=True, actual_end__isnull=True, in_progress=False)
        .exclude(id__in=sel_ids).exclude(part__isnull=True)
        .order_by('start_time').first()
    )
    base = max(cohort.start_time if cohort else rep.start_time, timezone.now())
    machine_id = cohort.machine_id if cohort else rep.machine_id
    # Preview length of the merged lot: one setup + N×cycle (saves the repeated setups).
    # Falls back to each task's own length when the step has no timing.
    sc = _step_setup_cycle(step_id)
    lot_dur = timedelta(minutes=sc[0] + sc[1] * len(group)) if sc else None
    for t in group:
        t.start_time = base
        t.end_time = base + (lot_dur if lot_dur is not None else (t.end_time - t.start_time))
        t.machine_id = machine_id
        t.is_pinned = False  # hand back to the solver — it batches the unpinned cohort
        t.save(update_fields=['start_time', 'end_time', 'machine_id', 'is_pinned'])
    return len(group)


def _break_group(schedule, group, step_id) -> int:
    """Break one WO+step cohort's selected parts into their own sequential, pinned slots
    (separate fixed bars). `group` is pre-sorted by start_time."""
    # Each broken-off part becomes its own lot → pays its own setup: preview length ≈
    # setup + cycle. Falls back to the task's own length without timing.
    sc = _step_setup_cycle(step_id)
    part_dur = timedelta(minutes=sc[0] + sc[1]) if sc else None
    cursor = max(group[0].start_time, timezone.now())   # pinned slots, never in the past
    for t in group:
        dur = part_dur if part_dur is not None else (t.end_time - t.start_time)
        t.start_time = cursor
        t.end_time = cursor + dur
        t.is_pinned = True
        t.save(update_fields=['start_time', 'end_time', 'is_pinned'])
        cursor = t.end_time
    return len(group)


def _record_by_schedule(tasks, user, kind) -> None:
    """One undo record per schedule a multi-selection touches (see edits.record_edit)."""
    from .edits import record_edit
    by_schedule: dict = {}
    for t in tasks:
        by_schedule.setdefault(t.schedule_id, (t.schedule, []))[1].append(t)
    for schedule, group in by_schedule.values():
        record_edit(schedule, group, user=user, kind=kind)


def bulk_reassign_machine(tasks, machine, user=None) -> dict:
    """Reassign several tasks onto `machine` at once (planner override) + pin them, like
    `reassign_machine` applied across a multi-selection: refused, whole, if the machine
    isn't in any selected step's machine list (reassign_machine's rule). Marks the
    affected schedule(s) stale. Returns {'changed': int, 'warnings': []}. Raises
    `MoveRejected`."""
    from Tracker.models import StepEquipmentAffinity

    tasks = _lock_order(tasks)
    if not tasks:
        return {'changed': 0, 'warnings': []}
    step_ids = {t.step_id for t in tasks}
    eligible_steps = set(
        StepEquipmentAffinity.objects  # tenant-safe: keyed to in-tenant steps
        .filter(archived=False, equipment=machine, step_id__in=step_ids)
        .values_list('step_id', flat=True)
    )
    outside = sorted({t.step.name for t in tasks if t.step_id not in eligible_steps})
    if outside:
        raise MoveRejected(f"{machine.name} isn't one of the machines for: {', '.join(outside)}.")
    schedules = {}
    with transaction.atomic():
        _record_by_schedule(tasks, user, 'machine change')
        for t in tasks:
            t.machine = machine
            t.is_pinned = True
            t.save(update_fields=['machine', 'is_pinned'])
            schedules[t.schedule_id] = t.schedule
        for sched in schedules.values():
            sched.is_stale = True
            sched.save(update_fields=['is_stale'])
    return {'changed': len(tasks), 'warnings': []}


def bulk_reassign_operator(tasks, operator, user=None) -> dict:
    """Assign (or clear, `operator=None`) one operator across several tasks at once —
    manual coverage of a multi-selection. Applies immediately; warns once, listing the
    steps the operator isn't trained for (never blocks). Marks the affected schedule(s)
    stale. Returns {'changed': int, 'warnings': [str]}."""
    tasks = _lock_order(tasks)
    if not tasks:
        return {'changed': 0, 'warnings': []}
    warnings = []
    if operator is not None:
        from Tracker.services.mes.parts import authored_machine
        from Tracker.services.training import get_qualified_users_for_step
        tenant = tasks[0].tenant
        # Judged as `reassign_operator` judges one task: for the order's process and on
        # the task's machine, whose type may need its own training (item 9). Asking of
        # the step alone missed both, so the bulk path said nothing the single one would.
        checked: dict = {}
        unqualified = set()
        for t in tasks:
            process = getattr(t.part.work_order, 'process', None) if t.part_id else None
            machine = t.machine or authored_machine(t.step_id)
            eq_type = getattr(machine, 'equipment_type', None)
            key = (t.step_id, getattr(process, 'id', None), getattr(eq_type, 'id', None))
            if key not in checked:
                checked[key] = get_qualified_users_for_step(
                    t.step, process=process, equipment_type=eq_type, tenant=tenant,
                ).filter(pk=operator.pk).exists()
            if not checked[key]:
                unqualified.add(t.step.name)
        if unqualified:
            name = operator.get_full_name() or operator.username
            warnings.append(
                f"{name} isn't trained for: {', '.join(sorted(unqualified))} — assigned anyway."
            )
    schedules = {}
    with transaction.atomic():
        _record_by_schedule(tasks, user, 'operator change')
        for t in tasks:
            t.assigned_operator = operator
            t.operator_pinned = operator is not None   # a hand choice: Dispatch keeps it
            t.save(update_fields=['assigned_operator', 'operator_pinned'])
            schedules[t.schedule_id] = t.schedule
        for sched in schedules.values():
            sched.is_stale = True
            sched.save(update_fields=['is_stale'])
    return {'changed': len(tasks), 'warnings': warnings}


def regroup_batch(tasks, merge: bool, user=None) -> int:
    """Direct-manipulation batch merge / break (Gantt), applied immediately like a drag.

    The batch key is the attribute (work order, step) — the cohort — matching how APS
    tools batch (by attribute/rule, engine-formed), not by hand-picking a target batch:
      `merge=True`  → REJOIN the WO+step cohort: UNPIN the parts so the solver batches
                      them with their cohort, and snap them onto the cohort's existing slot
                      (or the earliest selected, if the whole cell is selected) so the
                      cell collapses immediately. The solver forms the final batch on the
                      next Solve.
      `merge=False` → break the parts into their own sequential slots, PINNED → separate
                      fixed bars now. They stay apart while pinned; merge (unpin) hands
                      them back to the solver.

    A multi-select can span several WO+step cohorts (e.g. dragging a box over bars from
    two work orders); the selection is grouped by cohort and each group merges into — or
    breaks out of — its OWN cohort, never collapsed across work orders. Marks the
    schedule stale; the next Solve re-optimizes (soft pins). Cores are skipped (they carry
    no lot). Returns the number of tasks changed.
    """
    tasks = [t for t in tasks if t.part_id]  # cores carry no lot membership
    if not tasks:
        return 0
    schedule = tasks[0].schedule

    # Group the selection by cohort (work order + step) so a mixed multi-select stays
    # coherent — each cohort is regrouped independently.
    grouped: dict[tuple, list] = {}
    for t in tasks:
        grouped.setdefault((t.part.work_order_id, t.step_id), []).append(t)

    changed = 0
    with transaction.atomic():
        # Merging snaps the cohort's slot from rows outside the selection, but writes only
        # the selection: snapshotting it is enough to undo.
        _record_by_schedule(tasks, user, 'merge' if merge else 'split')
        for (wo_id, step_id), group in grouped.items():
            group.sort(key=lambda t: t.start_time)
            if merge:
                changed += _merge_group(schedule, group, wo_id, step_id)
            else:
                changed += _break_group(schedule, group, step_id)
        schedule.is_stale = True
        schedule.save(update_fields=['is_stale'])
    return changed
