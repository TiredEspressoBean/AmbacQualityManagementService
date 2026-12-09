"""
DWI inline measurement capture — two-tier write per architectural decision #21.

Routine `MeasurementInput` substep captures land as process data
(`StepExecutionMeasurement`). When the parent substep has
`is_inspection_point=True`, the capture additionally creates an inspection
record (`QualityReports` + `MeasurementResult`), firing the existing
`record_quality_report_side_effects()` pipeline: auto-quarantine on out-of-
spec, `ncr.opened` notification to QA Manager, sampling fallback,
analytics updates.

Design references:
- `Documents/DIGITAL_WORK_INSTRUCTIONS_DESIGN.md` (decision #21)
- `services/qms/quality_report.py::record_quality_report_side_effects`

The semantic distinction (process data vs. inspection record) matches the
shape established MES/QMS systems (Plex, SAP QM, Aegis FactoryLogix, Siemens
Opcenter, iBASEt) use — AS9100 §8.5.1 and 21 CFR 820.80 treat in-process
monitoring and inspection-with-acceptance as separate activities. The
inspection-point flag on the substep keeps the audit meaning of
`QualityReports` sharp; auto-promoting every inline capture would dilute it.
"""
from __future__ import annotations

from typing import Optional

from django.db import transaction

from Tracker.models import (
    Equipments,
    MeasurementDefinition,
    MeasurementResult,
    QualityReports,
    StepExecution,
    StepExecutionMeasurement,
    Substep,
)
from Tracker.services.qms.quality_report import record_quality_report_side_effects


def record_dwi_measurement(
    step_execution: Optional[StepExecution] = None,
    substep: Substep = None,
    measurement_definition: MeasurementDefinition = None,
    value: Optional[float] = None,
    value_string: str = "",
    recorded_by=None,
    equipment: Optional[Equipments] = None,
    sample_number: Optional[int] = None,
    batch_execution=None,
) -> StepExecutionMeasurement:
    """Record a DWI MeasurementInput capture.

    Always writes a `StepExecutionMeasurement` row (Tier 1 — process data).
    If `substep.is_inspection_point` is True, additionally finds or creates a
    `QualityReports` row for this (step_execution, substep) tuple and attaches
    a `MeasurementResult` (Tier 2 — inspection record). The Tier 2 path fires
    `record_quality_report_side_effects()` when the report is created OR when
    a new measurement transitions the report into FAIL status.

    Args:
        step_execution: The StepExecution the operator is working when the
            measurement is captured. Per-part-per-step-per-visit, so per-part
            captures fall out naturally without needing a separate `part`
            argument.
        substep: The Substep the MeasurementInput node lives in. The
            `is_inspection_point` flag on this row drives the Tier 2 decision.
        measurement_definition: The spec the value is being compared to.
        value: Numeric reading. Either `value` or `value_string` should be set.
        value_string: Pass/fail or text-style reading. Set to "PASS" or "FAIL"
            for PASS_FAIL definitions.
        recorded_by: User capturing the measurement. Defaults to None (use the
            caller's request.user when invoked from a viewset).
        equipment: Optional gauge / fixture / instrument used.

    Returns:
        The `StepExecutionMeasurement` row that was created. Callers that need
        the Tier 2 report can query
        `QualityReports.objects.filter(step=..., part=...)` themselves.

    Raises:
        ValueError: If neither `value` nor `value_string` is provided, or the
            equipment is out of service (`gauge_refusal`).
    """
    if value is None and not value_string:
        raise ValueError(
            "record_dwi_measurement requires either `value` or `value_string`."
        )
    from Tracker.services.mes.equipment import gauge_refusal
    refusal = gauge_refusal(equipment)
    if refusal:
        raise ValueError(refusal)

    with transaction.atomic():
        # Tier 1: always write process data. SecureModel.save() auto-fills
        # tenant from the ContextVar; StepExecutionMeasurement.save() then
        # auto-evaluates is_within_spec from the definition. A reading targets
        # exactly one of step_execution / batch_execution (BATCH-scope readings
        # belong to the cycle, not to any one part).
        recapture = _is_recapture(substep, step_execution, batch_execution)
        prior_sem = None
        if recapture:
            # The reading this one re-captures: the same unit's, when the substep reads
            # several units of one characteristic — the newest of ANY unit was
            # superseded, so re-capturing unit 1 replaced unit 3 (quality hunt
            # 2026-12-09, P1).
            prior_sem = (StepExecutionMeasurement.objects  # tenant-safe: keyed to a scoped execution
                         .filter(step_execution=step_execution, batch_execution=batch_execution,
                                 substep=substep, measurement_definition=measurement_definition,
                                 sample_number=sample_number, is_current_version=True)
                         .order_by('-recorded_at').first())
        sem = _supersede_or_create(StepExecutionMeasurement, prior_sem, dict(
            step_execution=step_execution,
            batch_execution=batch_execution,
            measurement_definition=measurement_definition,
            value=value,
            string_value=value_string,
            recorded_by=recorded_by,
            equipment=equipment,
            substep=substep,
            sample_number=sample_number,
        ))

        # Tier 2: only when the substep is a binding inspection point.
        if substep.is_inspection_point:
            _promote_to_inspection_record(
                sem=sem,
                step_execution=step_execution,
                substep=substep,
                measurement_definition=measurement_definition,
                value=value,
                value_string=value_string,
                recorded_by=recorded_by,
                equipment=equipment,
                sample_number=sample_number,
                batch_execution=batch_execution,
                recapture=recapture,
            )

    return sem


