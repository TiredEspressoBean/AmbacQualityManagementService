"""Equipment (machine) aggregate services.

An `Equipments` row is a *machine identity* that scheduling configuration hangs
off: its own `operating_shifts` M2M (per-machine calendar), the
`StepEquipmentAffinity` rows (which steps it can run, and how well), the
`WorkCenterChangeover` rows (sequence-dependent setup on it), its
`ContinuousMachine` profile, and the current work centres that list it in
`WorkCenter.equipment`. The scheduler reads all of these by equipment id.

The base `SecureModel.create_new_version` copies concrete columns into a NEW
row and flips the old one non-current — it skips M2Ms and knows nothing about
reverse references. Left alone, every content edit of a machine (rename, serial
number, calibration interval, an import) would drop its shift calendar and leave
its eligibility/setup configuration on the superseded row, so the solver's
machine world would silently drift. This service carries the configuration
forward, the way `services.mes.shifts` does for a Shift.

Deliberately NOT repointed — history stays where it happened:
`CalibrationRecord`, `DowntimeEvent`, `TimeEntry`, `StepExecutionEquipment`,
`QualityReportEquipment`, `FPIRecord`, `StepExecutionMeasurement`, and
`ScheduledTask.machine` (a solve's output, replaced wholesale by the next solve).

Also not repointed: `MeasurementDefinition.default_equipment` / `backup_equipment`.
MeasurementDefinition is itself a versioned spec, so rewriting its FK in place
would mutate a controlled row outside `create_new_version`.
"""
from __future__ import annotations

from django.db import transaction


def latest_planned_calibrations(records):
    """Of `records` (CalibrationRecords, in a tenant context), the latest per gauge —
    across its versions (latest_per_equipment) — of the gauges calibration planning
    covers (Equipments calibration_planned: current, not deleted, calibrated by its own
    rule, not retired). The one rule for "this gauge's calibration state", read by the
    calibration dashboard and the personal gauge nag: an exempt, deleted or retired
    gauge's last record is not overdue."""
    from Tracker.models import CalibrationRecord, Equipments
    planned = Equipments.objects.calibration_planned_chain_ids()  # tenant-safe: .objects auto-scopes
    # tenant-safe: ids from the caller's tenant-scoped records
    return (CalibrationRecord.objects.filter(id__in=records.values('id'), equipment_id__in=planned)
            .latest_per_equipment())


def set_production_machine(execution, machine) -> None:
    """Make `machine` the visit's one production machine (StepExecutionEquipment, role
    PRODUCTION), replacing any other. The only writer of that role on a visit: arrival
    stamps the planned machine, a load re-stamps it after a re-solve, and Start Work
    (gates.record_machine) records the machine actually used — each replaces. Gauges and
    tools sit alongside under their own roles."""
    from Tracker.models.qms import EquipmentRole, StepExecutionEquipment
    if machine is None or execution is None or not execution.pk:
        return
    (StepExecutionEquipment.objects  # tenant-safe: FK-correlated to a scoped visit
     .filter(step_execution=execution, role=EquipmentRole.PRODUCTION)
     .exclude(equipment=machine).delete())
    StepExecutionEquipment.objects.get_or_create(  # tenant-safe: FK-correlated to a scoped visit
        step_execution=execution, equipment=machine, role=EquipmentRole.PRODUCTION)


def production_link(execution):
    """The visit's production link (StepExecutionEquipment, role PRODUCTION) — one per
    visit, as set_production_machine keeps it. Every reader goes through here."""
    from Tracker.models.qms import EquipmentRole, StepExecutionEquipment
    if execution is None or not execution.pk:
        return None
    return (StepExecutionEquipment.objects  # tenant-safe: FK-correlated to a scoped visit
            .filter(step_execution=execution, role=EquipmentRole.PRODUCTION)
            .select_related('equipment').order_by('id').first())


