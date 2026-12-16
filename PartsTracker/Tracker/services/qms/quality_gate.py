"""
Step quality gates — the single evaluation path for aggregate-signal automatic
decisions.

A gate lives on a `SamplingRuleSet` (`gate_metric`/`gate_threshold`/`gate_window`/
`gate_actions`...). When an inspection result lands, `evaluate_step_gate` computes
the configured metric over its window and, if the threshold is crossed and the gate
hasn't already fired for this window, records a `StepGateFiring` (idempotency marker
+ audit trail) and dispatches each configured action to its existing service.

Two callers feed this one dispatcher:
  - in-process: `services/qms/quality_report.py` on each PASS/FAIL QualityReport;
  - receiving: `services/qms/receiving_inspection.py` on lot acceptance (lot path).

Actions are a closed set (`GateAction`); no free-form scripting. A single action
failing is isolated so it neither blocks the others nor the inspection flow.
"""
from __future__ import annotations

import logging
from decimal import Decimal, ROUND_HALF_UP

from django.db import transaction

from Tracker.models import GateAction, GateMetric, GateWindow, SamplingRuleSet, StepGateFiring

logger = logging.getLogger(__name__)

_Q3 = Decimal("0.001")


def gate_ruleset_for_step(step, part_type):
    """The active primary (gate-bearing) ruleset for a (step, part_type)."""
    return (
        SamplingRuleSet.objects
        .filter(archived=False, step=step, part_type=part_type, active=True, is_fallback=False)
        .order_by("version")
        .last()
    )


def evaluate_step_gate(*, ruleset, work_order=None, material_lot=None,
                       trigger=None, triggering_part=None, user=None):
    """Evaluate *ruleset*'s quality gate for the given window and fire its actions
    if tripped. No-op when the ruleset carries no gate *metric*. Idempotent per window.

    A gate is defined by its `gate_metric`; `gate_actions` are optional consequences.
    A **routing-only gate** (metric set, no actions) still records a `StepGateFiring`
    on threshold-cross — that firing is the signal `AGGREGATE` routing reads.

    Returns the `StepGateFiring` (created or pre-existing), or None.
    """
    if ruleset is None or not ruleset.gate_metric:
        return None

    step = ruleset.step

    existing = StepGateFiring.objects.filter(archived=False,
        ruleset=ruleset, step=step, work_order=work_order, material_lot=material_lot,
    ).first()
    if existing:
        return existing

    metric_value = _compute_metric(ruleset, work_order=work_order, material_lot=material_lot)
    if metric_value is None or not _threshold_crossed(ruleset, metric_value):
        return None

    with transaction.atomic():
        firing = StepGateFiring.objects.create(
            tenant=ruleset.tenant,
            ruleset=ruleset,
            step=step,
            work_order=work_order,
            material_lot=material_lot,
            metric=ruleset.gate_metric,
            metric_value=metric_value,
            threshold=ruleset.gate_threshold,
            triggered_by_report=trigger if _looks_like_report(trigger) else None,
        )

        taken = []
        for action in (ruleset.gate_actions or []):
            try:
                _dispatch_action(
                    action, ruleset=ruleset, firing=firing, work_order=work_order,
                    material_lot=material_lot, triggering_part=triggering_part,
                    trigger=trigger, user=user,
                )
                taken.append(action)
            except Exception:  # one bad action must not block the rest or the QR flow
                logger.exception("Quality gate action %s failed (ruleset=%s)", action, ruleset.pk)

        firing.actions_taken = taken
        firing.save(update_fields=["actions_taken", "created_capa", "approval_request", "hold_skipped"])

    return firing


# ---------------------------------------------------------------------------
# Metric computation
# ---------------------------------------------------------------------------

def _window_results(ruleset, work_order, material_lot):
    """The gate's window as decided results, newest first: [(verdict, reports)], each
    PASS or FAIL.

    In-process, one result per unit visit (user ruling 2026-12-09, quality round 3, 6):
    a visit's verdict is the WORST of its live reports (quality_report.VERDICT_ORDER, as
    visit_verdict reads it), so a check with a visual and a measured report is one unit,
    not two, and a visit still PENDING (or REPAIR) isn't a result yet. A receiving lot's
    reports are each a result, as before.

    A superseded report (its capture voided and taken again) isn't a result: the
    re-capture is. Both counted (round-3 #18)."""
    from Tracker.models.qms import QualityReports
    from Tracker.services.qms.quality_report import VERDICT_ORDER, report_visit_id

    qs = QualityReports.objects.filter(archived=False, superseded_at__isnull=True)
    if material_lot is not None:
        results = [(r.status, [r]) for r in
                   qs.filter(material_lot=material_lot, status__in=["PASS", "FAIL"])
                   .order_by("-created_at")]
    else:
        visits = {}
        for r in (qs.filter(part__work_order=work_order, step=ruleset.step,
                            status__in=VERDICT_ORDER)
                  .order_by("-created_at")):
            # A report tied to no visit belongs to the visit it was made in
            # (quality_report.report_visit_id), else to its unit.
            visits.setdefault(report_visit_id(r) or ("part", r.part_id), []).append(r)
        results = []
        for reports in visits.values():   # newest visit first: dicts keep insertion order
            verdict = next(v for v in VERDICT_ORDER if any(r.status == v for r in reports))
            if verdict in ("PASS", "FAIL"):
                results.append((verdict, reports))
    if ruleset.gate_window == GateWindow.ROLLING_N and ruleset.gate_window_n:
        results = results[: ruleset.gate_window_n]
    return results


