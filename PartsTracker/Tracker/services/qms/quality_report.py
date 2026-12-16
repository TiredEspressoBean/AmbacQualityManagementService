"""
QualityReports aggregate services.

A report's resolution effects run when it RESOLVES — reaches PASS or FAIL — not when
its row is created (DWI hunt round 2, 2026-12-09, D1): `on_report_resolved` is the one
rule. A DWI inspection's report is created PENDING before its readings, so tied to
creation a passed DWI inspection never ran its PASS effects: the sampling state never
reverted a tightened ruleset, the gate never read the pass, and analytics and the
audit-log link were missing.

- Once per report (marked by `resolved_at`): the sampling-audit link and the analytics
  count.
- On a move into PASS: the part's sampling state and the step's gate.
- On a move into FAIL: the FAIL consequences — sampling state and gate, quarantine,
  the step-failure notice.

Every path that creates or resolves a report calls it: `set_report_status` (DWI),
`record_quality_report_side_effects` (a report created resolved: the form, NCR, FPI),
the form's edit. The disposition is opened by the post_save signal on any save at
FAIL, so the status change must be a real save, never a queryset .update().
"""
from __future__ import annotations

from Tracker.models import PartsStatus, SamplingTriggerManager
from Tracker.models import part_status_meaning as status_meaning


# --- who did what: the role-tagged personnel record ---------------------------------
#
# `QualityReportPersonnel` (role per user) is the record of who detected, operated,
# verified, inspected or witnessed. The flat `detected_by` / `verified_by` / `operators`
# columns are deprecated but still written by the paths that create reports;
# `sync_personnel` carries the detector and verifier into role rows (migration 0291 did
# the same for existing reports). Readers go through `QualityReports.primary_detector` /
# `primary_verifier` / `operator_list` (and `detected_by_q` for filters), so they see
# one record whichever path wrote it.

def sync_personnel(report) -> None:
    """Make the report's DETECTED_BY / VERIFIED_BY rows agree with its deprecated
    `detected_by` / `verified_by` columns: the column's user gets a row, and an
    *unsigned* row for anyone else is dropped (a signed one is an attestation and
    stays).

    Operators aren't synced: the manual form edits the deprecated `operators` list,
    which is empty on a captured report, so pruning OPERATOR rows from it would delete
    the operator capture recorded. `operator_list` reads both instead."""
    from Tracker.models.qms import PersonnelRole, QualityReportPersonnel

    links = QualityReportPersonnel.objects.filter(quality_report=report)
    for role, user_id in ((PersonnelRole.DETECTED_BY, report.detected_by_id),
                          (PersonnelRole.VERIFIED_BY, report.verified_by_id)):
        stale = links.filter(role=role, signed_at__isnull=True)
        if user_id:
            stale = stale.exclude(user_id=user_id)
            QualityReportPersonnel.objects.get_or_create(quality_report=report, user_id=user_id, role=role)
        stale.delete()
    # Drop any prefetched rows so accessors read what's now stored.
    getattr(report, "_prefetched_objects_cache", {}).pop("personnel_links", None)


def claim_inspection(report, user) -> None:
    """The first person to record on an unattributed inspection becomes its inspector
    and detector. A receiving / OSP-return inspection opened at receipt names nobody —
    whoever received the goods isn't who inspects them — so attribution waits for the
    first reading or verdict. No-op once anyone is named, or without a signed-in user."""
    from Tracker.models.qms import PersonnelRole, QualityReportPersonnel

    if user is None or not getattr(user, "is_authenticated", False) or report.detected_by_id:
        return
    if QualityReportPersonnel.objects.filter(
            quality_report=report,
            role__in=(PersonnelRole.DETECTED_BY, PersonnelRole.INSPECTOR)).exists():
        return
    report.detected_by = user
    report.save(update_fields=["detected_by"])
    QualityReportPersonnel.objects.get_or_create(quality_report=report, user=user,
                                                 role=PersonnelRole.INSPECTOR)
    sync_personnel(report)


