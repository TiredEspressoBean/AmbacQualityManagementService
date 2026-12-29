"""
Steps aggregate services.

Cross-aggregate writes for the Steps model: sampling ruleset creation,
supersession, coverage validation, and composite versioning. Model methods
delegate here.
"""
from __future__ import annotations

from django.db import transaction

from Tracker.models.mes_lite import (
    Parts,
    PartsStatus,
    ProcessStep,
    Processes,
    ProcessStatus,
    StepEdge,
    StepExecution,
    Steps,
    StepMeasurementRequirement,
    StepRequirement,
)
from Tracker.models import part_status_meaning as status_meaning
from Tracker.models.mes_standard import SamplingRuleSet
from Tracker.models.qms import TrainingRequirement
from Tracker.services.mes.sampling_applier import SamplingFallbackApplier


# A step's sampling settings are the sampling permission's to change, on every path —
# the sampling-rules endpoint, the Steps PATCH and a process save's nodes (user ruling
# 2026-12-17). Gated by the permission, never a role: who holds it is tenant config.
SAMPLING_FIELDS = {"sampling_required": False, "min_sampling_rate": 0.0}
SAMPLING_PERMISSION = "change_samplingruleset"


def sampling_change_refusal(user, step, values: dict) -> str | None:
    """Why ``user`` may not set ``values`` on ``step`` (None for a new step), or None.
    Only the sampling fields that actually change count; a new step is measured against
    the defaults."""
    changed = [f for f, default in SAMPLING_FIELDS.items()
               if f in values and values[f] != (getattr(step, f) if step is not None else default)]
    if not changed or (user is not None and user.has_tenant_perm(SAMPLING_PERMISSION)):
        return None
    return (f"Changing a step's {' and '.join(changed)} needs the sampling permission "
            f"({SAMPLING_PERMISSION}).")


def add_step_to_process(
    process: Processes,
    *,
    order: int = 1,
    is_entry_point: bool = False,
    **step_fields,
) -> Steps:
    """Create a new Step and attach it to `process` via ProcessStep.

    Canonical entry point for adding a step to a process. Use this from
    every editor surface (process flow canvas, CLI imports, bulk seeders)
    so the rules for creating a step + junction are written once.

    `step_fields` is forwarded to `Steps.objects.create`. `part_type`
    defaults to the process's part_type — explicit override allowed.
    """
    step_fields.setdefault('part_type', process.part_type)
    with transaction.atomic():
        step = Steps.objects.create(**step_fields)
        ProcessStep.objects.create(
            process=process,
            step=step,
            order=order,
            is_entry_point=is_entry_point,
        )
    return step


def remove_step_from_process(process: Processes, step_ids: list) -> None:
    """Detach steps from `process` after verifying none ran under THIS process.
    Step rows themselves are preserved — they may be shared with other process
    versions, whose history unlinking doesn't touch: a draft may drop a step it
    inherited even though an earlier version ran it (ruling 12/28). Approved processes
    are locked before this is reached.

    Raises:
        ValueError: a step has StepExecution rows for work orders on this process.
            The names of the offending steps are included in the message.
    """
    if not step_ids:
        return
    # tenant-safe: step_ids sourced from a tenant-scoped ProcessStep set.
    protected = list(
        StepExecution.objects.filter(step_id__in=step_ids, part__work_order__process=process)
        .values_list('step_id', flat=True)
        .distinct()
    )
    if protected:
        names = list(
            Steps.objects.filter(id__in=protected).values_list('name', flat=True)
        )
        raise ValueError(
            f"Cannot remove steps with execution history: {', '.join(names)}."
        )
    ProcessStep.objects.filter(process=process, step_id__in=step_ids).delete()
    # Its connections in this process go with it: a save that sent nodes but no edges
    # left edges in and out of a removed step, and the flow checks miscounted.
    from django.db.models import Q
    StepEdge.objects.filter(Q(from_step_id__in=step_ids) | Q(to_step_id__in=step_ids),  # tenant-safe: one in-tenant process's edges
                            process=process).delete()