def create_new_equipment_version(equipment, *, user=None, change_description=None,
                                 **field_updates):
    """Create a new version of an Equipments row and carry its configuration.

    - Copies the `operating_shifts` M2M (an explicit `operating_shifts=` in
      `field_updates` wins — M2M can't go through the base's `objects.create`).
    - Repoints `StepEquipmentAffinity`, `WorkCenterChangeover` and the
      `ContinuousMachine` profile to the new row.
    - Swaps the machine for its new version in the `equipment` list of every
      CURRENT work centre that holds it. Superseded work-centre versions keep
      the list they had — they are a record of that revision.
    """
    from Tracker.models import ContinuousMachine, Equipments

    shifts_override = field_updates.pop('operating_shifts', None)

    with transaction.atomic():
        new = super(Equipments, equipment).create_new_version(
            user=user, change_description=change_description, **field_updates,
        )
        new.operating_shifts.set(
            shifts_override if shifts_override is not None
            else equipment.operating_shifts.all()
        )

        # Configuration follows the machine identity to the new current row.
        # tenant-safe: reverse relations / rows keyed to an in-tenant equipment row.
        equipment.step_affinities.all().update(equipment=new.pk)
        equipment.changeovers.all().update(equipment=new.pk)
        ContinuousMachine.objects.filter(equipment=equipment).update(equipment=new.pk)

        for wc in equipment.work_centers.filter(is_current_version=True):
            wc.equipment.remove(equipment)
            wc.equipment.add(new)
    return new


# The marker an affinity archived with its machine carries (ArchiveReason.notes), so a
# restore can bring back exactly those — not ones a person archived on their own.
ARCHIVED_WITH_MACHINE = "Machine archived: {id}"


def archive_equipment(equipment, *, user=None) -> None:
    """Delete (archive) a machine, and close the links that make it a candidate for
    work: its `StepEquipmentAffinity` rows, archived in the same transaction, each
    marked `ARCHIVED_WITH_MACHINE`. A deleted machine left them open, so it stayed
    eligible — and ran lights-out, since the attended-only list skips deleted machines
    (scheduling hunt 2026-12-07; the schedulers also filter it on read).

    Work-centre membership is kept: it is a plain M2M with no archive flag or audit of
    its own, so removing it would lose the record of what the centre held, and every
    reader of it skips a deleted machine. History (calibration, downtime, executions,
    scheduled tasks) stays where it happened."""
    notes = ARCHIVED_WITH_MACHINE.format(id=equipment.id)
    with transaction.atomic():
        # tenant-safe: reverse FK from an in-tenant Equipments row.
        for a in equipment.step_affinities.filter(archived=False):
            a.archive(reason="obsolete", user=user, notes=notes)
        equipment.archive(reason="user_request", user=user)


def gauge_refusal(equipment) -> str | None:
    """Why a reading may not be recorded against `equipment`, or None if it may.

    A measurement taken with an OUT_OF_SERVICE gauge is retroactively suspect
    product, so every write path refuses it at the source. The calibration result is
    checked as well as the status flag, which is a copy of it an edit could get out
    of step with. A gauge past its calibration due date is refused too (user ruling
    2026-11-11 — it used to be recorded with a warning)."""
    from Tracker.models.mes_standard import EquipmentStatus
    if equipment is None:
        return None
    # A failed calibration also sets OUT_OF_SERVICE; name the more specific reason, as
    # the pickers do (frontend dwi/shared/gaugeUse.ts).
    if equipment.calibration_status == 'FAILED':
        return (f"Equipment '{equipment.name}': its last calibration failed — recalibrate it "
                f"or pick a different gauge.")
    if equipment.status == EquipmentStatus.OUT_OF_SERVICE:
        return (f"Equipment '{equipment.name}' is out of service — recalibrate it or pick a "
                f"different gauge.")
    if equipment.calibration_status == 'OVERDUE':
        due = equipment.next_calibration_due
        when = f"was due {due:%d %b %Y}" if due else "has never been calibrated"
        return (f"Equipment '{equipment.name}' is past its calibration — it {when}. "
                f"Recalibrate it or pick a different gauge.")
    return None


def check_status_change(equipment, new_status) -> None:
    """Refuse putting a machine back IN_SERVICE while its latest calibration failed.

    A FAIL calibration sets OUT_OF_SERVICE (work_order.apply_calibration_result_to_
    equipment) and that status is what the measurement-capture guard reads. A plain
    status edit used to clear it, returning a failed gauge to use with no passing
    calibration on record. Recording a PASS is the way back (it restores IN_SERVICE
    itself). Raises ValueError."""
    from Tracker.models.mes_standard import EquipmentStatus
    if (new_status == EquipmentStatus.IN_SERVICE and equipment.status != EquipmentStatus.IN_SERVICE
            and equipment.calibration_status == 'FAILED'):
        raise ValueError(f"{equipment.name}'s last calibration failed — record a passing "
                         f"calibration to return it to service.")
