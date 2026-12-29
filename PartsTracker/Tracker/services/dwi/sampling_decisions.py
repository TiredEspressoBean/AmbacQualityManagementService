"""
SamplingDecision writer: persists per-substep sampling outcomes when a
part enters a step.

Contract with the advancement gate: every Substep belonging to a Step
that a part enters gets a `SamplingDecision` row written here. The gate
reads those rows; this module is the only thing that creates them.

For the rule evaluation we lean on the existing `SamplingRule` model
(rule_type + value) rather than introducing a new one. The decisions
this module writes correspond to substep-level cadence — independent
from the legacy Step-level `Steps.sampling_required` flag that drives
QualityReports / inspection sampling.

LAST_N_PARTS and EXACT_COUNT can't be evaluated at entry — they need
the cohort closed first. We write them as PENDING; a follow-up
cohort-close worker (Phase 7+) re-evaluates them and supersedes.
"""

from __future__ import annotations

import hashlib
import logging
import random
from typing import TYPE_CHECKING

from django.db import transaction

if TYPE_CHECKING:
    from Tracker.models import Parts, SamplingRule, StepExecution, Substep


logger = logging.getLogger(__name__)


def percentage_selects(part_id, rule_id, value) -> bool:
    """A PERCENTAGE rule's answer for one part: reproducible, the same wherever it is
    evaluated (step or substep), and independent of how many other parts exist.

    SHA-256 of "part:rule" puts each part in one of 256 buckets; the rule takes the
    lowest `value`% of them (0 takes none, 100 takes all). Shared by the step engine
    (services/mes/sampling_applier.py) so the two can't drift — the step engine used
    to take the first slice of the parts at the step, which moved as parts arrived
    and sampled nothing on a small lot (user decision 2026-10-28, B8).
    """
    bucket = hashlib.sha256(f"{part_id}:{rule_id}".encode('utf-8')).digest()[0]  # 0-255
    return bucket * 100 < float(value) * 256


def evaluate_substep_sampling(step_execution: "StepExecution") -> None:
    """Write one SamplingDecision per Substep on the StepExecution's
    parent Step. Idempotent: re-running on the same execution is safe
    because each substep enforces a live-row uniqueness constraint.

    Called from `Tracker.services.mes.parts.advance_part_step` after the
    new StepExecution is created.
    """
    from Tracker.models import (
        SamplingDecision,
        SamplingOutcome,
        Substep,
        SubstepScope,
    )

    if step_execution.part_id is None:
        # Cores (reman) don't run the per-part substep gate yet.
        return

    substeps = list(Substep.objects.filter(archived=False, step_id=step_execution.step_id))
    if not substeps:
        return

    # Skip substeps that already have a live decision (idempotent).
    already = set(
        SamplingDecision.objects.filter(
            step_execution=step_execution,
            substep_id__in=[s.id for s in substeps],
            superseded_by__isnull=True,
        ).values_list('substep_id', flat=True)
    )

    new_rows: list[SamplingDecision] = []
    for substep in substeps:
        if substep.id in already:
            continue

        if substep.scope == SubstepScope.BATCH:
            outcome = SamplingOutcome.SELECTED
            ruleset_version = 1
        elif substep.sampling_rule_id is None:
            outcome = SamplingOutcome.SELECTED
            ruleset_version = 1
        else:
            outcome, ruleset_version = _evaluate_rule(
                substep.sampling_rule,
                step_execution.part,
            )

        new_rows.append(SamplingDecision(
            step_execution=step_execution,
            substep=substep,
            outcome=outcome,
            ruleset_version=ruleset_version,
        ))

    if new_rows:
        SamplingDecision.objects.bulk_create(new_rows)  # tenant-safe: each row carries tenant-scoped step_execution + substep FKs populated above