def create_new_step_version(
    step: Steps,
    *,
    user,
    change_description: str,
    process: Processes | None = None,
    supersede_source: bool | None = None,
    **field_updates,
) -> Steps:
    """Create a new version of a Step, copying all child rows to the new version.

    Steps have no status lifecycle of their own (no DRAFT/APPROVED gate). Any
    current, non-archived Step can be versioned. The new version is a scalar
    copy of the source plus three child types:

    1. StepMeasurementRequirement (FK `step`, default reverse accessor
       `stepmeasurementrequirement_set`) — same `measurement` FK, all Control
       Plan metadata carried forward.
    2. StepRequirement (FK `step`, related_name='requirements') — same
       requirement_type, name, config, etc. carried forward.
    3. TrainingRequirement (FK `step`, related_name='training_requirements') —
       **step-owned only**. From the versioning architecture doc:
         "TrainingRequirement is complex: it links TrainingType to Step OR
          Process OR EquipmentType via FK. All three targets are versioned.
          When Steps or Processes version, TrainingRequirement rows pointing at
          the old version need to be copied. Ownership rules must be defined —
          probably copy when the Step versions (since that's the most specific
          context)."
       Decision: filter `TrainingRequirement.objects.filter(step=step,
       process__isnull=True, equipment_type__isnull=True)`. Rows linked via
       `process` or `equipment_type` belong to those aggregates' version
       lifecycles — copying them here would duplicate them.
    4. StepTiming (OneToOne `step`, related_name='timing') — setup, cycle,
       load/unload, attention type. Timing is step behaviour, so it forks with
       the step; a new version without it reads as zero-duration to the solver
       and zero-hours to RCCP.

    Documents attached via GenericRelation are copied as fresh Document rows
    pointing at the new version, sharing the same file storage blob (no
    re-upload) and carrying their approval status forward — see
    `clone_current_documents`. ApprovalRequest GFK children are NOT copied.

    The `revision_created` signal fires via the base
    `SecureModel.create_new_version` call post-commit.

    Args:
        step: The current version to revise. Must be is_current_version=True
            and not archived.
        user: User triggering the revision (forwarded to signal).
        change_description: Required human narrative of what changed and why
            (ISO 9001 4.4 / IATF 16949 8.5.6.1 audit trail).
        **field_updates: Optional field overrides for the new version.

    Raises:
        ValueError: change_description blank/whitespace-only.
        ValueError: base-inherited — step not current version, or archived.
    """
    if not change_description or not change_description.strip():
        raise ValueError(
            "change_description is required when creating a new Step version "
            "(ISO 9001 4.4 / IATF 16949 8.5.6.1 audit trail)."
        )

    # When the edit is scoped to a DRAFT process (PCR flow), the Step
    # version is a proposal — don't supersede the baseline. Sibling
    # PCRs need the baseline Step to stay available for their own
    # forks. For non-PCR edits (admin form, direct StepsViewSet PATCH
    # outside a PCR), keep the legacy supersede-on-fork behavior.
    if supersede_source is None:
        supersede_source = process is None or process.status != ProcessStatus.DRAFT

    with transaction.atomic():
        # Base handles: row lock, current-version guard, archived guard,
        # scalar field copy (all non-excluded fields including tenant,
        # part_type, name, pass_threshold, etc.), version increment,
        # previous_version link, optionally flipping old row's
        # is_current_version, and scheduling the revision_created signal
        # post-commit.
        new_version = super(Steps, step).create_new_version(
            user=user,
            change_description=change_description,
            supersede_source=supersede_source,
            **field_updates,
        )

        # Identity propagation — the new row inherits the source's
        # identity_id so it remains part of the same logical step chain.
        # Without this, the default=uuid.uuid4 fires on the new row and
        # the chain breaks for identity lookups.
        if new_version.identity_id != step.identity_id:
            new_version.identity_id = step.identity_id
            new_version.save(update_fields=['identity_id'])

        # --- Child copy 1: Substeps (and their per-substep children) ---
        # Substeps belong to a parent Step (FK). For each version of the
        # parent Step, the substeps fork too — so a PCR DRAFT editing
        # the Step's substep content doesn't leak across other process
        # versions that still reference the prior Step row.
        #
        # Child rows of each Substep (SubstepResource, SubstepTranslation)
        # are copied with the cloned Substep so the content stays
        # complete on the new Step row.
        from Tracker.models.dwi import Substep, SubstepResource, SubstepTranslation
        for sub in Substep.objects.filter(archived=False, step=step):
            new_sub = Substep.objects.create(
                step=new_version,
                identity_id=sub.identity_id,
                order=sub.order,
                title=sub.title,
                body_blocks=sub.body_blocks,
                is_optional=sub.is_optional,
                is_critical=sub.is_critical,
                is_inspection_point=getattr(sub, 'is_inspection_point', False),
                requires_signature=getattr(sub, 'requires_signature', False),
                allow_not_applicable=getattr(sub, 'allow_not_applicable', False),
                scope=getattr(sub, 'scope', None) or 'PER_PART',
                once_per_lot=getattr(sub, 'once_per_lot', False),
                seals_load=getattr(sub, 'seals_load', False),
                expected_duration=sub.expected_duration,
                sampling_rule=getattr(sub, 'sampling_rule', None),
            )
            # tenant-safe: cloned from an in-tenant SubstepResource (FK chain to Step).
            for res in SubstepResource.objects.filter(substep=sub):
                SubstepResource.objects.create(
                    substep=new_sub,
                    equipment_type=res.equipment_type,
                    quantity=res.quantity,
                    notes=res.notes,
                    required=res.required,
                )
            # tenant-safe: filtered by substep (FK chain to in-tenant Step).
            for tr in SubstepTranslation.objects.filter(substep=sub):
                # tenant-safe: cloned from in-tenant SubstepTranslation row.
                SubstepTranslation.objects.create(
                    substep=new_sub,
                    language=tr.language,
                    title=tr.title,
                    body_blocks=tr.body_blocks,
                )

        # --- Child copy 2: StepMeasurementRequirement ---
        # No related_name set; Django default reverse accessor is used via
        # direct model query to be explicit and avoid any accessor surprises.
        for smr in StepMeasurementRequirement.objects.filter(step=step):
            StepMeasurementRequirement.objects.create(
                step=new_version,
                measurement=smr.measurement,
                is_mandatory=smr.is_mandatory,
                sequence=smr.sequence,
                tolerance_upper_override=smr.tolerance_upper_override,
                tolerance_lower_override=smr.tolerance_lower_override,
            )

        # --- Child copy 2: StepRequirement (the step's gates) ---
        for req in step.requirements.filter(archived=False):
            StepRequirement.objects.create(
                tenant=req.tenant,
                step=new_version,
                gate=req.gate,
                order=req.order,
                fpi_scope=req.fpi_scope,
                fpi_quantity=req.fpi_quantity,
                qa_assurance=req.qa_assurance,
                revisit_assignment=req.revisit_assignment,
                revisit_role=req.revisit_role,
            )

        # --- Child copy 3: TrainingRequirement (step-owned only) ---
        # Only copy rows where this step is the exclusive target.
        # Rows linked via `process` or `equipment_type` belong to those
        # aggregates' own version lifecycles and must not be duplicated here.
        from Tracker.services.training import create_training_requirement
        for tr in TrainingRequirement.objects.filter(TrainingRequirement.in_force(),
            step=step,
            process__isnull=True,
            equipment_type__isnull=True,
        ):
            # Through the validating write path (the model's save() no longer
            # full_cleans). min_level travels with the row: copied without it, a
            # requirement set to Trainee came back at the model default (Qualified).
            create_training_requirement(
                step=new_version,
                training_type=tr.training_type,
                min_level=tr.min_level,
                notes=tr.notes,
                tenant=tr.tenant,
            )

        # --- Child copy 4: StepTiming (OneToOne, related_name='timing') ---
        # Timing is step behaviour, so it forks with the step. Without this the new
        # version has no timing row at all: the solver sizes the op to zero minutes and
        # rccp._step_hours returns 0.0, so a versioned step silently becomes free.
        from Tracker.models.scheduling import StepTiming
        # tenant-safe: cloned from an in-tenant StepTiming (OneToOne to Step).
        src_timing = StepTiming.objects.filter(step=step, archived=False).first()
        if src_timing is not None:
            StepTiming.objects.create(
                step=new_version,
                tenant=src_timing.tenant,
                setup_minutes=src_timing.setup_minutes,
                cycle_time_minutes=src_timing.cycle_time_minutes,
                load_unload_per_piece=src_timing.load_unload_per_piece,
                attention_type=src_timing.attention_type,
                external_setup_minutes=src_timing.external_setup_minutes,
                # Left out, a fork dropped the step's first-piece buy-off time (and the
                # diff, which reads timing, showed it changed on every edit).
                first_piece_buyoff_minutes=src_timing.first_piece_buyoff_minutes,
            )

        # --- Child copy 5: measurement definitions and the sampling rulesets in force ---
        # Every fork, not only the editor's (step_for_draft): a fork made any other way
        # (the step form, a script) dropped the step's sampling, lost when its change was
        # implemented (change-control round 4b). The one copy, here.
        _copy_uncopied_children(step, new_version, process)

        # --- Documents (GenericRelation) ---
        # Carried forward automatically by the base
        # SecureModel.create_new_version (clones inside the super() call
        # above), so no explicit copy is needed here.

        # Junction-flip: if the caller scoped this edit to a specific
        # Process version (the PCR-DRAFT editing flow), repoint that
        # process's ProcessStep junction at the new Step version. Other
        # process versions (the still-APPROVED baseline, sibling open
        # DRAFTs) keep pointing at the old Step row — that's how
        # multi-PCR isolation works.
        #
        # StepEdge incidence is also process-scoped (each Process row
        # owns its own set of edges), so the same flip applies — any
        # edge in this process whose endpoint is the old Step row needs
        # to be repointed at the new version. Without this, ELK layout
        # fails with "Referenced shape does not exist" because the
        # process_steps junction now reports the new Step id while the
        # step_edges still cite the old one.
        #
        # When `process` is None we leave junctions alone — legacy
        # editing surfaces (StepsEditor without process context) still
        # version the Step row but no process version is updated to use
        # it. That's the bug; the fix lands at the call site by
        # supplying `process`.
        if process is not None:
            ProcessStep.objects.filter(
                process=process,
                step=step,
            ).update(step=new_version)
            from Tracker.models import StepEdge
            StepEdge.objects.filter(
                process=process, from_step=step,
            ).update(from_step=new_version)
            StepEdge.objects.filter(
                process=process, to_step=step,
            ).update(to_step=new_version)
            repoint_edge_measurements(process)

    return new_version


