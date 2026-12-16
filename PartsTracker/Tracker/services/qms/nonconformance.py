"""Is a part held by a nonconformance? One question, one answer (user ruling
2026-11-17: "simplify these aspects because exception trees are probably the problem").

The disposition is the single source of truth. A part is held while it has an
UNDECIDED nonconformance; a decided disposition — use as is, not a nonconformance,
rework / repair (routed), scrap, return — resolves everything that raised it: the
quarantine, the out-of-spec reading, the failed sample. The release gates (quarantine
hold, readings in spec, sampling) each ask this, rather than re-deriving it from the
readings or the report.

A failure nothing has dispositioned yet (a failed report of the visit on no disposition)
holds the part too — the safety net, not a bypass: a FAIL report raises its disposition
(disposition.open_disposition_for_failed_report), and until one exists the part waits
for it. Matched by the link, never by when either was made (`dispositioned`).
"""
from __future__ import annotations


def undecided_disposition(part):
    """The part's open nonconformance — a disposition not closed and not yet decided —
    or None."""
    from django.db.models import Q
    from Tracker.models import QuarantineDisposition
    # held=False: a decision for the record (a part already past the step or shipped
    # when the NCR was raised) holds nothing.
    return (QuarantineDisposition.objects  # tenant-safe: FK-correlated to a scoped part
            .filter(part=part, archived=False, held=True)
            .exclude(current_state='CLOSED')
            .filter(Q(disposition_type__isnull=True) | Q(disposition_type=''))
            .order_by('-created_at').first())


def dispositioned(failures) -> bool:
    """Whether every failed report in `failures` is on a live disposition — by the link
    (disposition.quality_reports), never by when either was made. A later failure on the
    same visit JOINS the disposition already open (open_disposition_for_failed_report),
    which is older than it: matched by time, a decided part read "needs a disposition"
    and was routed down the Fail edge despite a use-as-is (quality hunt 1 round 2, M1).
    False when there are none: a failure with no record yet is owed one."""
    from Tracker.models import QualityReports
    ids = {r.pk for r in failures}
    if not ids:
        return False
    covered = set(QualityReports.objects  # tenant-safe: ids of the caller's scoped reports
                  .filter(pk__in=ids, dispositions__archived=False)
                  .values_list('pk', flat=True))
    return covered == ids


def nonconformance_hold(part, failures=None, *, since=None,
                        then: str = "it moves on once that's decided.") -> str | None:
    """Why `part` is held by a nonconformance, or None when nothing holds it.

    `failures`: this visit's failed reports (a failed sample, an out-of-spec reading's
    record) — they hold the part until each is on a disposition (by the link), and it's
    decided. None of them, with `since` (the visit's start): a failure with no report —
    a routine reading out of spec makes none — is covered by a disposition raised for
    the part since; there is no report to link it by. Neither: held until one is."""
    from Tracker.models import PartsStatus, QuarantineDisposition
    if part is None:
        return None
    open_one = undecided_disposition(part)
    if open_one is not None:
        return (f"{part.ERP_id} is quarantined — {open_one.disposition_number} decides what "
                f"happens to it; {then}")
    # A decision takes the part off QUARANTINED, so quarantined with nothing undecided
    # is a quarantine no disposition has been raised for yet.
    if part.part_status == PartsStatus.QUARANTINED:
        return f"{part.ERP_id} is quarantined — it needs a disposition before it moves on."
    if failures is not None:
        failures = list(failures)
        if failures:
            covered = dispositioned(failures)
        else:
            covered = since is not None and QuarantineDisposition.objects.filter(  # tenant-safe: FK-correlated to a scoped part
                part=part, archived=False, created_at__gte=since).exists()
        if not covered:
            return f"{part.ERP_id} failed here — it needs a disposition before it moves on."
    return None


# --- Where a decided nonconformance sends the part ---------------------------------
# The disposition decides WHETHER the part moves (above); this decides WHERE (user
# ruling 2026-11-17, "follow the step's Fail branch"). One function for every caller:
# the decision-time rework routing, MRB, and a QA-result decision step.

PASS_DECISIONS = ('USE_AS_IS', 'NOT_NONCONFORMANCE')
FAIL_DECISIONS = ('REWORK', 'REPAIR')


def decided_outcome(part, step, failures=None) -> str | None:
    """'PASS' or 'FAIL' from the part's worst decided disposition at `step` (those linked
    to a report in `failures`, when given — by the link, never by time: M1) — use as is
    / not a nonconformance pass, rework / repair fail — or None when nothing decided
    covers it. Worst by the one rule's rank (part_decisions.RANK), the newest of equals:
    the newest alone let a use as is carry a part past a rework beside it (quality hunt
    1 round 6, E4)."""
    from Tracker.models import QuarantineDisposition
    from Tracker.services.qms.part_decisions import RANK
    decided = (QuarantineDisposition.objects  # tenant-safe: FK-correlated to a scoped part
               .filter(part=part, archived=False,
                       disposition_type__in=PASS_DECISIONS + FAIL_DECISIONS))
    if failures is not None:
        decided = decided.filter(quality_reports__in=[r.pk for r in failures]).distinct()
    if step is not None:
        decided = decided.filter(models_q_step(step))
    d = max(decided, key=lambda d: (RANK.get(d.disposition_type, 0), d.created_at), default=None)
    if d is None:
        return None
    return 'PASS' if d.disposition_type in PASS_DECISIONS else 'FAIL'


def models_q_step(step):
    """Dispositions at `step` — or with no step recorded (older ones), which count."""
    from django.db.models import Q
    return Q(step=step) | Q(step__isnull=True)


def fail_destination(part, process):
    """Where a rework / repair decision sends the part: its current step's Fail branch
    when the step has exactly one, else the process's one Rework step, else None (routed
    by hand from the control page).

    A Fail branch into a holding step (MRB Review) isn't a rework destination: that is
    where an UNDECIDED part waits, and a decided one there would never move on. The
    decision goes to the Rework step instead."""
    return fail_destination_from(part.step_id, process)


def fail_destination_from(step_id, process):
    """fail_destination for a part at `step_id` — the one rule, read too by the advance
    asking whether a unit is leaving the step its rework was sent to."""
    from Tracker.models import EdgeType, ProcessStep, StepEdge
    from Tracker.services.qms.mrb import is_hold_step
    if process is None or step_id is None:
        return None
    fail_edges = list(StepEdge.objects.filter(  # tenant-safe: scoped by process
        process=process, from_step_id=step_id, edge_type=EdgeType.ALTERNATE)
        .select_related('to_step')[:2])
    if len(fail_edges) == 1 and not is_hold_step(process, fail_edges[0].to_step):
        return fail_edges[0].to_step
    rework = [ps.step for ps in ProcessStep.objects.filter(  # tenant-safe: scoped by process
        process=process, step__step_type='REWORK').select_related('step')]
    return rework[0] if len(rework) == 1 else None
