"""
Teardown batch services.

Creates a single Work Order that owns N RECEIVED cores and transitions them all
to IN_DISASSEMBLY in one atomic step. Used when an operator selects a batch of
cores on the inventory page and starts disassembly together.
"""
from __future__ import annotations

import logging
from django.db import transaction
from django.utils import timezone

from Tracker.models import Core, Processes, ProcessStatus, WorkOrder, WorkOrderStatus
from Tracker.services.mes.release import releases_on_start
from Tracker.services.reman.core import start_core_disassembly
from Tracker.services.reman.core_part import move_core

logger = logging.getLogger(__name__)


def eligible_disassembly_processes_for(core_type):
    """Return APPROVED disassembly Processes eligible for a given core_type.

    Drives the operator-facing teardown Process picker (Q1 shape D). When the
    list is empty, no teardown WO can be created for this core_type until an
    engineer flags at least one Process with `is_disassembly=True`.
    """
    return (
        Processes.objects
        .filter(  # tenant-safe: .objects auto-scopes to the request tenant
            part_type=core_type,
            is_disassembly=True,
            status=ProcessStatus.APPROVED,
            # `.objects` scopes by tenant but does NOT exclude soft-deleted rows, so
            # without this a voided teardown process stayed in the operator's picker.
            # A superseded version is archived when its successor is approved.
            archived=False,
            # A temporary change is a deviation for named work orders, not the line.
            is_temporary=False,
        )
        .order_by('name')
    )


def _in_force(process, core_type):
    """The version of `process`'s line in force now, if it's an eligible teardown
    process for `core_type` — or None. The stored default can be a superseded version:
    teardowns ran the old routing (reman hunt round 2, 3)."""
    from Tracker.services.change_control.rebase import find_current_approved
    current = find_current_approved(process)
    if eligible_disassembly_processes_for(core_type).filter(pk=current.pk).exists():
        return current
    return None


def _resolve_teardown_process(core_type, explicit: Processes | None) -> Processes:
    """Pick the process to use for the teardown WO.

    Resolution order (Q1 shape D):
    1. `explicit` if supplied (after validating eligibility).
    2. `core_type.default_disassembly_process` if set (canonical preference).
    3. Single-match shortcut — if exactly one eligible Process exists, use it.
    4. Otherwise: refuse and ask the caller to pick (automation paths surface
       a "pick one" task; UI flows route to the picker dialog).
    """
    if explicit is not None:
        if explicit.part_type_id != core_type.id:
            raise ValueError(
                "Provided process part_type does not match the cores' core_type",
            )
        if not explicit.is_disassembly:
            raise ValueError(
                f"Process {explicit.name} is not flagged as a disassembly process",
            )
        if explicit.status != ProcessStatus.APPROVED:
            raise ValueError(
                f"Process {explicit.name} is not APPROVED (status={explicit.status})",
            )
        if not eligible_disassembly_processes_for(core_type).filter(pk=explicit.pk).exists():
            raise ValueError(
                f"Process {explicit.name} v{explicit.version} isn't the version in force; "
                "pick the current one.")
        return explicit

    # The default's version in force — the picker's rule (eligible_disassembly_processes_
    # for), not the stored row, which may be superseded or deleted.
    default = core_type.default_disassembly_process
    current = _in_force(default, core_type) if default is not None else None
    if current is not None:
        return current

    eligible = list(eligible_disassembly_processes_for(core_type)[:2])
    if len(eligible) == 1:
        return eligible[0]
    if len(eligible) == 0:
        raise ValueError(
            f"No eligible disassembly Process found for core_type {core_type.name}; "
            "flag a Process with is_disassembly=True or pass process explicitly",
        )
    raise ValueError(
        f"Multiple eligible disassembly Processes for core_type {core_type.name}; "
        "operator must pick one or set core_type.default_disassembly_process",
    )


def start_teardown_batch(
    cores: list[Core],
    user,
    process: Processes | None = None,
) -> WorkOrder:
    """Create a teardown WO that owns the given cores and start disassembly.

    All `cores` must:
      - Share the same `core_type`.
      - Be in status RECEIVED.
      - Not currently be linked to a WorkOrder.

    Atomic: any validation failure or per-core transition error rolls back
    the whole batch including the WO creation.

    Under manual release only someone with release rights releases (ruling 12/30,
    teardown (b)): their start is released and under way; anyone else's is created
    unreleased with the cores on it, disassembly not started — it waits for the planner
    like a planned teardown, and the floor refuses it until then.
    """
    from Tracker.services.mes.release import manual_release
    shared_core_type, target_process = _validate_batch(cores, process)
    tenant = cores[0].tenant
    released = releases_on_start(user, tenant)
    starts = released or not manual_release(tenant)

    with transaction.atomic():
        wo = _create_teardown_work_order(
            tenant, shared_core_type, target_process, len(cores),
            status=WorkOrderStatus.IN_PROGRESS if starts else WorkOrderStatus.PENDING,
            notes=f"Teardown batch of {len(cores)} cores",
            released_by=user if released else None,
        )
        entry = _entry_step(target_process)
        for core in cores:
            # A core's position is its part's: put the UNIT on the work order, at the
            # route's first step — or there is nowhere to open it in the DWI runtime.
            move_core(core, work_order=wo, step=entry)
            if starts:
                start_core_disassembly(core, user)

        logger.info(
            "Teardown batch WO %s created with %d cores (core_type=%s)",
            wo.ERP_id, len(cores), shared_core_type.name,
        )
    return wo