def repoint_edge_measurements(process) -> int:
    """Re-point every MEASUREMENT decision edge of `process` whose condition measurement
    isn't its from-step's own to the from-step's current definition of the same label —
    the one helper a step fork and a deviation fork call. Forked, the step has new
    definitions, and the edge kept deciding on the old step's (change-control round 5,
    12). Returns how many edges moved."""
    from Tracker.models import StepEdge
    from Tracker.models.mes_lite import MeasurementDefinition
    moved = 0
    for edge in (StepEdge.objects  # tenant-safe: edges of one in-tenant process
                 .filter(process=process, condition_measurement__isnull=False)
                 .select_related('condition_measurement')):
        current = edge.condition_measurement
        if current.step_id == edge.from_step_id:
            continue
        match = (MeasurementDefinition.objects  # tenant-safe: definitions of one in-tenant step
                 .active_current()
                 .filter(step_id=edge.from_step_id, label=current.label).first())
        if match is not None:
            StepEdge.objects.filter(pk=edge.pk).update(condition_measurement=match)  # tenant-safe: one edge
            moved += 1
    return moved


def apply_step_sampling_rules_update(
    step: Steps,
    rules_data: list,
    user=None,
    process=None,
    fallback_rules_data: list | None = None,
    fallback_duration: int | None = None,
    tighten_after: int | None = None,
    gate: dict | None = None,
    acceptance: dict | None = None,
    supplier=None,
) -> SamplingRuleSet:
    """Archive existing active rulesets and create fresh active ones for a step.

    Creates a fallback ruleset first (if supplied), then links it to the new
    main ruleset. The quality gate and acceptance plan are set on the new main
    ruleset in the SAME transaction (so the flow-editor dialog persists rules +
    gate + acceptance in one atomic call). ``gate`` (explicit gate config) takes
    precedence over the ``tighten_after`` shorthand. Re-evaluates sampling for any
    active parts currently at this step.

    Returns the newly created main SamplingRuleSet.
    """
    from Tracker.models import GateMetric, GateAction

    with transaction.atomic():
        # Scope deactivation to the (step, supplier) ruleset so saving one supplier's
        # Receiving Inspection Plan doesn't archive other suppliers' plans on the same
        # step. Flow-editor steps only have null-supplier rulesets, so supplier=None
        # (the default) matches exactly the previous behavior for them.
        replaced = list(step.sampling_ruleset.filter(active=True, supplier=supplier).values_list('pk', flat=True))
        step.sampling_ruleset.filter(pk__in=replaced).update(active=False, archived=True)
        # The fallbacks they had in force on work orders end with them (archiving a
        # record handles what points at it): a trigger left live kept the replaced
        # fallback's rules sampling.
        from Tracker.models import SamplingTriggerState
        SamplingTriggerState.objects.filter(  # tenant-safe: .objects auto-scopes; triggers of this step's rulesets
            ruleset_id__in=replaced, active=True).update(active=False)

        fallback_ruleset = None
        if fallback_rules_data:
            fallback_ruleset = SamplingRuleSet.create_with_rules(
                part_type=step.part_type,
                process=process,
                step=step,
                supplier=supplier,
                name=f"Fallback for Step {step.id}",
                rules=fallback_rules_data,
                created_by=user,
                origin="serializer-update",
                active=True,
                is_fallback=True,
            )

        main_ruleset = SamplingRuleSet.create_with_rules(
            part_type=step.part_type,
            process=process,
            step=step,
            supplier=supplier,
            name=f"Rules for Step {step.id}",
            rules=rules_data,
            fallback_ruleset=fallback_ruleset,
            fallback_duration=fallback_duration,
            created_by=user,
            origin="serializer-update",
            active=True,
            is_fallback=False,
        )

        # Quality gate + acceptance plan on the new ruleset (atomic with the rules).
        dirty: list[str] = []
        if gate and gate.get("gate_metric"):
            # Explicit gate config wins over the tighten_after shorthand.
            main_ruleset.gate_metric = gate.get("gate_metric") or ""
            main_ruleset.gate_threshold = gate.get("gate_threshold")
            main_ruleset.gate_window = gate.get("gate_window") or ""
            main_ruleset.gate_window_n = gate.get("gate_window_n")
            main_ruleset.gate_min_sample = gate.get("gate_min_sample")
            main_ruleset.gate_actions = gate.get("gate_actions") or []
            main_ruleset.gate_capa_type = gate.get("gate_capa_type") or ""
            main_ruleset.gate_capa_severity = gate.get("gate_capa_severity") or ""
            main_ruleset.gate_approval_template_id = gate.get("gate_approval_template")
            dirty += ["gate_metric", "gate_threshold", "gate_window", "gate_window_n",
                      "gate_min_sample", "gate_actions", "gate_capa_type", "gate_capa_severity",
                      "gate_approval_template"]
        elif tighten_after and fallback_ruleset is not None:
            # "Switch to the fallback after N consecutive failures" shorthand.
            main_ruleset.gate_metric = GateMetric.CONSECUTIVE_FAILS
            main_ruleset.gate_threshold = tighten_after
            main_ruleset.gate_actions = [GateAction.TIGHTEN_SAMPLING]
            dirty += ["gate_metric", "gate_threshold", "gate_actions"]

        if acceptance is not None:
            main_ruleset.aql = acceptance.get("aql")
            main_ruleset.inspection_level = acceptance.get("inspection_level") or ""
            main_ruleset.severity = acceptance.get("severity") or ""
            main_ruleset.strategy = acceptance.get("strategy") or ""
            # Z1.9 variables: the single measured characteristic (null for attribute plans).
            main_ruleset.variables_characteristic_id = acceptance.get("variables_characteristic")
            dirty += ["aql", "inspection_level", "severity", "strategy", "variables_characteristic"]

        if dirty:
            main_ruleset.save(update_fields=dirty)

        active_parts = Parts.objects.live().filter(
            step=step,
            part_status__in=status_meaning.AT_STEP_NOT_DONE,
        )
        if active_parts.exists():
            _reevaluate_parts_sampling(list(active_parts))

        return main_ruleset


