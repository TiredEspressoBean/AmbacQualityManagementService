"""Correcting a recorded inspection result without rewriting it.

A recorded report is frozen (approval_lock: "recorded as a result"). When the capture
behind it was wrong — a false FAIL — QA voids the capture; the report is then marked
SUPERSEDED (who, when, the void reason) and stays exactly as recorded. The re-capture
writes a NEW report, linked back through `replaced_by`. User decision 2026-10-22: the
re-capture used to rewrite FAIL to PASS in place, leaving only the audit log.

The nonconformance the false FAIL opened is closed separately, by the QA manager, as
"not a nonconformance" (services/qms/disposition.decide_disposition).
"""
from __future__ import annotations

from django.db import transaction
from django.utils import timezone


def _pair_filter(completion) -> dict:
    if completion.batch_execution_id:
        return {'batch_execution_id': completion.batch_execution_id,
                'substep_id': completion.substep_id}
    return {'step_execution_id': completion.step_execution_id,
            'substep_id': completion.substep_id}


@transaction.atomic
def void_completion(completion, user, reason: str):
    """Void a substep completion; supersede the recorded report it produced, and take
    back what a reman capture on it made (services/reman/capture_void) — refused, with
    nothing changed, when one of those rows has moved on."""
    from Tracker.models import QualityReports
    from Tracker.services.reman.capture_void import retract_capture

    retract_capture(completion, user, reason)
    completion.void(user, reason)
    if not completion.substep_id:
        return completion
    # The void re-opens the substep for a FRESH signature (gate_signature): its block
    # signatures were given for the data now retracted, so they're retired as an undo
    # retires one (soft-deleted, kept in history). Left live, the re-capture was taken as
    # signed on them — possibly by someone else — and a new signature was refused as
    # "already signed" (hunt 2026-11-05).
    from Tracker.models import SubstepGateCompletion
    for gate in (SubstepGateCompletion.objects  # tenant-safe: scoped by the execution FK
                 .filter(deleted_at__isnull=True, **_pair_filter(completion))):
        gate.deleted_at = timezone.now()
        gate.archived = True
        gate.save(update_fields=['deleted_at', 'archived', 'updated_at'])  # audited, as an undo is
    # Every report of the capture not yet superseded, a retired (archived) one too — the
    # record of what the void took back.
    for report in (QualityReports.objects  # tenant-safe: scoped by the execution FK
                   .select_for_update()
                   # live-report-ok: archived ones too, as above.
                   .filter(superseded_at__isnull=True, **_pair_filter(completion))):
        if _empty_placeholder(report):
            continue   # nothing recorded on it: the re-capture fills it
        # A PENDING report with something on it — the inspector's explicit Pending, a
        # reading, a finding — is a recorded result like any other. Skipped as PENDING,
        # the re-capture reused it, retracted findings and all (DWI hunt round 2, P4).
        report.superseded_at = timezone.now()
        report.superseded_by = user
        report.superseded_reason = reason
        report.save(update_fields=['superseded_at', 'superseded_by', 'superseded_reason',
                                   'updated_at'])
    return completion


def _empty_placeholder(report) -> bool:
    """A report bound ahead of capture (ensure_inspection_qr) with nothing on it yet."""
    from Tracker.models import QualityReportDefect
    return (report.status == 'PENDING' and not report.explicit_status
            and not report.measurements.exists() and not report.annotations.exists()
            and not QualityReportDefect.objects.filter(report=report).exists())  # tenant-safe: keyed to a scoped report


def link_replacement(new_report) -> None:
    """A fresh report for a pair whose earlier one was superseded: point the old one
    at it, so the record reads FAIL → superseded → this PASS."""
    from Tracker.models import QualityReports

    if new_report.substep_id is None:
        return
    pair = ({'batch_execution_id': new_report.batch_execution_id}
            if new_report.batch_execution_id else
            {'step_execution_id': new_report.step_execution_id})
    if not any(pair.values()):
        return
    (QualityReports.objects  # tenant-safe: scoped by the execution FK
     .filter(substep_id=new_report.substep_id, superseded_at__isnull=False,
             replaced_by__isnull=True, **pair)
     .exclude(pk=new_report.pk)
     .update(replaced_by=new_report))


def standing_report(report):
    """The report that stands for `report`: itself if it isn't superseded, else the end of
    its replacement chain (a re-capture can itself be voided and taken again). None when
    the chain ends on a superseded report nothing replaced yet. The one walk every reader
    of `replaced_by` uses: one hop read a voided-and-replaced PASS as standing (quality
    round 3, 3)."""
    seen = set()
    while report is not None and report.superseded_at is not None:
        if report.pk in seen:
            return None   # a loop isn't a chain; nothing stands
        seen.add(report.pk)
        report = report.replaced_by
    if report is not None and report.archived:
        return None
    return report


def awaiting_recapture(part) -> bool:
    """Held, but a result at its step was voided and not yet taken again. Such a part
    may be started for that re-capture only, so the new result is on record before QA
    closes its disposition (user decision 2026-10-22: re-inspect first, then close)."""
    from django.db.models import Q
    from Tracker.models import PartsStatus, QualityReports, StepExecution
    if part is None or part.part_status != PartsStatus.QUARANTINED or not part.step_id:
        return False
    voided = QualityReports.objects.filter(  # tenant-safe: FK-correlated to a scoped part
        part=part, step_id=part.step_id, superseded_at__isnull=False, replaced_by__isnull=True)
    # On THIS visit (visit_reports' rule): a result voided on an earlier visit and never
    # re-captured (decided rework instead) let a later quarantined visit be started
    # (quality hunt 1 round 2).
    visit = (StepExecution.objects  # tenant-safe: FK-correlated to a scoped part
             .filter(part=part, step_id=part.step_id, archived=False)
             .order_by('-visit_number', '-entered_at').first())
    if visit is not None:
        began = visit.entered_at or visit.started_at
        unlinked = Q(step_execution__isnull=True) & (Q(created_at__gte=began) if began else Q())
        voided = voided.filter(Q(step_execution=visit) | unlinked)
    return voided.exists()