def detected_by_q(user):
    """Q for reports `user` detected — the detector role, the inspector who opened a
    receiving / OSP inspection, or (older rows) the deprecated column. Use .distinct()."""
    from django.db.models import Q
    from Tracker.models.qms import PersonnelRole
    return (Q(personnel_links__user=user,
              personnel_links__role__in=(PersonnelRole.DETECTED_BY, PersonnelRole.INSPECTOR))
            | Q(detected_by=user))


def visit_reports(part, step, step_execution=None):
    """`part`'s reports at `step` for this visit, latest first: tied to the visit, or
    untied and made since it began; never voided (archived) or superseded. With no
    visit recorded, every live report at the step.

    The one rule for "this visit's evidence" (user rulings 2026-12-08 and 2026-12-09):
    the sampling gate and decision routing both read it. Routing read the latest report
    from ANY visit, voided ones included, so an old FAIL routed a later visit to rework
    and an old PASS sent an uninspected one on (batch 16, 10b/10d)."""
    from django.db.models import Q
    from Tracker.models import QualityReports
    reports = QualityReports.objects.filter(  # tenant-safe: FK-correlated to a scoped part
        part=part, step=step, archived=False, superseded_at__isnull=True)
    if step_execution is not None:
        began = step_execution.entered_at or step_execution.started_at
        unlinked = Q(step_execution__isnull=True) & (Q(created_at__gte=began) if began else Q())
        reports = reports.filter(Q(step_execution=step_execution) | unlinked)
    return reports.order_by('-created_at')


def report_visit_id(report):
    """The visit (StepExecution id) `report` belongs to: the one it is tied to, else its
    unit's latest visit at the step that had begun when it was made — visit_reports' rule
    from the report's side. None with no visit recorded. The quality gate groups by it: an
    untied report grouped by unit put a reworked unit's passing re-inspection with its
    earlier failure (quality hunt 1 round 5, 8)."""
    from django.db.models import Q
    from Tracker.models import StepExecution
    if report.step_execution_id:
        return report.step_execution_id
    if not report.part_id or not report.step_id:
        return None
    visit = (StepExecution.objects  # tenant-safe: FK-correlated to a scoped part
             .filter(part_id=report.part_id, step_id=report.step_id, archived=False)
             .filter(Q(entered_at__lte=report.created_at)
                     | Q(entered_at__isnull=True, started_at__lte=report.created_at))
             .order_by('-visit_number', '-entered_at').values_list('id', flat=True).first())
    return visit


# Worst first (user ruling 2026-12-09): a check with a visual result and a measured one has
# two reports on the visit, and the newest was routinely a PENDING placeholder.
VERDICT_ORDER = ('FAIL', 'REPAIR', 'PENDING', 'PASS')


def visit_verdict(part, step, step_execution=None):
    """(verdict, report) for this visit (visit_reports): the WORST of its live reports —
    FAIL over REPAIR over PENDING over PASS — and the latest report carrying it; (None,
    None) with no report. The one rule for decision routing and the decision panel's
    suggestion. PENDING means the inspection isn't done: the unit waits."""
    reports = list(visit_reports(part, step, step_execution))
    for verdict in VERDICT_ORDER:
        report = next((r for r in reports if r.status == verdict), None)
        if report is not None:
            return verdict, report
    return None, None