def update_step_sampling_rules(
    step: Steps,
    rules_data: list,
    user=None,
    process=None,
    fallback_rules_data: list | None = None,
    fallback_duration: int | None = None,
) -> SamplingRuleSet:
    """Supersede (or create) the primary ruleset for a step.

    If an active primary ruleset exists it is versioned via
    ``primary_ruleset.supersede_with()``. A new fallback ruleset is created and
    linked when ``fallback_rules_data`` is supplied.

    Returns the new primary SamplingRuleSet.
    """
    with transaction.atomic():
        # The one resolver: keyed by the step, the highest version (batch 61, 9).
        from Tracker.services.mes.sampling_rules import primary_ruleset as _primary
        primary_ruleset = _primary(step)

        if primary_ruleset:
            new_ruleset = primary_ruleset.supersede_with(
                name=f"{step.name} Rules v{primary_ruleset.version + 1}",
                rules=rules_data,
                created_by=user,
            )
            # Saving a step's rules applies them now: activate the successor, which
            # takes the predecessor out of force (it used to stay active beside it).
            from Tracker.services.mes.sampling_ruleset import activate_sampling_ruleset
            activate_sampling_ruleset(new_ruleset, user)
        else:
            new_ruleset = SamplingRuleSet.create_with_rules(
                part_type=step.part_type,
                process=process,
                step=step,
                name=f"{step.name} Rules v1",
                rules=rules_data,
                created_by=user,
            )

        if fallback_rules_data:
            fallback_ruleset = SamplingRuleSet.create_with_rules(
                part_type=step.part_type,
                process=process,
                step=step,
                name=f"{step.name} Fallback Rules v1",
                rules=fallback_rules_data,
                created_by=user,
                is_fallback=True,
            )
            new_ruleset.fallback_ruleset = fallback_ruleset
            new_ruleset.fallback_duration = fallback_duration
            new_ruleset.save()

        return new_ruleset


