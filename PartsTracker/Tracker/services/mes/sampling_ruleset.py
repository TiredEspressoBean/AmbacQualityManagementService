"""
SamplingRuleSet lifecycle services.

Extracted from SamplingRuleSet model methods. The model retains thin
delegates for backward compatibility; new callers should import from here.

Three public functions mirror the former model methods:
  supersede_sampling_ruleset  — create a successor version
  activate_sampling_ruleset   — deactivate peers, activate, re-evaluate parts
  create_sampling_fallback_trigger — create SamplingTriggerState and propagate
"""
from __future__ import annotations

from django.db import transaction

from Tracker.models.mes_standard import SamplingRuleSet, SamplingTriggerState
from Tracker.models import part_status_meaning as status_meaning


# ---------------------------------------------------------------------------
# Private helpers
# ---------------------------------------------------------------------------

def _reevaluate_active_parts_for_ruleset(ruleset: SamplingRuleSet, user=None) -> None:
    """Re-evaluate sampling assignment for parts currently at the ruleset's step."""
    from Tracker.models.mes_lite import Parts, PartsStatus
    from Tracker.services.mes.sampling_applier import SamplingFallbackApplier

    active_parts = Parts.objects.live().filter(
        step=ruleset.step,
        part_status__in=status_meaning.AT_STEP_NOT_DONE,
    )

    updates = []
    for part in active_parts:
        evaluator = SamplingFallbackApplier(part=part)
        result = evaluator.evaluate()

        part.requires_sampling = result.get("requires_sampling", False)
        part.sampling_rule = result.get("rule")
        part.sampling_ruleset = result.get("ruleset")
        part.sampling_context = result.get("context", {})
        updates.append(part)

    Parts.objects.bulk_update(
        updates,
        ["requires_sampling", "sampling_rule", "sampling_ruleset", "sampling_context"],
    )


def _apply_fallback_to_remaining_parts_for_ruleset(
    ruleset: SamplingRuleSet, triggering_part
) -> None:
    """Apply fallback sampling to parts in the same work order that follow the triggering part."""
    from Tracker.models.mes_lite import Parts, PartsStatus
    from Tracker.services.mes.sampling_applier import SamplingFallbackApplier

    remaining_parts = Parts.objects.live().filter(
        work_order=triggering_part.work_order,
        step=ruleset.step,
        part_status__in=status_meaning.AT_STEP_NOT_DONE,
        id__gt=triggering_part.id,
    )

    updates = []
    for part in remaining_parts:
        evaluator = SamplingFallbackApplier(part=part)
        result = evaluator.evaluate()

        part.requires_sampling = result.get("requires_sampling", False)
        part.sampling_rule = result.get("rule")
        part.sampling_ruleset = result.get("ruleset")
        part.sampling_context = result.get("context", {})
        updates.append(part)

    Parts.objects.bulk_update(
        updates,
        ["requires_sampling", "sampling_rule", "sampling_ruleset", "sampling_context"],
    )


# ---------------------------------------------------------------------------
# Public service functions
# ---------------------------------------------------------------------------

def supersede_sampling_ruleset(
    ruleset: SamplingRuleSet, *, name: str, rules, user
) -> SamplingRuleSet:
    """Create a successor SamplingRuleSet that supersedes *ruleset*.

    The successor is INACTIVE until `activate_sampling_ruleset` puts it in force (and
    takes its predecessor out). It used to be created active — `create_with_rules`
    defaults to active — beside a predecessor that stayed active, so two rulesets
    sampled the same step. It carries every setting of *ruleset* forward (supplier,
    plan, gate, fallback timing), not just part type / process / step. The fallback
    link is one-to-one, so it can't be shared; it moves when the successor is activated.
    """
    successor = SamplingRuleSet.create_with_rules(
        part_type=ruleset.part_type,
        process=ruleset.process,
        step=ruleset.step,
        name=name,
        rules=rules,
        supersedes=ruleset,
        created_by=user,
        active=False,
        supplier=ruleset.supplier,
        is_fallback=ruleset.is_fallback,
        fallback_duration=ruleset.fallback_duration,
    )
    skip = {'id', 'tenant', 'name', 'active', 'supersedes', 'fallback_ruleset', 'version',
            'created_at', 'updated_at', 'created_by', 'modified_by', 'archived',
            'deleted_at', 'previous_version', 'is_current_version', 'origin'}
    changed = []
    for field in SamplingRuleSet._meta.concrete_fields:
        if field.name in skip or field.primary_key:
            continue
        if getattr(successor, field.attname) != getattr(ruleset, field.attname):
            setattr(successor, field.attname, getattr(ruleset, field.attname))
            changed.append(field.attname)
    if any(f.name == 'version' for f in SamplingRuleSet._meta.concrete_fields):
        successor.version = (ruleset.version or 1) + 1
        changed.append('version')
    if changed:
        successor.save(update_fields=changed + ['updated_at'])
    return successor