def _evaluate_rule(rule: "SamplingRule", part: "Parts") -> tuple[str, int]:
    """Evaluate a SamplingRule for a single Part. Returns
    (outcome_value, ruleset_version)."""
    from Tracker.models import SamplingOutcome
    from Tracker.models.mes_standard import SamplingRuleType

    ruleset = rule.ruleset
    ruleset_version = getattr(ruleset, 'version', 1) if ruleset else 1
    rule_type = rule.rule_type
    value = rule.value

    if rule_type in COUNT_RULES and value:
        selects = count_rule_selects(rule_type, value, part)
        if selects is None:
            return (SamplingOutcome.PENDING.value, ruleset_version)
        return (
            SamplingOutcome.SELECTED.value if selects else SamplingOutcome.DESELECTED.value,
            ruleset_version,
        )

    if rule_type == SamplingRuleType.PERCENTAGE and value:
        return (
            SamplingOutcome.SELECTED.value if percentage_selects(part.id, rule.id, value)
            else SamplingOutcome.DESELECTED.value,
            ruleset_version,
        )

    if rule_type == SamplingRuleType.RANDOM and value:
        # `value` is treated as a percentage (1-100) for RANDOM, same as
        # PERCENTAGE but non-deterministic. Use random.random() so audit
        # can't reconstruct; deterministic random should be PERCENTAGE.
        return (
            SamplingOutcome.SELECTED.value
            if random.random() * 100 < value
            else SamplingOutcome.DESELECTED.value,
            ruleset_version,
        )

    logger.warning(
        "Unknown SamplingRule rule_type=%s value=%s for part=%s; treating as SELECTED.",
        rule_type, value, part.id,
    )
    return (SamplingOutcome.SELECTED.value, ruleset_version)


COUNT_RULES = ("EVERY_NTH_PART", "FIRST_N_PARTS", "LAST_N_PARTS", "EXACT_COUNT")


def count_rule_selects(rule_type: str, value: int, part: "Parts") -> bool | None:
    """Whether a counting rule (COUNT_RULES) selects `part`, by its position in its
    work order (_cohort_position) — the one rule both sampling engines use: the
    substep decisions and step-arrival sampling (sampling_applier). Counting the parts
    AT THE STEP NOW was wrong on one-piece flow, where one part is usually there:
    "every 5th" never selected and "first N" selected every unit. None when it can't be
    decided yet (no planned quantity for LAST_N / EXACT_COUNT)."""
    if rule_type == "EVERY_NTH_PART":
        return _cohort_position(part) % value == 0
    if rule_type == "FIRST_N_PARTS":
        return _cohort_position(part) <= value
    # LAST_N / EXACT_COUNT use the work order's planned quantity (fixed at creation),
    # so they decide at part entry: splits and scrap shrink the cohort but don't shift
    # which positions were planned to be last or sampled.
    quantity = _planned_cohort_size(part)
    if quantity <= 0:
        return None
    pos = _cohort_position(part)
    if rule_type == "LAST_N_PARTS":
        return pos > quantity - value
    if rule_type == "EXACT_COUNT":
        # Evenly spaced: selected when the position crosses an N-way partition
        # boundary of 1..Q (reproducible from the position alone, unbiased).
        if value >= quantity:
            return True
        return (pos * value) // quantity != ((pos - 1) * value) // quantity
    return None


def _planned_cohort_size(part: "Parts") -> int:
    """Planned size of this Part's WorkOrder cohort. Pulled from
    `WorkOrder.quantity` (fixed at WO creation). Used by LAST_N_PARTS /
    EXACT_COUNT to resolve at part entry — they trust the planned size
    rather than waiting for the cohort to close, because splits/scrap
    after the fact don't change which parts were *planned* to be in the
    sampling positions."""
    wo = getattr(part, 'work_order', None)
    if wo is None:
        return 0
    # As planned, before any split: a split moves quantity from the parent to the child,
    # so the planned size is the whole split family's — "exact count 2" stays 2 across
    # parent and children.
    from Tracker.models import WorkOrder
    split = getattr(wo, 'parent_workorder_id', None) or (
        getattr(wo, 'pk', None) and WorkOrder.unscoped.filter(  # tenant-safe: children of one in-tenant order
            parent_workorder_id=wo.pk, archived=False).exists())
    if split:
        from django.db.models import Sum
        return int(WorkOrder.unscoped.filter(  # tenant-safe: one in-tenant split family
            pk__in=_planned_order_ids(part)).aggregate(total=Sum('quantity'))['total'] or 0)
    qty = getattr(wo, 'quantity', None)
    try:
        return int(qty) if qty is not None else 0
    except (TypeError, ValueError):
        return 0


def _cohort_position(part: "Parts") -> int:
    """Position of this Part within its WorkOrder cohort (1-indexed),
    ordered by id (UUIDv7 is time-ordered, so this gives WO-creation
    order). Used by EVERY_NTH_PART / FIRST_N_PARTS / LAST_N_PARTS."""
    from Tracker.models import Parts

    if part.work_order_id is None:
        return 1
    # `unscoped` is a separate manager on SecureModel (not chained through
    # `objects`). Used here because the evaluator needs to count siblings
    # regardless of whether the current request's tenant context is set;
    # the explicit tenant_id filter below preserves multi-tenant safety.
    earlier = Parts.unscoped.live().filter(  # tenant-safe: explicit tenant_id kwarg
        work_order_id__in=_planned_order_ids(part),
        id__lte=part.id,
        tenant_id=part.tenant_id,
    ).count()
    return max(1, earlier)