def validate_step_sampling_coverage(step: Steps, work_order) -> bool:
    """Return True when the actual sampling rate meets the step's minimum.

    Queries Parts for the given work_order / step pair and compares the
    sampled fraction against ``step.min_sampling_rate``.
    """
    total_parts = Parts.objects.live().filter(work_order=work_order, step=step).count()
    sampled_parts = Parts.objects.live().filter(
        work_order=work_order, step=step, requires_sampling=True
    ).count()
    actual_rate = (sampled_parts / total_parts * 100) if total_parts > 0 else 0
    return actual_rate >= step.min_sampling_rate


# ---------------------------------------------------------------------------
# Internal helpers
# ---------------------------------------------------------------------------

def _reevaluate_parts_sampling(parts_list: list) -> None:
    """Bulk-update sampling fields for a list of Parts after rule changes."""
    updates = []
    for part in parts_list:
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


# ── A draft's own copy of a step ────────────────────────────────────────────────
#
# A step row is shared by a process, its later versions and its copies — that sharing
# is what lets any version's routing be read as it was. A draft that edits a shared
# step (its fields, or anything hung off it: measurements, sampling, training,
# machines, substeps, documents) must first get a copy of its own, so the other
# versions keep theirs. It gets ONE: once the row is used by the draft alone, later
# edits land on it in place, rather than minting a version per edit.