def _report_defective_count(report) -> int:
    """Defective *units* attributable to a single report, counted as its verdict counts
    them (quality hunt 1 round 2, M2: with readings present only out-of-spec ones
    counted, so a FAIL from a finding, the inspector's own FAIL or a bulk tally added 0
    and DEFECTIVE_COUNT gates never fired).

    A receiving lot: its lot_tally — readings, the review's bulk tally and a recorded
    finding, the one count its verdict and Z1.4 switching read. In-process: the out-of-
    spec units and any bulk tally, and a FAIL report is at least one."""
    if report.material_lot_id:
        from Tracker.services.qms.receiving_inspection import lot_tally
        return lot_tally(report)[0]
    from collections import defaultdict
    by_unit = defaultdict(list)
    for r in report.measurements.all():
        by_unit[r.sample_number].append(r)
    count = sum(1 for unit_results in by_unit.values()
                if any(r.is_within_spec is False for r in unit_results))
    if report.defectives_found is not None:
        count = max(count, report.defectives_found)
    if report.status == "FAIL":
        count = max(count, 1)
    return count


def _compute_metric(ruleset, *, work_order, material_lot):
    """Return the gate metric value as a Decimal, or None when it can't fire
    (e.g. FAIL_RATE_PCT below the minimum sample)."""
    results = _window_results(ruleset, work_order, material_lot)
    statuses = [verdict for verdict, _ in results]

    if ruleset.gate_metric == GateMetric.CONSECUTIVE_FAILS:
        streak = 0
        for status in statuses:  # newest first; stop at the first non-FAIL
            if status == "FAIL":
                streak += 1
            else:
                break
        return Decimal(streak)

    if ruleset.gate_metric == GateMetric.DEFECTIVE_COUNT:
        # Sum defective units across the window's reports. `defectives_found`
        # lives on QualityReports, not MaterialLot — the DWI unit-by-unit path
        # records per-unit MeasurementResults on the report, so counting from the
        # reports is the only source (an empty window means nothing inspected yet).
        # A visit's reports are one unit's evidence: its count is the most any of them
        # finds, not their sum (a FAIL visual plus a FAIL reading is one defective).
        return Decimal(sum(max(_report_defective_count(r) for r in reports)
                           for _, reports in results))

    if ruleset.gate_metric == GateMetric.FAIL_RATE_PCT:
        total = len(statuses)
        if total == 0 or (ruleset.gate_min_sample and total < ruleset.gate_min_sample):
            return None
        fails = sum(1 for s in statuses if s == "FAIL")
        return (Decimal(fails) / Decimal(total) * Decimal(100)).quantize(_Q3, rounding=ROUND_HALF_UP)

    return None


def _threshold_crossed(ruleset, metric_value: Decimal) -> bool:
    if ruleset.gate_threshold is None:
        return False
    return metric_value >= ruleset.gate_threshold


# ---------------------------------------------------------------------------
# Action dispatch — each maps to an existing service
# ---------------------------------------------------------------------------

def _dispatch_action(action, *, ruleset, firing, work_order, material_lot,
                     triggering_part, trigger, user):
    if action == GateAction.ROUTE_ALTERNATE:
        # No imperative effect here: the StepGateFiring record IS the signal that
        # Parts.get_next_step (decision_type='AGGREGATE', Phase 2b) routes on.
        return

    if action == GateAction.TIGHTEN_SAMPLING:
        if triggering_part is None:
            return  # streaming-only action; nothing to tighten on a lot
        from Tracker.services.mes.sampling_ruleset import create_sampling_fallback_trigger
        create_sampling_fallback_trigger(ruleset, triggering_part, trigger)
        return

    if action == GateAction.HOLD_LOT:
        _hold(ruleset, work_order=work_order, material_lot=material_lot, user=user, trigger=trigger,
              firing=firing)
        return

    if action == GateAction.RAISE_CAPA_SCAR:
        firing.created_capa = _raise_capa_or_scar(ruleset, firing, material_lot=material_lot, user=user)
        return

    if action == GateAction.REQUIRE_APPROVAL:
        firing.approval_request = _require_approval(ruleset, firing, user=user)
        return

    logger.warning("Unknown quality gate action: %s", action)


