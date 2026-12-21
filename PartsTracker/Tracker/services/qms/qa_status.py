"""Has a sampled part passed its inspection *here*?

A part selected for sampling (`requires_sampling`, set when it arrives at a step) needs
QA until this visit's verdict at that step is an inspected-OK one: the worst of the
visit's live reports (quality_report.visit_verdict — FAIL over REPAIR over PENDING over
PASS). A PASS beside a FAIL is a FAIL; a PASS beside a PENDING report is an inspection
not done yet. A pass from an earlier step or visit doesn't count.

One rule, two shapes: `part_passed_qa_here` for one part, `with_qa_passed` to annotate a
Parts queryset (`_qa_passed`). `Parts.needs_qa` / `qa_completed`, the parts `needs_qa`
filter, the work order's QA progress and the inspector inbox all read it.
"""
from __future__ import annotations

import datetime

from django.db.models import Case, Exists, F, OuterRef, Q, Subquery, Value, When
from django.db.models.functions import Coalesce

_EPOCH = datetime.datetime(1970, 1, 1, tzinfo=datetime.timezone.utc)

# Verdicts that complete a part's QA at a step: it was inspected and not failed. REPAIR
# ("Needs repair") is one — the unit was inspected, and routing takes it down a repair
# branch rather than holding it for an inspection it already had.
INSPECTED_OK = ('PASS', 'REPAIR')


def _open_visit(part):
    from Tracker.models import StepExecution
    return (StepExecution.unscoped.open()  # tenant-safe: FK-correlated to a scoped part
            .filter(part=part, step_id=part.step_id).order_by('-visit_number').first())


def part_passed_qa_here(part) -> bool:
    """This visit's verdict at the part's current step is PASS or REPAIR."""
    from Tracker.services.qms.quality_report import visit_verdict
    if part.step_id is None:
        return False
    verdict, _ = visit_verdict(part, part.step, _open_visit(part))
    return verdict in INSPECTED_OK


def _verdict_ok(reports):
    """SQL of `visit_verdict(...) in INSPECTED_OK` over `reports` (one visit's live
    reports): no FAIL, and a REPAIR, or a PASS with nothing PENDING."""
    def has(status):
        return Exists(reports.filter(status=status))
    return Q(~has('FAIL') & (has('REPAIR') | (has('PASS') & ~has('PENDING'))))


def with_qa_passed(qs):
    """`qs` (Parts) annotated with `_qa_passed`: the same rule as `part_passed_qa_here`,
    over the same reports as quality_report.visit_reports (tied to the open visit, or
    untied and made since it began; with no open visit, every live report at the step)."""
    from django.db.models import BooleanField
    from Tracker.models import QualityReports, StepExecution
    visit = (StepExecution.unscoped.open()  # tenant-safe: correlated to the outer scoped part
             .filter(part=OuterRef('pk'), step=OuterRef('step')).order_by('-visit_number'))
    at_step = QualityReports.unscoped.live().filter(  # tenant-safe: correlated to the outer scoped part
        part=OuterRef('pk'), step=OuterRef('step'))
    this_visit = at_step.filter(
        Q(step_execution=OuterRef('_qa_visit'))
        | Q(step_execution__isnull=True, created_at__gte=OuterRef('_qa_visit_start')))
    # A visit with no start time limits nothing (visit_reports): the epoch.
    began = Coalesce(F('entered_at'), F('started_at'), Value(_EPOCH))
    return (qs.annotate(
                _qa_visit=Subquery(visit.values('pk')[:1]),
                _qa_visit_start=Subquery(visit.annotate(began=began).values('began')[:1]))
            .annotate(_qa_passed=Case(
                When(_qa_visit__isnull=True, then=_verdict_ok(at_step)),
                default=_verdict_ok(this_visit), output_field=BooleanField())))


def needing_qa(parts):
    """The parts of `parts` (a Parts queryset) waiting on QA: sampled, at work on our
    floor (part_status_meaning.ON_THE_FLOOR), and not passed here this visit."""
    from Tracker.models import part_status_meaning as status_meaning
    return (with_qa_passed(parts.filter(requires_sampling=True,
                                        part_status__in=status_meaning.ON_THE_FLOOR))
            .filter(_qa_passed=False))
