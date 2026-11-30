"""Containment + decisions for a failed batch cycle.

The batch analog of the per-part FAIL reaction in
`quality_report.record_quality_report_side_effects`. When a batch-scope
inspection report (a wash/heat-treat/plating cycle) goes FAIL, the whole load
is suspect — not one part. Its NCR covers the load (ncr.ncr_for_failed_report
raised it, batch_execution set), and here we:

  1. Contain the load — quarantine every member a part's own failure would hold: all
     but the units gone for good (shipped, scrapped, cancelled, completed —
     quality_report.NOT_QUARANTINED_ON_FAIL). A unit in stock or awaiting pickup is
     held, or it ships (ruling 2026-11-11). The ones left alone are still on the NCR,
     decided for the record, so nothing is hidden.
  2. Open a decision (disposition) for each held part, under the NCR — the same
     per-part decision any failure gets, so each part is held, decided, routed and
     closed the way a single part is. QA decides them together or a few at a time
     (ncr.decide_ncr).
  3. `ncr.opened` goes out once for the NCR when it commits (ncr.announce).

Idempotent: a second failing report on the load joins its open NCR, and a report
that already contained the load doesn't contain it again.
"""
from __future__ import annotations



def quarantinable(part) -> bool:
    """Held by its load's failure: anything a part's own failure would hold. It held
    only units still in flow, so a failed cycle left its stocked members free to ship
    (review 2026-11-30)."""
    from Tracker.services.qms.quality_report import NOT_QUARANTINED_ON_FAIL
    return part.part_status not in NOT_QUARANTINED_ON_FAIL

# On the record decision of a load's part that had already left the step when the cycle
# failed — not held, decided for the record. ncr.members reads it as held: False.
PAST_STEP_NOTE = "Already past the step when its load failed — decided for the record."


def contain_failed_batch(report) -> None:
    """Contain the load behind a failed batch cycle and open its parts' decisions.

    `report` is a FAIL QualityReports with `batch_execution` set. Safe to call
    from the auto_create_disposition signal on every FAIL save — idempotent.
    """
    from Tracker.models import PartsStatus, QuarantineDisposition
    from Tracker.services.qms.ncr import ncr_for_failed_report

    batch = report.batch_execution
    if batch is None:
        return

    # Once per report, as for a part's FAIL: a report that already contained the load
    # doesn't contain it again. Any later save of the report — a "no CAPA needed", a
    # claim — re-quarantined members already released and opened a bare new decision
    # (hunt 2026-11-10, N10).
    if report.dispositions.exists():
        return

    # One open NCR per load: a second failing report joins it, as evidence on the
    # decisions still open — left unlinked, it passed the once-per-report guard above
    # after they closed and re-contained the load (round-3 #8).
    ncr, raised = ncr_for_failed_report(report)
    if not raised:
        for d in ncr.dispositions.filter(archived=False).exclude(current_state='CLOSED'):
            d.quality_reports.add(report)
        return

    members = list(batch.parts.all())
    # Contain: hold the members still in production.
    held = [p for p in members if quarantinable(p)]
    # One save per part, not bulk_update: a quarantine is a quality record, and only a
    # save writes the part's audit entry (with who triggered it). A load is tens of
    # parts, not thousands.
    for p in held:
        p.part_status = PartsStatus.QUARANTINED
        p.save(update_fields=["part_status"])
    if held:
        from Tracker.services.scheduling.staleness import mark_active_schedule_stale
        mark_active_schedule_stale(report.tenant_id)

    step_name = batch.step.name if batch.step else "cycle"
    ncr.description = (
        f"Batch cycle failed at {step_name} - {len(members)} parts in the load"
        f" ({len(held)} held, {len(members) - len(held)} already past this step)."
    )
    ncr.save(update_fields=["description", "updated_at"])
    # A decision per held part. When every part had already gone for good, there is
    # nothing to hold, but the NCR still needs a decision on the load: one per part, as a
    # record of what was decided about what had left. In a mixed load the ones gone are
    # NOT given one: a "decide for all" would reach them, and a scrap for the held parts
    # scrapped a completed unit (sweep 2026-11-30). The NCR's description counts them.
    for p in (held or members):
        disposition = QuarantineDisposition.objects.create(
            assigned_to=None,  # the QA queue, like every auto-opened disposition
            ncr=ncr, part=p, step=batch.step,
            # Not held: it had left — a decision for the record (held=False), which
            # holds nothing (nonconformance.undecided_disposition).
            held=bool(held), resolution_notes="" if held else PAST_STEP_NOTE,
        )
        disposition.quality_reports.add(report)


def join_failed_load(batch, parts) -> None:
    """Parts added to a load whose cycle has already failed join its open NCR: held, with
    a decision of their own, as the parts there at the failure were."""
    from Tracker.models import NCR, PartsStatus, QuarantineDisposition

    ncr = NCR.objects.filter(archived=False, state='OPEN', batch_execution=batch).first()  # tenant-safe: scoped by the batch FK
    if ncr is None:
        return
    report = ncr.reports.order_by('created_at').first()
    for p in parts:
        if not quarantinable(p):
            continue
        p.part_status = PartsStatus.QUARANTINED
        p.save(update_fields=["part_status"])
        disposition = QuarantineDisposition.objects.create(
            assigned_to=None, ncr=ncr, part=p, step=batch.step)
        if report is not None:
            disposition.quality_reports.add(report)


def contain_failed_osp_return(report) -> None:
    """A rejected outside-process return is one event over the parts it carried, as a
    failed load is: one NCR, a decision for each part (the reject holds them). It used to
    open one decision with no part, which reached none of them. Idempotent: a report that
    already has its decisions isn't contained again."""
    from Tracker.models import QuarantineDisposition
    from Tracker.services.qms.ncr import ncr_for_failed_report

    shipment = report.osp_shipment
    if shipment is None or report.dispositions.exists():
        return
    ncr, _ = ncr_for_failed_report(report)
    for ex in shipment.step_executions.select_related("part", "step"):
        if not ex.part_id:
            continue
        disposition = QuarantineDisposition.objects.create(
            assigned_to=None, ncr=ncr, part=ex.part, step=ex.step)
        disposition.quality_reports.add(report)