def _hold(ruleset, *, work_order, material_lot, user=None, trigger=None, firing=None):
    from Tracker.services.scheduling.staleness import mark_active_schedule_stale

    if material_lot is not None:
        from Tracker.services.qms import lot_holds
        from Tracker.services.qms.receiving_inspection import HOLD_QUALITY_GATE
        # Named, so the lot shows in the inspection queue and its hold can be released —
        # with no reason it fell out of both and only a concession got it out.
        material_lot.refresh_from_db()
        lot_holds.hold(material_lot, HOLD_QUALITY_GATE)
        # A quarantined lot removes available material — the schedule's material
        # gate must re-plan around it.
        mark_active_schedule_stale(material_lot.tenant_id)
        return
    # In-process: hold the not-yet-advanced parts in the window — every unit still at the
    # step, a passed one waiting for its lot-mates (READY_FOR_NEXT_STEP, AWAITING_QA) too
    # (quality hunt 1 round 2). Not units gone for good (the FAIL rule's list), nor ones
    # already held. A named hold (part_status.hold_part: ON_HOLD with the gate as its
    # reason, released by a lead — 11/16), as the lot branch names its hold: quarantined
    # with no disposition, a unit that passed was stranded (quality hunt 1 round 5, 11).
    # A unit that itself failed is quarantined by its own FAIL already. Quarantine stays
    # the fallback where no one can be named or the hold is refused (a core).
    from Tracker.models import Parts
    from Tracker.models import part_status_meaning as status_meaning
    from Tracker.services.mes.part_status import StatusChangeRefused, hold_part, quarantine
    from Tracker.services.qms.quality_report import NOT_QUARANTINED_ON_FAIL
    from Tracker.models import QuarantineDisposition
    who = user if getattr(user, "is_authenticated", False) else getattr(trigger, "primary_detector", None)
    reason = f"Quality gate '{getattr(ruleset, 'name', '') or 'gate'}' tripped at {ruleset.step.name}"
    for part in (Parts.objects.live()
                 .filter(work_order=work_order, step=ruleset.step)
                 .exclude(part_status__in=NOT_QUARANTINED_ON_FAIL | status_meaning.UNDER_A_HOLD)):
        # Already under a decided disposition (in its rework loop, say): a hold here was a
        # dead end nothing released — its decision moves it. Skipped, and the firing
        # says so (quality hunt 1 round 8, 4).
        decided = (QuarantineDisposition.objects  # tenant-safe: part FK
                   .filter(part=part, archived=False).exclude(current_state='CLOSED')
                   .exclude(disposition_type='').exclude(disposition_type__isnull=True)
                   .order_by('created_at').first())
        if decided is not None:
            if firing is not None:
                firing.hold_skipped = list(firing.hold_skipped or []) + [{
                    'part': str(part.pk), 'ERP_id': part.ERP_id,
                    'reason': f"under {decided.disposition_number} "
                              f"({decided.get_disposition_type_display().lower()})"}]
            continue
        try:
            if who is None:
                raise StatusChangeRefused("no one to name")
            hold_part(part, reason=reason, user=who)
        except StatusChangeRefused:
            quarantine(part)
    mark_active_schedule_stale(work_order.tenant_id)