# Fields a clone never carries: identity and the version chain are the copy's own.
_CLONE_SKIP = {'id', 'created_at', 'updated_at', 'version', 'previous_version',
               'is_current_version', 'deleted_at'}


def step_used_elsewhere(step: Steps, process: Processes) -> bool:
    """True when anything but `process` depends on this step row as it stands.

    Another process linking it (any status, archived included — its history still
    reads the row), work already run at it, or parts sitting at it. A row with none of
    those belongs to `process` alone and may be edited in place.
    """
    from Tracker.models.mes_lite import Parts, StepExecution
    # tenant-safe: all three are keyed to one in-tenant step row.
    return (ProcessStep.objects.filter(step=step).exclude(process=process).exists()
            or StepExecution.objects.filter(step=step).exists()
            # live-ok: is the step referenced at all — a deleted unit still points at it.
            or Parts.objects.filter(step=step).exists())


def _clone(obj, **overrides):
    """A fresh row with `obj`'s column values, `overrides` applied."""
    data = {f.attname: getattr(obj, f.attname) for f in obj._meta.concrete_fields
            if f.name not in _CLONE_SKIP and not f.primary_key}
    data.update(overrides)
    return type(obj)._base_manager.create(**data)


def _copy_uncopied_children(old: Steps, new: Steps, process: Processes) -> None:
    """What `create_new_step_version` leaves on the old row, copied for the draft.

    Measurement definitions are owned by their step (FK), and sampling rule sets are
    keyed to it; a fork used to leave both behind, so the draft's copy showed no
    measurements and no sampling rules. The copied measurement requirements are
    pointed at the copied definitions, and a variables plan at its copied
    characteristic. BOM allocation (`BOMLine.consumed_at_step`) is left alone: a line
    points at one step, and BOMs version on their own lifecycle.
    """
    from Tracker.models.mes_lite import MeasurementDefinition, StepMeasurementRequirement
    from Tracker.models.mes_standard import SamplingRule

    md_map = {}
    # The step's live definitions, and any other of its own a copied requirement still
    # points at (a superseded or archived one): no requirement on the new version is left
    # pointing at a definition the old version owns, whose edit would reach both.
    from django.db.models import Q
    referenced = (StepMeasurementRequirement.objects  # tenant-safe: requirement rows of one in-tenant step
                  .filter(step=new).values_list('measurement_id', flat=True))
    # tenant-safe: definitions keyed to one in-tenant step row.
    for md in MeasurementDefinition.objects.filter(step=old).filter(
            Q(archived=False, is_current_version=True) | Q(pk__in=referenced)):
        md_map[md.pk] = _clone(md, step_id=new.pk)
    for old_pk, copy in md_map.items():
        # tenant-safe: requirement rows of one in-tenant step.
        StepMeasurementRequirement.objects.filter(step=new, measurement_id=old_pk).update(measurement=copy)
    # The draft's work-instruction content names the copies too.
    from Tracker.services.dwi.block_refs import remap_step_measurements
    remap_step_measurements(new, {old_pk: copy.pk for old_pk, copy in md_map.items()})

    # Primary rule sets first, then their fallbacks, so a fallback link can be remapped.
    rs_map = {}
    # tenant-safe: rule sets keyed to one in-tenant step row.
    for rs in SamplingRuleSet.objects.filter(step=old, archived=False, active=True).order_by('is_fallback'):
        copy = _clone(
            rs, step_id=new.pk, process_id=process.pk if process is not None else rs.process_id,
            supersedes_id=None, fallback_ruleset_id=None,
            variables_characteristic_id=(md_map[rs.variables_characteristic_id].pk
                                         if rs.variables_characteristic_id in md_map
                                         else rs.variables_characteristic_id),
        )
        rs_map[rs.pk] = (rs, copy)
        for rule in SamplingRule.objects.filter(ruleset=rs, archived=False):  # tenant-safe: one in-tenant rule set
            _clone(rule, ruleset_id=copy.pk)
    for rs, copy in rs_map.values():
        if rs.fallback_ruleset_id in rs_map:
            copy.fallback_ruleset = rs_map[rs.fallback_ruleset_id][1]
            copy.save(update_fields=['fallback_ruleset'])