def resolve_report_status(report, *, submitted: bool = False) -> str:
    """A report's status: the WORST (VERDICT_ORDER) of the inspector's explicit verdict
    (`explicit_status`), its readings (any out of spec → FAIL, else PASS) and its
    findings (a defect or an annotation → FAIL). User ruling 2026-12-09, as for two
    reports on one visit. An explicit Pending waits — never overwritten to PASS — and a
    derived status never overrides or blocks an explicit one.

    With no evidence at all: PENDING, or PASS once the substep is `submitted` (an
    inspection point completed with nothing found).

    The one rule — `_apply_status`, the substep rollup and inline_capture's per-reading
    status all call it. Each had its own: an in-spec reading set PASS, then the
    inspector's FAIL was refused as rewriting it (V1); an explicit Pending was rolled up
    to PASS (V2); a FAIL entered before an in-spec reading was recomputed to PASS, with
    its NCR open (V3); a major defect after an in-spec reading left the report PASS with
    no NCR (V4)."""
    from Tracker.models import QualityReportDefect
    found = []
    # Only ever an inspector's verdict, REPAIR counts as one on rows from before
    # explicit_status too.
    verdict = report.explicit_status or ("REPAIR" if report.status == "REPAIR" else "")
    if verdict:
        found.append(verdict)
    readings = list(report.measurements.all())
    if readings:
        found.append("FAIL" if any(m.is_within_spec is False for m in readings) else "PASS")
    if report.pk:
        # Findings only: a rework's "defects corrected" rows are work done (F3).
        defects = QualityReportDefect.objects.filter(report=report).findings()  # tenant-safe: keyed to a scoped report
        if verdict:
            # An inspector's verdict is overridden only by a MAJOR or CRITICAL defect (or
            # an out-of-spec reading, above). A MINOR one is recorded with it and counts
            # in defect analytics — no NCR, no quarantine (user ruling 2026-12-09).
            if defects.filter(severity__in=("MAJOR", "CRITICAL")).exists():
                found.append("FAIL")
        elif report.annotations.exists() or defects.exists():
            # No verdict given: the findings are the only evidence, so any of them fails
            # it, as before.
            found.append("FAIL")
    if not found:
        return "PASS" if submitted else "PENDING"
    return next(v for v in VERDICT_ORDER if v in found)


def set_report_status(report, *, submitted: bool = False) -> bool:
    """Write `resolve_report_status` to the report when it changed, with the resolution
    effects (`on_report_resolved`) on the move — a real save: the disposition signal and
    quarantine must see the transition. Returns whether it changed."""
    report.refresh_from_db(fields=["status", "explicit_status"])
    prior = report.status
    new = resolve_report_status(report, submitted=submitted)
    if new == prior:
        return False
    report.status = new
    report.save(update_fields=["status"])
    on_report_resolved(report, prior)
    return True


def record_quality_report_side_effects(report) -> None:
    """The resolution effects for a report CREATED at its status (the form, an NCR's
    failure, an FPI's): `on_report_resolved` from nothing. A report created PENDING gets
    them later, when it resolves. Call once, after the row is saved."""
    on_report_resolved(report, None)


RESOLVED = ("PASS", "FAIL")


def on_report_resolved(report, prior_status) -> bool:
    """The one rule for what a report's result sets off (DWI hunt round 2, D1). Runs
    when `report` has just moved from `prior_status` (None: just created) to its current
    status; a no-op unless that is a move into PASS or FAIL.

    - First resolution only (claimed atomically on `resolved_at`): the link to the
      sampling decision that called for it, and the analytics count.
    - Into PASS: the part's sampling state (a tightened or fallback ruleset reverts on
      enough passes) and the step's gate, which reads passes too (P5).
    - Into FAIL: `_apply_fail_consequences` — sampling state and gate, quarantine, the
      step-failure notice.

    A batch cycle's report has no single part to react on (the disposition signal
    contains the load); a lot's or a return's has no part either — the lot / shipment
    flow decides those (evaluate_lot_acceptance, evaluate_return_acceptance). Returns
    whether anything ran."""
    status = report.status
    if status == prior_status or status not in RESOLVED:
        return False
    if report.batch_execution_id or report.part_id is None:
        return False
    from django.utils import timezone
    from Tracker.models import QualityReports
    first = QualityReports.objects.filter(  # tenant-safe: keyed to one scoped report
        pk=report.pk, resolved_at__isnull=True).update(resolved_at=timezone.now()) == 1
    if first:
        _link_sampling_audit_log(report)
    if status == "PASS":
        SamplingTriggerManager(report.part, "PASS").update_state()
        _trigger_sampling_fallback(report)   # idempotent per window
    else:
        _apply_fail_consequences(report)
    if first or status == "FAIL":
        # Counted once as sampled; a later move into FAIL counts its defect.
        _update_sampling_analytics(report, sampled=first)
    return True


# A failure quarantines every unit it reaches except the ones gone for good (ruling
# 2026-11-11, ISO 9001 8.7: stock and awaiting-pickup units are held, or they ship). One
# set for a part's failure and a failed batch cycle (batch_disposition).
NOT_QUARANTINED_ON_FAIL = status_meaning.NOT_QUARANTINED_ON_FAIL
_NOT_QUARANTINED_ON_FAIL = NOT_QUARANTINED_ON_FAIL


