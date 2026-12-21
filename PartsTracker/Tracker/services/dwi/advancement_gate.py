"""
Substep-completion gate for step advancement.

This is the new blocker #8 inside `Steps.can_advance_from_step`. It walks
the Step's Substeps and returns blocker strings for any required-and-
unsatisfied substep.

Source-of-truth design: `scratch_advancement_gate.py` (engine sandbox)
and `Documents/DIGITAL_WORK_INSTRUCTIONS_DESIGN.md`.

What the gate enforces (per substep):

- Optional substeps with no completion are skipped (operator declined).
- SAMPLED substeps: read the live SamplingDecision for (step_execution,
  substep). If absent (programming bug — entry hook didn't fire), we
  log + skip rather than break legacy callers. If DESELECTED or PENDING,
  the substep is satisfied automatically. If SELECTED, a non-voided
  SubstepCompletion must exist; the N/A path is re-validated at gate
  time so retroactive `is_critical=True` edits properly block.
- BATCH substeps: the part must be covered by a COMPLETED BatchExecution
  that has a non-voided SubstepCompletion for the substep — completed, not
  merely sealed: a sealed load is still in the machine, and parts advance at
  Complete (batch_lifecycle, user decision 2026-11-03). Split parts inherit
  batch completions from any completed BatchExecution they were a member of.

The gate runs only when `feature_flags.substep_gate_enabled(tenant)`
returns True. Existing tenants default to legacy behavior.
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from Tracker.models import StepExecution, Steps, WorkOrder


logger = logging.getLogger(__name__)


def _accepted_return_completions(step_execution, substep_ids) -> dict:
    """{substep_id: completion} from the return inspection of the OSP shipment this
    part's visit went out on — only once that return has been accepted (its report
    PASS). Empty for any visit that isn't on an accepted shipment."""
    from django.contrib.contenttypes.models import ContentType
    from Tracker.models import QualityReports, SubstepCompletion

    shipment = getattr(step_execution, 'outside_process_shipment', None)
    if shipment is None:
        return {}
    reports = QualityReports.objects.live().filter(  # tenant-safe: scoped by the shipment FK
        osp_shipment=shipment, step=step_execution.step)
    # Accepted: PASS, or accepted on an approved unfinished sample (its report keeps no
    # verdict — receiving_inspection.request_accept_incomplete, ruling 2026-12-17).
    from Tracker.services.qms.receiving_inspection import accepted_incomplete_approval
    accepted = reports.filter(status='PASS').exists() or any(
        accepted_incomplete_approval(r) is not None for r in reports.filter(status='PENDING'))
    if not accepted:
        return {}
    ct = ContentType.objects.get_for_model(shipment.__class__)
    return {
        c.substep_id: c
        for c in SubstepCompletion.objects.filter(  # tenant-safe: scoped by the shipment's execution
            step_execution__subject_content_type=ct,
            step_execution__subject_id=shipment.id,
            substep_id__in=substep_ids,
            is_voided=False,
        )
    }