def record_sample_reading(report, definition, sample_number, *, value_numeric=None,
                          value_pass_fail=None, user=None) -> MeasurementResult:
    """One unit's reading of one characteristic on an inspection: exactly one per
    (report, definition, unit). Idempotent — a re-flush (a network retry, or an
    inspector correcting a unit and re-submitting) UPDATES the reading instead of
    appending a duplicate, which double-counted the lot verdict.

    The one way to record a sampled reading (user ruling 2026-12-09): the DWI capture
    and the receiving page both call it — the page appended a row per submit, so a
    corrected reading never cleared its defect and Z1.9 counted duplicates (Q2).

    Saved whole, not through update_or_create: that saves only the given fields, so a
    corrected reading kept its old `is_within_spec` (save() recomputes it) and the
    defect stood — on the DWI's own path too."""
    by = user if (user and getattr(user, "is_authenticated", False)) else None
    reading = (MeasurementResult.objects  # tenant-safe: keyed to a scoped report
               .filter(report=report, definition=definition, sample_number=sample_number)
               .order_by('-created_at').first())
    if reading is None:
        return MeasurementResult.objects.create(
            report=report, definition=definition, sample_number=sample_number,
            value_numeric=value_numeric, value_pass_fail=value_pass_fail, created_by=by)
    reading.value_numeric = value_numeric
    reading.value_pass_fail = value_pass_fail
    reading.created_by = by
    reading.save()
    return reading


def _is_recapture(substep, step_execution, batch_execution) -> bool:
    """This substep was voided on this execution and is being captured again (its
    void reopened it for re-capture; no live completion yet)."""
    from Tracker.models import SubstepCompletion
    done = SubstepCompletion.objects.filter(  # tenant-safe: keyed to a scoped execution
        substep=substep, step_execution=step_execution, batch_execution=batch_execution)
    return done.filter(is_voided=True).exists() and not done.filter(is_voided=False).exists()


def _supersede_or_create(model, prior, fields: dict):
    """Write a reading; when it re-captures a voided one, as that reading's next version
    (user decision 2026-10-21): the old row stays, linked by `previous_version`, and is
    no longer current, so SPC, capability, pass/fail and the traveler read the new one.
    Readings aren't opted into create_new_version (they are records, not specs), so the
    chain is written directly."""
    if prior is None:
        return model.objects.create(**fields)
    model.unscoped.filter(pk=prior.pk).update(is_current_version=False)  # tenant-safe: one row by pk
    return model.objects.create(**fields, previous_version=prior, version=(prior.version or 1) + 1)