def _validate_batch(cores, process):
    """The rules any teardown batch obeys, planned or started: one core type, every
    core RECEIVED and on no work order. Returns (core_type, process)."""
    if not cores:
        raise ValueError("cores list is empty")

    core_types = {c.core_type_id for c in cores}
    if len(core_types) > 1:
        raise ValueError("All cores must share the same core_type")
    shared_core_type = cores[0].core_type

    for core in cores:
        if core.status != 'RECEIVED':
            raise ValueError(
                f"Core {core.core_number} is not RECEIVED (status={core.status})",
            )
        if core.part.work_order_id is not None:
            raise ValueError(
                f"Core {core.core_number} is already linked to a work order",
            )
    return shared_core_type, _resolve_teardown_process(shared_core_type, process)


def _entry_step(process):
    """Where a unit enters this route: its authored entry point, else its first step
    by order — the rule ordinary work orders use. A teardown once linked its cores to
    the work order with NO step, which left the DWI runtime nothing to open."""
    entry = process.get_entry_step()   # entry point, else first by order (the one rule)
    if entry is None:
        raise ValueError(f"Process {process} has no steps to tear down on")
    return entry


def _create_teardown_work_order(tenant, core_type, process, quantity, *, status,
                                notes, expected_start=None, released_by=None):
    # `released_by`: a teardown started now by someone with release rights is released by
    # them (release.releases_on_start); anyone else's, and a planned one, waits for the
    # planner like any job — under manual release the floor refuses it until then.
    # A short sequential number in the house style — TD-<core prefix>-<year>-NNNN, e.g.
    # TD-INJ-2026-0001 — not TEARDOWN-<date>-<time>-<microseconds>-INJ (35 characters:
    # unreadable on a screen or aloud, and it widened every dispatch-list column).
    # Work-order numbers carry no unique constraint, so locking the core type serialises
    # its teardowns while the next number is taken (the sequence helper only locks the
    # last row, which doesn't stop two first-of-the-year numbers racing).
    from Tracker.models import PartTypes
    from Tracker.services.core.clock import tenant_today
    from Tracker.utils.sequences import generate_next_sequence

    code = (core_type.ID_prefix or 'CORE').strip().strip('-').upper() or 'CORE'
    with transaction.atomic():
        PartTypes.objects.select_for_update().filter(pk=core_type.pk).first()  # tenant-safe: by the core type's pk
        erp_id = generate_next_sequence(
            queryset=WorkOrder.objects, number_field='ERP_id',
            prefix=f"TD-{code}-{tenant_today(tenant).year}-", padding=4, tenant=tenant)
        return WorkOrder.objects.create(
            tenant=tenant,
            ERP_id=erp_id,
            workorder_status=status,
            quantity=quantity,
            process=process,
            expected_start=expected_start,
            notes=notes,
            released_at=timezone.now() if released_by is not None else None,
            released_by=released_by,
        )


def plan_teardown(cores: list[Core], user, *, start_by=None,
                  process: Processes | None = None) -> WorkOrder:
    """Commit cores to a teardown that starts later — what "accept" on a teardown
    proposal does.

    The same checks as `start_teardown_batch`, but nothing is started: the work order
    is PENDING and dated to `start_by`, and the cores stay RECEIVED. The scheduler
    places it like any other job (a unit with no current step enters at the process's
    first step), and disassembly begins on its own when an operator starts that first
    step (`services.reman.core_steps.on_step_started`). Starting now is still
    `start_teardown_batch`.

    Linking the cores is the commitment: from here they count as teardown already on
    its way, so the proposal that suggested them stops suggesting them.
    """
    shared_core_type, target_process = _validate_batch(cores, process)
    tenant = cores[0].tenant

    with transaction.atomic():
        wo = _create_teardown_work_order(
            tenant, shared_core_type, target_process, len(cores),
            status=WorkOrderStatus.PENDING,
            expected_start=start_by,
            notes=f"Planned teardown of {len(cores)} cores"
                  + (f", start by {start_by}" if start_by else ""),
        )
        entry = _entry_step(target_process)
        for core in cores:
            # A core's position is its part's: put the UNIT on the work order, at the
            # route's first step, where an operator will start it.
            move_core(core, work_order=wo, step=entry)

        logger.info(
            "Planned teardown WO %s: %d cores (core_type=%s), start by %s",
            wo.ERP_id, len(cores), shared_core_type.name, start_by,
        )
    return wo