def _apply_fail_consequences(report) -> None:
    # A report with no part (a receiving lot, an OSP return) has no sampling state or
    # part to quarantine — the lot/shipment flow contains it — but is still an NCR.
    if report.part:
        SamplingTriggerManager(report.part, "FAIL").update_state()
    _trigger_sampling_fallback(report)
    if report.part:
        # A part already shipped, scrapped, cancelled or completed isn't put back in
        # quarantine: that rewrote where it is (hunt #18). The finding still stands —
        # NCR and disposition — and decides what happens to it.
        if report.part.part_status not in _NOT_QUARANTINED_ON_FAIL:
            from Tracker.services.mes.part_status import quarantine
            quarantine(report.part)
        _notify_step_failure(report)
    # ncr.opened is the NCR's, sent once when it's raised (services/qms/ncr.announce).


def _notify_step_failure(report) -> None:
    """Fire the STEP_FAILURE event for the rule dispatcher.

    Scope is the Step the part was at. Rules scoped at that Step — or
    tenant-wide rules with null scope — will match and enqueue
    NotificationTask rows for their recipients. Runs inside the caller's
    tenant context.
    """
    from Tracker.models import StepExecution
    from Tracker.services.core.notifications import emit
    from Tracker.services.qms.events import StepFailurePayload

    part = report.part
    # The step the failure was found at (the report's), not the part's current one (P6).
    step = report.step or getattr(part, 'step', None)

    # Current StepExecution for this part+step. Phase 3 rules can match on
    # this via `payload.step_execution_id` if they need to route to the
    # current operator; the legacy `step_execution_assignee` resolver is
    # gone, replaced by personal rules with CEL conditions.
    # The open visit, else the latest. order_by('exited_at') put the open one (NULL) LAST
    # on Postgres, so a repeat visit named the oldest finished one (quality hunt
    # 2026-12-09, C).
    step_execution = None
    if part and step:
        from django.db.models import F
        step_execution = (
            StepExecution.objects  # tenant-safe: FK-correlated to a scoped part
            .filter(archived=False, part=part, step=step)
            .order_by(F('exited_at').desc(nulls_first=True), '-entered_at')
            .first()
        )

    work_order = part.work_order if part else None
    payload = StepFailurePayload(
        id=str(report.id),
        tenant_id=str(report.tenant_id),
        quality_report_id=str(report.id),
        part_id=str(part.id) if part else '',
        # Parts.ERP_id (uppercase) — pre-Phase 5 code had `erp_id` here which
        # silently returned None and emitted blank part_numbers since 2025.
        part_number=getattr(part, 'ERP_id', None) or getattr(part, 'name', '') or '',
        step_id=str(step.id) if step else None,
        step_name=getattr(step, 'name', '') if step else '',
        work_order_id=str(work_order.id) if work_order else None,
        # WorkOrder model uses ERP_id, not order_number. The latter raised
        # AttributeError on every emit() in the pre-Phase 5 code.
        work_order_number=getattr(work_order, 'ERP_id', '') if work_order else '',
        step_execution_id=str(step_execution.id) if step_execution else None,
    )
    emit('quality.step_failure', tenant=report.tenant, payload=payload)


_SEVERITY_RANK = {'MINOR': 1, 'MAJOR': 2, 'CRITICAL': 3}


def upsert_defect_rows(report, rows, *, corrections: bool = False) -> int:
    """Write defect rows on an inspection record — one per error type (a second row for
    the same type updates it). `rows`: dicts of error_type (or error_type_id), severity,
    location, notes, count. The one writer of QualityReportDefect: the DWI capture, the
    Record Inspection form, Raise NCR / Add parts and an NCR's later finding all come
    here. An error type of another tenant is skipped.

    `corrections`: the rows are defects a rework CORRECTED (a "defects corrected"
    capture), recorded as work done — never findings (user ruling 2026-12-09, F3)."""
    from Tracker.models import QualityErrorsList, QualityReportDefect
    written = 0
    for row in rows or []:
        et = row.get('error_type')
        et_id = getattr(et, 'pk', et) or row.get('error_type_id')
        if not et_id or not QualityErrorsList.unscoped.filter(  # tenant-safe: the report's tenant
                pk=et_id, tenant_id=report.tenant_id).exists():
            continue
        QualityReportDefect.objects.update_or_create(
            report=report, error_type_id=et_id,
            defaults={'severity': row.get('severity') or 'MAJOR',
                      'location': row.get('location') or '',
                      'notes': row.get('notes') or '',
                      'count': row.get('count') or 1,
                      'is_correction': corrections})
        written += 1
    return written