def end_sampling_plan(rulesets) -> None:
    """The one rule for sampling plans that stop being in force — replaced by an
    activation, switched off, deleted, or replaced by a save: each is deactivated with
    its fallback, and the tightened (fallback) state they had on work orders ends. A
    plan taken out of force left its fallback tightening work orders (ruling 12/29)."""
    from Tracker.models import SamplingTriggerState
    ended = []
    for rs in rulesets:
        ended.append(rs)
        if rs.fallback_ruleset_id:
            ended.append(rs.fallback_ruleset)
    SamplingTriggerState.objects.filter(  # tenant-safe: .objects auto-scopes; triggers of these plans
        ruleset__in=ended, active=True).update(active=False)
    SamplingRuleSet.objects.filter(pk__in=[rs.pk for rs in ended], active=True).update(active=False)  # tenant-safe: these plans


@transaction.atomic
def activate_sampling_ruleset(ruleset: SamplingRuleSet, user=None) -> None:
    """Put *ruleset* in force on its step for its supplier: the plan it replaces there
    ends (end_sampling_plan), then the parts at the step are re-judged. Keyed by step
    (not part type: a duplicated process's units were left out) and by supplier —
    activating one supplier's plan took every other supplier's, and the all-suppliers
    plan, out of force.

    Atomic so the sequence (end the peers, activate, re-judge) lands as one."""
    end_sampling_plan(list(SamplingRuleSet.objects.filter(
        step=ruleset.step,
        supplier=ruleset.supplier,
        active=True,
        is_fallback=ruleset.is_fallback,
    ).exclude(pk=ruleset.pk)))

    ruleset.active = True
    ruleset.modified_by = user
    ruleset.save()

    _reevaluate_active_parts_for_ruleset(ruleset, user)


@transaction.atomic
def deactivate_sampling_ruleset(ruleset: SamplingRuleSet, user=None) -> None:
    """Take *ruleset* out of force (end_sampling_plan) and re-judge the parts at its
    step against what remains."""
    end_sampling_plan([ruleset])
    ruleset.refresh_from_db()
    _reevaluate_active_parts_for_ruleset(ruleset, user)


@transaction.atomic
def archive_sampling_ruleset(ruleset: SamplingRuleSet, user=None) -> None:
    """Delete (archive) a ruleset and its fallback, out of force first
    (end_sampling_plan): a deleted primary left its fallback and the fallback's live
    triggers sampling. The parts at its step are re-judged against what remains."""
    end_sampling_plan([ruleset])
    for rs in [ruleset] + ([ruleset.fallback_ruleset] if ruleset.fallback_ruleset_id else []):
        rs.refresh_from_db()
        rs.delete()
    _reevaluate_active_parts_for_ruleset(ruleset, user)


def create_sampling_fallback_trigger(
    ruleset: SamplingRuleSet, triggering_part, quality_report
):
    """Execute the TIGHTEN_SAMPLING action: switch to ``ruleset.fallback_ruleset``
    and propagate fallback sampling to remaining parts in the work order.

    The *decision* to tighten is the quality-gate dispatcher's job
    (``services.qms.quality_gate``); this is the action executor and assumes the
    gate already tripped. Idempotent: if the fallback is already active for this
    (work_order, step), the existing trigger is returned rather than creating a
    duplicate (which the unique constraint would reject anyway).

    Atomic so the trigger row + the bulk part updates either both land or
    both roll back — otherwise a trigger could exist with no parts updated,
    leaving subsequent parts in the WO without their fallback flag.

    Returns the SamplingTriggerState (created or existing), or None if no
    fallback_ruleset is configured.
    """
    if not ruleset.fallback_ruleset:
        return None

    work_order = triggering_part.work_order
    step = ruleset.step

    # Already tightened for this work order at this step — nothing to do.
    existing = SamplingTriggerState.objects.filter(archived=False,
        ruleset=ruleset.fallback_ruleset,
        work_order=work_order,
        step=step,
        active=True,
    ).first()
    if existing:
        return existing

    with transaction.atomic():
        trigger_state = SamplingTriggerState.objects.create(
            ruleset=ruleset.fallback_ruleset,
            work_order=work_order,
            step=step,
            triggered_by=quality_report,
        )

        _apply_fallback_to_remaining_parts_for_ruleset(ruleset, triggering_part)

    return trigger_state
