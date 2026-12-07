"""Machine overlaps a manual edit has created.

`ripple_forward` deliberately does not chase resource contention: a rippled task can
land on top of another job on the same machine, and CP-SAT owns no-overlap. That is the
right division — re-implementing it locally would duplicate the solver and drift from it
— but it obliges us to SHOW the overlap. A planner who pushed a job right and silently
double-booked a machine has made a mess they cannot see, and the schedule looks fine
until the next solve quietly moves something they thought they had decided.

Read-only and computed on demand: nothing is stored, because an overlap is a property of
the current positions and every solve rewrites those.
"""
from __future__ import annotations

from collections import defaultdict


def _overlapping_lots(schedule) -> list[tuple]:
    """`(machine_id, lot_a, lot_b)` for every pair of lots booked on one machine at once.

    A lot is written back as one row per part, all on the same machine at the same
    times (write_back), so the rows of a WO + step + slot are one booking, not a clash —
    counted as tasks, every multi-part lot read as a double-booking. A machine that runs
    several jobs at once (`batch_capacity`, concurrent) clashes only past that many.

    A sweep per machine rather than a pairwise scan: sort by start, and a lot overlaps
    only its immediate predecessors in that order, so this is O(n log n) in the number of
    lots on a machine rather than O(n²) across the schedule.

    Tasks with no machine are skipped — an operation that needs no equipment cannot
    contend for it. So are unscheduled tasks (no start/end).
    """
    # tenant-safe: reverse FK from an in-tenant ScheduleResult.
    rows = list(
        schedule.tasks
        .filter(machine__isnull=False, start_time__isnull=False, end_time__isnull=False)
        .select_related('machine', 'step', 'part')
        .order_by('machine_id', 'start_time')
    )

    lots: dict = {}
    for t in rows:
        key = (t.machine_id, t.part.work_order_id if t.part_id else t.id, t.step_id,
               t.start_time, t.end_time)
        lots.setdefault(key, []).append(t)
    by_machine: dict = defaultdict(list)
    for (machine_id, *_rest), lot in lots.items():
        by_machine[machine_id].append(lot)

    out = []
    for machine_id, mlots in by_machine.items():
        mlots.sort(key=lambda lot: lot[0].start_time)
        cap = _concurrent_capacity(mlots[0][0].machine)
        for i, la in enumerate(mlots):
            for lb in mlots[i + 1:]:
                if lb[0].start_time >= la[0].end_time:
                    break        # sorted by start: nothing later can overlap `la` either
                if cap > 1 and _peak(mlots, max(la[0].start_time, lb[0].start_time),
                                     min(la[0].end_time, lb[0].end_time)) <= cap:
                    continue     # within what the machine runs at once
                out.append((machine_id, la, lb))
    return out


def _concurrent_capacity(machine) -> int:
    """How many jobs a machine runs at once: `batch_capacity` for a concurrent batch
    resource (parallel stations), else 1. A CYCLE machine runs one load at a time."""
    from Tracker.models import Equipments
    if machine is None or machine.batch_mode == Equipments.BatchMode.CYCLE:
        return 1
    return max(1, machine.batch_capacity or 1)


def _peak(lots, start, end) -> int:
    """Most lots on the machine at once anywhere in [start, end): the count only rises
    where a lot starts, so checking `start` and each start inside the span is enough."""
    points = [start] + [lot[0].start_time for lot in lots if start < lot[0].start_time < end]
    return max(sum(1 for lot in lots if lot[0].start_time <= p < lot[0].end_time)
               for p in points)


def find_machine_overlaps(schedule) -> list[dict]:
    """Pairs of lots booked on the same machine at the same time, each named by its
    earliest task (see `_overlapping_lots`)."""
    out: list[dict] = []
    for machine_id, la, lb in _overlapping_lots(schedule):
        a, b = la[0], lb[0]
        out.append({
            'machine': str(machine_id),
            'machine_name': a.machine.name if a.machine else '',
            'tasks': [str(a.id), str(b.id)],
            'step_names': [a.step.name if a.step_id else '',
                           b.step.name if b.step_id else ''],
            'overlap_start': max(a.start_time, b.start_time),
            'overlap_end': min(a.end_time, b.end_time),
            # A pinned task in the pair is the one a planner put there, so it is
            # the one they will want to reconsider — the other is the solver's
            # and will move on its own at the next solve.
            'pinned': [a.is_pinned, b.is_pinned],
        })
    return out


def overlapping_task_ids(schedule) -> set:
    """Just the ids, for marking bars on the board — every row of each clashing lot."""
    ids = set()
    for _machine_id, la, lb in _overlapping_lots(schedule):
        ids.update(str(t.id) for t in la + lb)
    return ids
