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


def expected_end(planned_end: datetime, now: datetime) -> datetime:
    """When running work is expected to finish: as planned from its actual start, or —
    overrunning — a minute from now (the least the solver books for it, too)."""
    return max(planned_end, now + timedelta(minutes=1))