def _promote_to_inspection_record(
    *,
    sem: StepExecutionMeasurement,
    step_execution: Optional[StepExecution],
    substep: Substep,
    measurement_definition: MeasurementDefinition,
    value: Optional[float],
    value_string: str,
    recorded_by,
    equipment: Optional[Equipments],
    sample_number: Optional[int] = None,
    batch_execution=None,
    recapture: bool = False,
) -> None:
    """Find or create the QualityReports + create a MeasurementResult.

    Idempotent on the QualityReports lookup: one report per (step_execution,
    substep) — or (batch_execution, substep) for BATCH-scope readings —
    inspection event. Subsequent captures during the same substep attach as
    additional MeasurementResult rows under the existing report.

    Side effects (`record_quality_report_side_effects`) fire when:
    1. The QualityReports is created for the first time, OR
    2. A new MeasurementResult transitions the report's status into FAIL.

    Auto-quarantine, NCR notification, and sampling fallback are idempotent
    at the system level (setting same state again is a no-op; the
    `ncr.opened` event uses the QualityReports id as its idempotency key so
    repeated emits dedupe).
    """
    from Tracker.models import MaterialLot, OutsideProcessShipment

    if batch_execution is not None:
        # BATCH-scope reading: one report per (batch_execution, substep). The
        # cycle measurement (wash temp, cure time) belongs to the load, not a
        # part — so no auto-quarantine of an individual part here.
        step = batch_execution.step
        report_fields = {
            'batch_execution': batch_execution,
            'substep': substep,
        }
        report = (
            QualityReports.objects
            .filter(archived=False, batch_execution=batch_execution, substep=substep,
                    superseded_at__isnull=True)  # a superseded report stays as recorded
            .first()
        )
    elif step_execution is not None and step_execution.part_id is not None:
        step = step_execution.step
        # Part DWI: one report per (step_execution, substep) inspection event.
        part = step_execution.part
        report_fields = {
            'part': part,
            'step_execution': step_execution,
            'substep': substep,
        }
        report = (
            QualityReports.objects
            .filter(archived=False, step_execution=step_execution, substep=substep,
                    superseded_at__isnull=True)  # a superseded report stays as recorded
            .first()
        )
    else:
        # Receiving-style DWI: the subject is a MaterialLot (Flow A incoming) or
        # an OutsideProcessShipment (Flow B subcontract return). One inspection
        # per subject is opened up front (receiving_inspection.open_inspection /
        # outside_process.receive_parts_back), so reuse that subject-keyed report —
        # DWI captures append to it. Cores and other subjects have no
        # inspection-record promotion path in v1.
        step = step_execution.step
        subj = step_execution.subject_object
        if isinstance(subj, MaterialLot):
            report_fields = {'material_lot': subj}
            report = (
                QualityReports.objects
                .filter(archived=False, step=step, material_lot=subj)
                .order_by('-created_at').first()
            )
        elif isinstance(subj, OutsideProcessShipment):
            report_fields = {'osp_shipment': subj}
            report = (
                QualityReports.objects
                .filter(archived=False, step=step, osp_shipment=subj)
                .order_by('-created_at').first()
            )
        else:
            return

    is_new_report = report is None

    if is_new_report:
        # The measuring instrument is recorded on the StepExecutionMeasurement
        # (SEM.equipment) created by the caller — its metrology home; the report
        # carries equipment only via role-tagged QualityReportEquipment.
        report = QualityReports.objects.create(
            step=step,
            detected_by=recorded_by,
            sampling_method="inline_dwi",
            status="PENDING",  # set properly after the MeasurementResult is in
            **report_fields,
        )
        from Tracker.services.qms.quality_report import sync_personnel
        from Tracker.services.qms.report_supersede import link_replacement
        link_replacement(report)
        sync_personnel(report)
    elif 'material_lot' in report_fields or 'osp_shipment' in report_fields:
        # A receiving / OSP-return inspection opened at receipt names nobody: the first
        # person to record on it is its inspector and detector.
        from Tracker.services.qms.quality_report import claim_inspection
        claim_inspection(report, recorded_by)

    # Capture the report's status BEFORE adding the new measurement so we
    # can detect a PASS/PENDING → FAIL transition.
    prior_status = report.status

    # Auto-evaluates is_within_spec in MeasurementResult.save().
    if sample_number is not None:
        # Unit-by-unit: one reading per (report, definition, unit) — the shared capture.
        record_sample_reading(
            report, measurement_definition, sample_number, value_numeric=value,
            value_pass_fail=value_string if value_string in ("PASS", "FAIL") else None,
            user=recorded_by)
    else:
        # Part / single-pass DWI: multiple readings of one characteristic are legitimate
        # (re-measure, a late failing reading that flips the report to FAIL), so append.
        # (The operator runtime's flush-once guard covers retry duplication here.)
        # A re-capture after a void supersedes this characteristic's reading on the
        # report instead of adding a second one beside it.
        prior_mr = (MeasurementResult.objects.filter(report=report, definition=measurement_definition)
                    .order_by('-created_at').first()) if recapture else None
        _supersede_or_create(MeasurementResult, prior_mr, dict(
            report=report,
            definition=measurement_definition,
            value_numeric=value,
            value_pass_fail=value_string if value_string in ("PASS", "FAIL") else None,
            created_by=recorded_by,
            sample_number=sample_number,
        ))

    if 'material_lot' in report_fields:
        # A receiving lot's verdict is the sampling plan's: defectives vs Ac/Re once
        # n units are in. Any-OOS → FAIL / else PASS here failed the lot on its first
        # defective with Ac ≥ 1, passed it after one good reading, and — the verdict
        # already written — kept the lot out of Z1.4 switching (hunt 2026-11-10, N9/R1).
        # evaluate_lot_acceptance also fires the lot gate and counts the lot.
        from Tracker.services.qms.receiving_inspection import evaluate_lot_acceptance
        evaluate_lot_acceptance(report)
        new_status = report.status
    else:
        # Recompute report.status from the cumulative measurements: any out-of-
        # spec MeasurementResult → FAIL; otherwise PASS once any measurements
        # exist.
        new_status = _compute_report_status(report)
        if new_status != prior_status:
            report.status = new_status
            report.save(update_fields=["status"])

    # Fire side effects on first creation OR when the status transitions
    # into FAIL (auto-quarantine, ncr.opened, sampling fallback). Subsequent
    # measurements that keep the report in FAIL don't re-fire (would be
    # noise even though events are idempotent).
    #
    # Batch-cycle reports are excluded: every side effect here is part-scoped
    # (sampling-trigger state, auto-quarantine, sibling fallback-sampling), and
    # a batch report has no single part to react on — SamplingTriggerManager
    # would dereference a null part. A failed batch cycle is recorded as a FAIL
    # on the report (visible in the inbox); reacting to it is not v1 behavior.
    transitioning_into_fail = (prior_status != "FAIL" and new_status == "FAIL")
    if batch_execution is None:
        if is_new_report:
            record_quality_report_side_effects(report)
        elif transitioning_into_fail:
            # The create-time effects ran once already (sampling analytics, audit-log
            # link); running them again counted the inspection twice. A later FAIL gets
            # the FAIL consequences only (round-3 #16).
            from Tracker.services.qms.quality_report import (
                _apply_fail_consequences, on_report_failed)
            if report.part_id:
                on_report_failed(report, prior_status)
            else:
                # A lot / OSP report has no part, but its failure is still an NCR.
                _apply_fail_consequences(report)


def _compute_report_status(report: QualityReports) -> str:
    """Determine the QualityReports.status from its child MeasurementResults.

    - Any out-of-spec measurement → 'FAIL'
    - All in-spec, at least one present → 'PASS'
    - No measurements yet → 'PENDING' (shouldn't happen by the time we call
      this, but safe default)

    Now the one verdict rule (quality_report.resolve_report_status): the worst of the
    inspector's explicit verdict, the readings and the findings. Readings alone
    recomputed a FAIL the inspector entered first to PASS when an in-spec reading came
    after — a PASS report with its NCR open and the part quarantined (DWI hunt
    2026-12-09, V3). An explicit "Needs repair" stands while the readings are in spec,
    as it did.
    """
    from Tracker.services.qms.quality_report import resolve_report_status
    report.refresh_from_db(fields=["explicit_status"])
    return resolve_report_status(report)