def record_defects(report, rows) -> int:
    """Defects found on a record, and what follows: its NCR says what's wrong and, until
    something is decided (or a person wrote its header), takes its worst defect's
    severity (ncr.refresh_description → follow_severity)."""
    written = upsert_defect_rows(report, rows)
    if written:
        report.refresh_from_db(fields=['ncr'])
        if report.ncr_id:
            from Tracker.services.qms.ncr import refresh_description
            refresh_description(report.ncr)
    return written


def report_severity(report) -> str:
    """A failure's severity: the worst defect recorded on the report, CRITICAL > MAJOR >
    MINOR. A failure with no defect recorded (an out-of-spec reading) is MAJOR — the
    NCR's own default. Not the report's PASS/FAIL status, which the ncr.opened payload
    used to carry as its severity (doc audit 2026-11-17). An NCR raised from a report
    starts at it."""
    found = list(report.defects.findings().values_list('severity', flat=True)) if report.pk else []
    return max(found, key=lambda s: _SEVERITY_RANK.get(s, 0)) if found else 'MAJOR'


# ---------------------------------------------------------------------------
# Module-private helpers
# ---------------------------------------------------------------------------

def _link_sampling_audit_log(report) -> None:
    """Link the report to the most recent positive sampling decision for its part."""
    from Tracker.models import SamplingAuditLog

    if report.part and report.part.requires_sampling:
        audit_log = (
            SamplingAuditLog.objects
            .filter(part=report.part, sampling_decision=True)
            .order_by("-timestamp")
            .first()
        )
        if audit_log:
            report.sampling_audit_log = audit_log
            report.save(update_fields=["sampling_audit_log"])


def _trigger_sampling_fallback(report) -> None:
    """Evaluate the step's quality gate for this inspection result.

    The gate (on the step's primary ruleset) decides whether any action fires —
    including TIGHTEN_SAMPLING, which replaces the old unconditional fallback
    switch. No-op when the step has no gate configured.
    """
    from Tracker.services.qms.quality_gate import evaluate_step_gate, gate_ruleset_for_step

    part = report.part
    if not part:
        return

    # The step the inspection was AT, not wherever the part is now: a late re-capture
    # after the part moved on evaluated the next step's gate (DWI hunt round 2, P6).
    ruleset = gate_ruleset_for_step(report.step or part.step, part.part_type)
    evaluate_step_gate(
        ruleset=ruleset,
        work_order=part.work_order,
        trigger=report,
        triggering_part=part,
        user=report.primary_detector,
    )


def _update_sampling_analytics(report, *, sampled: bool = True) -> None:
    """Increment sampling analytics counters for the report's ruleset / work-order:
    `sampled` counts the inspection (once per report), a FAIL its defect."""
    from Tracker.models import SamplingAnalytics

    if not report.part or not report.part.sampling_ruleset:
        return

    analytics, _ = SamplingAnalytics.objects.get_or_create(
        ruleset=report.part.sampling_ruleset,
        work_order=report.part.work_order,
        defaults={
            "parts_sampled": 0,
            "parts_total": report.part.work_order.quantity,
            "defects_found": 0,
            "actual_sampling_rate": 0.0,
            "target_sampling_rate": 0.0,
            "variance": 0.0,
        },
    )

    if sampled:
        analytics.parts_sampled += 1
    if report.status == "FAIL":
        analytics.defects_found += 1

    analytics.actual_sampling_rate = analytics.parts_sampled / analytics.parts_total * 100
    analytics.variance = abs(analytics.actual_sampling_rate - analytics.target_sampling_rate)

    analytics.save()