def _planned_root(work_order):
    """The work order a unit was planned on: up through the orders it was split from
    (ruling 12/29: sampling positions stay as planned through a split)."""
    seen = set()
    while work_order is not None and work_order.parent_workorder_id and work_order.pk not in seen:
        seen.add(work_order.pk)
        work_order = work_order.parent_workorder
    return work_order


def _planned_order_ids(part) -> set:
    """The planned order (_planned_root) and every order split from it, at any depth —
    the cohort a unit's position is counted in, so units 5 and 10 stay 5 and 10 wherever
    a split takes them."""
    from Tracker.models import WorkOrder
    root = _planned_root(part.work_order)
    ids, frontier = {root.pk}, [root.pk]
    while frontier:
        frontier = [pk for pk in WorkOrder.unscoped.filter(  # tenant-safe: children of one in-tenant order
            parent_workorder_id__in=frontier, tenant_id=part.tenant_id, archived=False).values_list('pk', flat=True)
            if pk not in ids]
        ids.update(frontier)
    return ids


def reconcile_pending_decisions(work_order, step=None) -> dict:
    """Re-evaluate live PENDING SamplingDecisions for a WorkOrder.

    Called at terminal-step gate blocker resolution (Flow #11). The
    cohort is now closed (either WO is moving to terminal or supervisor
    explicitly triggered), so rules like LAST_N_PARTS / EXACT_COUNT that
    couldn't decide at part entry can now resolve deterministically.

    For each PENDING decision:
    - Re-evaluate the rule with the cohort-closed context
    - Write a new SamplingDecision row with the resolved outcome
    - Mark the PENDING row as superseded_by the new one

    The gate picks up the new outcomes on next evaluation. PENDING →
    SELECTED on a part with no completion becomes a new blocker the
    supervisor sees; PENDING → DESELECTED simply removes the PENDING
    blocker.

    Returns a summary dict: { reconciled, now_selected, now_deselected,
    still_pending }. The supervisor UI uses this to surface the result.
    """
    from Tracker.models import SamplingDecision, SamplingOutcome

    live_pending = SamplingDecision.objects.filter(
        step_execution__part__work_order=work_order,
        outcome=SamplingOutcome.PENDING,
        superseded_by__isnull=True,
    ).select_related('step_execution__part', 'substep')
    if step is not None:
        live_pending = live_pending.filter(step_execution__step=step)

    summary = {
        'reconciled': 0,
        'now_selected': 0,
        'now_deselected': 0,
        'still_pending': 0,
    }

    for old_decision in live_pending:
        substep = old_decision.substep
        part = old_decision.step_execution.part
        if substep.sampling_rule_id is None:
            # Should not have been PENDING; degrade gracefully.
            new_outcome = SamplingOutcome.SELECTED.value
            ruleset_version = old_decision.ruleset_version
        else:
            new_outcome, ruleset_version = _evaluate_rule(
                substep.sampling_rule, part,
            )

        # Two-phase supersession to satisfy the
        # dwi_samplingdecision_live_uniq partial index
        # (UNIQUE(step_execution, substep) WHERE superseded_by IS NULL).
        # If we created `new_decision` first, two live rows would exist for
        # the (step_execution, substep) pair momentarily → IntegrityError.
        # Instead: (1) temporarily self-supersede the old row so it drops
        # out of the live partial index, (2) create the new live row,
        # (3) repoint the old row's superseded_by at the new row.
        with transaction.atomic():
            old_decision.superseded_by_id = old_decision.id
            old_decision.save(update_fields=['superseded_by'])

            new_decision = SamplingDecision.objects.create(
                step_execution=old_decision.step_execution,
                substep=substep,
                outcome=new_outcome,
                ruleset_version=ruleset_version,
            )

            old_decision.superseded_by = new_decision
            old_decision.save(update_fields=['superseded_by'])

        summary['reconciled'] += 1
        if new_outcome == SamplingOutcome.SELECTED.value:
            summary['now_selected'] += 1
        elif new_outcome == SamplingOutcome.DESELECTED.value:
            summary['now_deselected'] += 1
        else:
            summary['still_pending'] += 1

    return summary