def step_for_draft(step: Steps, process: Processes, *, user=None, change_description: str | None = None,
                   **field_updates) -> Steps:
    """The row `process` (a draft) edits for `step`: `step` itself when the draft
    already has it alone, else one new copy of it for the draft.

    `field_updates` are applied either way — in place on a row the draft owns, or on
    the copy. The copy carries every child the step has; the draft's junction and
    edges move to it and nothing else does.
    """
    if not process.is_editable:
        raise ValueError(f"{process.name} v{process.version} is approved; start a new version to edit it.")
    # tenant-safe: one in-tenant process's junction.
    if not ProcessStep.objects.filter(process=process, step=step).exists():
        raise ValueError("This step isn't part of that process.")

    with transaction.atomic():
        if not step_used_elsewhere(step, process):
            if field_updates:
                for k, v in field_updates.items():
                    setattr(step, k, v)
                # Keys may be attnames (`outside_supplier_id`) as the editor sends them.
                names = {f.attname: f.name for f in Steps._meta.concrete_fields}
                step.save(update_fields=[names.get(k, k) for k in field_updates])
            return step
        new = create_new_step_version(
            step, user=user, process=process,
            change_description=change_description or f"Draft copy for {process.name} v{process.version}",
            **field_updates,
        )
        return new   # carries its definitions and sampling (create_new_step_version)