def substep_completion_blockers(step: "Steps", step_execution: "StepExecution",
                                work_order: "WorkOrder", part=None) -> list[str]:
    """Return blocker strings for any required-and-unsatisfied substep.

    Empty list means the substep-completion gate passes for this part. With no visit
    recorded (`step_execution` None, `part` given) nothing has been done, so every
    required substep is incomplete — except a sampled one with a rule, which holds
    nothing until its sampling is decided (the same rule as a visit with no decision).
    """
    from Tracker.models import (
        BatchExecution,
        SamplingDecision,
        SamplingOutcome,
        Substep,
        SubstepCompletion,
        SubstepScope,
    )

    if step_execution is not None:
        part = getattr(step_execution, 'part', None)
    if part is None:
        # Cores don't carry per-part substep completions yet; defer to the
        # reman-specific gate. Substep gate is part-only for now.
        return []

    # Exclude archived (soft-deleted) substeps — a voided substep definition
    # must not gate advancement.
    substeps = list(Substep.objects.filter(step=step, archived=False))
    if not substeps:
        return []

    substep_ids = [s.id for s in substeps]

    if step_execution is None:
        return [f"Substep '{s.title}' not completed for this part" for s in substeps
                if not s.is_optional
                and not (s.scope == SubstepScope.SAMPLED and s.sampling_rule_id is not None)]

    # Pre-fetch live completions for this StepExecution.
    completions_by_substep: dict[int, SubstepCompletion] = {
        c.substep_id: c
        for c in SubstepCompletion.objects.filter(
            step_execution=step_execution,
            substep_id__in=substep_ids,
            is_voided=False,
        )
    }

    # An outside-process return is inspected once for the shipment, on the shipment's
    # own execution — sampled, like a receiving lot. Once that return is ACCEPTED, its
    # completions stand for every part it carried (as a sealed batch's do for its
    # cohort). Without this an accepted return could never advance its parts: the
    # per-part completion the gate looks for is never written.
    for substep_id, completion in _accepted_return_completions(step_execution, substep_ids).items():
        completions_by_substep.setdefault(substep_id, completion)

    # Pre-fetch live SamplingDecisions.
    decisions_by_substep: dict[int, SamplingDecision] = {
        d.substep_id: d
        for d in SamplingDecision.objects.filter(
            step_execution=step_execution,
            substep_id__in=substep_ids,
            superseded_by__isnull=True,
        )
    }

    # Pre-fetch completed batches that cover this part for this step
    # (regardless of current cohort-split status — see Case 19 in the
    # sandbox). A sealed load still running doesn't count yet.
    # THIS visit's load: one completed after the visit was entered. Any load at the step
    # with the part in it used to count, so a part rolled back or looping back to a
    # wash / heat treat passed on its old cycle without running it again (hunt
    # 2026-11-05) — per-part completions are keyed to the visit; loads now are too.
    loads = BatchExecution.objects.filter(archived=False,
        step=step,
        parts=part,
        completed_at__isnull=False,
    )
    if step_execution.entered_at:
        loads = loads.filter(completed_at__gte=step_execution.entered_at)
    sealed_batches_for_part = list(loads)
    cohort_completions_index: dict[tuple[int, int], SubstepCompletion] = {}
    if sealed_batches_for_part:
        # tenant-safe: batch_execution and substep are both tenant-scoped FKs;
        # __in lookup passes tenant-scoped instances/ids from the same context.
        for c in SubstepCompletion.objects.filter(
            batch_execution__in=sealed_batches_for_part,
            substep__in=substep_ids,
            is_voided=False,
        ):
            cohort_completions_index[(c.batch_execution_id, c.substep_id)] = c

    def _sealed_batch_with_completion(substep: Substep) -> tuple[BatchExecution | None, bool]:
        """Return (covering batch, has_completion). batch=None means no
        completed batch covers this part."""
        for b in sealed_batches_for_part:
            if (b.id, substep.id) in cohort_completions_index:
                return b, True
        return (sealed_batches_for_part[0] if sealed_batches_for_part else None), False

    blockers: list[str] = []

    for substep in substeps:
        # Optional substeps with no completion are skipped (operator
        # explicitly declined). Completions on optional substeps still
        # get re-validated below.
        completion = completions_by_substep.get(substep.id)
        if substep.is_optional and completion is None:
            continue

        if substep.scope == SubstepScope.SAMPLED:
            decision = decisions_by_substep.get(substep.id)
            if decision is None:
                # No persisted decision — either the entry hook hasn't
                # run for this StepExecution (Phase 3 backfill pending)
                # or the substep was added after this exec started.
                # Degrade conservatively: substeps with a sampling_rule
                # behave as DESELECTED (rule absence = not required);
                # rule-less substeps fall through as SELECTED.
                if substep.sampling_rule_id is not None:
                    logger.warning(
                        "SamplingDecision missing for step_execution=%s substep=%s; "
                        "treating as DESELECTED. Backfill needed.",
                        step_execution.id, substep.id,
                    )
                    continue
                # rule-less SAMPLED substep — proceed as SELECTED below
                outcome = SamplingOutcome.SELECTED
            else:
                outcome = decision.outcome

            if outcome == SamplingOutcome.DESELECTED:
                continue
            if outcome == SamplingOutcome.PENDING:
                # Non-blocking. Cohort-close re-evaluation may retroactively
                # flag this part if the decision flips to SELECTED, but the
                # gate itself doesn't hold the part now.
                continue

            # SELECTED → must have a non-voided completion
            if completion is None:
                blockers.append(f"Substep '{substep.title}' not completed for this part")
                continue

            # Re-check N/A validity at gate time (write-time enforcement
            # is best-effort; substeps may flip to is_critical after the
            # row was written).
            na_problems = _na_problems(substep, completion)
            if na_problems:
                blockers.append(
                    f"Substep '{substep.title}' N/A no longer valid: "
                    + "; ".join(na_problems)
                )

        else:  # BATCH
            batch, has_completion = _sealed_batch_with_completion(substep)
            if batch is None:
                blockers.append(
                    f"Batch substep '{substep.title}' requires a completed "
                    "load covering this part"
                )
                continue
            if not has_completion:
                blockers.append(
                    f"Batch substep '{substep.title}' has no completion "
                    f"on completed load #{batch.id}"
                )

    # Terminal-step reconciliation gate. Flow #9 blocker #8: if this is
    # a terminal step (shipment / finished goods), refuse to advance any
    # part whose WO has live PENDING SamplingDecisions upstream. Forces
    # supervisor reconciliation before product leaves the system —
    # prevents shipping unverified parts when rules like LAST_N_PARTS
    # couldn't decide at step entry.
    if getattr(step, 'is_terminal', False) and work_order is not None:
        pending_count = SamplingDecision.objects.filter(
            step_execution__part__work_order=work_order,
            outcome=SamplingOutcome.PENDING,
            superseded_by__isnull=True,
        ).count()
        if pending_count:
            blockers.append(
                f"Terminal step: {pending_count} PENDING sampling "
                "decision(s) require reconciliation before shipment."
            )

    return blockers


def _na_problems(substep, completion) -> list[str]:
    """Re-validate an N/A completion at gate time. Returns problem strings
    if the N/A row is no longer valid under the current substep config."""
    problems: list[str] = []
    if not completion.marked_not_applicable:
        return problems
    if substep.is_critical:
        problems.append(f"Substep '{substep.title}' is critical; cannot be marked N/A")
    elif not substep.allow_not_applicable:
        problems.append(f"Substep '{substep.title}' does not allow N/A")
    elif not completion.na_reason_code:
        problems.append(f"N/A on '{substep.title}' requires a reason code")
    return problems