def _raise_capa_or_scar(ruleset, firing, *, material_lot, user):
    """Auto-raise the CAPA/SCAR a tripped gate calls for.

    ``user`` is deliberately NOT used as the initiator. This path is
    machine-triggered: the gate fires because a threshold crossed, and the
    user in scope is merely whoever happened to save the record that tripped
    it — often an operator who does not hold ``initiate_capa``. Attributing
    the CAPA to them produces an audit trail that claims an unauthorized user
    initiated a governance record, and (via
    ``verify_capa_effectiveness``'s ``user == capa.initiated_by`` check)
    would silently mark them ineligible to verify unrelated work.

    So ``initiated_by`` stays NULL, which every consumer already treats as
    "System" (see the ``|default:'System'`` fallback in the capa.opened
    notification templates, and the ``_user_name(None) -> None`` report
    adapters).

    The acting user is not lost: ``StepGateFiring.triggered_by_report``
    links the QualityReport, whose ``detected_by`` is the person who filed
    it. The trail is CAPA <- firing.created_capa, firing ->
    triggered_by_report -> detected_by.

    Note this is attribution, not authorization — the gate must still fire
    regardless of who tripped it. Permission-checking here would let an
    operator's lack of ``initiate_capa`` suppress a quality gate, which is
    strictly worse than a mis-attributed record.
    """
    capa_type = ruleset.gate_capa_type or "CORRECTIVE"
    severity = ruleset.gate_capa_severity or "MAJOR"
    problem = (
        f"Auto-raised by quality gate '{ruleset.name}' at step "
        f"{ruleset.step.name}: {ruleset.gate_metric} = {firing.metric_value} "
        f"crossed threshold {firing.threshold}."
    )
    assignee = _default_capa_owner(ruleset.tenant)

    if capa_type == "SUPPLIER":
        supplier = getattr(material_lot, "supplier", None) or ruleset.supplier
        if supplier is None:
            raise ValueError("RAISE_CAPA_SCAR as SCAR needs a supplier (lot or ruleset).")
        from Tracker.services.qms.scar import open_scar
        report = firing.triggered_by_report
        return open_scar(
            supplier=supplier,
            problem_statement=problem,
            severity=severity, quality_report=report, material_lot=material_lot,
            user=None,  # system-raised — see docstring
            assigned_to=assignee,
        )

    from Tracker.models import CAPA
    # The type the gate was configured with — it was always CORRECTIVE (round-1 #14).
    valid_types = {value for value, _ in CAPA._meta.get_field("capa_type").choices}
    report = firing.triggered_by_report
    capa = CAPA.objects.create(
        tenant=ruleset.tenant,
        capa_type=capa_type if capa_type in valid_types else "CORRECTIVE",
        severity=severity,
        status="OPEN",
        problem_statement=problem,
        initiated_by=None,  # system-raised — see docstring
        assigned_to=assignee,
        # Where it came from, as a CAPA raised by hand from a report records it.
        step=ruleset.step,
        part=getattr(report, "part", None),
        work_order=getattr(getattr(report, "part", None), "work_order", None),
    )
    if report is not None:
        capa.quality_reports.add(report)
        from Tracker.services.qms.capa_decision import stamp_promoted
        stamp_promoted(capa, None)
    return capa


def _default_capa_owner(tenant):
    """Pick an owner for a machine-raised CAPA, preferring a QA Manager.

    Without an assignee a gate-raised CAPA is silent: `notify_assignment`
    returns early when `assigned_to_id` is unset, so nothing emits
    `capa.assigned`. The only other notification path is
    `trigger_approval_for_critical_capa`, which fires solely for
    MAJOR/CRITICAL and then only when the tenant has a current CAPA approval
    template (CAPA_CRITICAL / CAPA_MAJOR, falling back to CAPA_APPROVAL). A
    MINOR gate would otherwise create the record and tell nobody.

    Mirrors the QA-owner lookup the FAIL-QR auto-disposition signal already
    uses (Tracker/signals.py), but prefers QA Manager over QA Inspector
    since closing a CAPA is manager-gated (`verify_capa`). Returns None if
    the tenant has neither, which leaves the record unassigned rather than
    blocking the gate — the gate firing must not fail over staffing.
    """
    # Working staff only (tenant_membership.active_role_members): a suspended or
    # inactive QA owner was assigned the CAPA (change-control hunt round 2, K3 sibling).
    from Tracker.services.core.tenant_membership import active_role_members
    for group_name in ('QA Manager', 'QA Inspector'):
        owner = active_role_members(tenant, group_name).order_by('pk').first()
        if owner is not None:
            return owner
    return None


def _require_approval(ruleset, firing, *, user):
    """Open the approval a tripped gate demands.

    ``user`` is deliberately NOT recorded as the requester, for the same
    reason `_raise_capa_or_scar` doesn't record it as the initiator: the
    gate fired on an aggregate, and the user in scope is merely whoever
    saved the record that crossed the threshold.

    Here it has a second, sharper consequence. `submit_approval_response`
    treats ``requested_by == approver`` as self-approval and blocks it
    unless the template sets ``allow_self_approval`` *and* the approver
    writes a 10-character justification. With the tripping user recorded
    as requester, that guard fires on coincidence: if Mike happens to be
    an approver on this template and happens to be the one who saved the
    failing report, he's forced through the self-approval path on an
    approval he did not request. If Sarah had saved it instead, Sarah
    would be. A conflict-of-interest check that keys on who was standing
    nearby is worse than no check, because it looks deliberate.

    With no requester there is no self-approval relationship to police —
    ``can_approve()`` still governs who may respond at all.
    """
    template = ruleset.gate_approval_template
    if template is None:
        raise ValueError("REQUIRE_APPROVAL needs gate_approval_template set.")
    from Tracker.services.core.approval import create_approval_from_template
    return create_approval_from_template(
        content_object=firing,
        template=template,
        requested_by=None,  # system-raised — see docstring
        reason=f"Quality gate '{ruleset.name}' tripped at step {ruleset.step.name}.",
    )


def _looks_like_report(obj) -> bool:
    return obj is not None and obj.__class__.__name__ == "QualityReports"
