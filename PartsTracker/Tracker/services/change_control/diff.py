"""
Process diff service — structured JSON diff between two Process versions.

Used by `ProcessChangeRequest` submission to capture a tangible diff of
what the engineer changed on the DRAFT vs the approved baseline. The
diff is stored on `ProcessChangeRequest.proposed_change_diff` and
becomes the approver's reference (alongside the engineer's narrative in
`proposed_change`).

Shape:

    {
        "from_process_id": "<uuid>",
        "to_process_id": "<uuid>",
        "from_version": 3,
        "to_version": 4,
        "process": {
            # Top-level field diffs on the Process row itself
            "name": {"from": "Foo", "to": "Bar"},
            ...
        },
        "steps": {
            "added": [{"id": "...", "name": "...", "step_type": "..."}],
            "removed": [{"id": "...", "name": "..."}],
            "modified": [
                {"id": "...", "name": "...",
                 "changes": {"is_terminal": {"from": false, "to": true}}},
            ],
        },
        "edges": {
            # Matched by the identity of each end, so a step edited in the draft
            # (a new version, same identity) leaves its connections unchanged.
            "added":   [{"from_step": "...", "to_step": "...",
                         "from_step_identity": "...", "to_step_identity": "...",
                         "edge_type": "..."}],
            "removed": [...],
        },
    }

Notes:
- Steps, substeps and both ends of every edge are matched by `identity_id`, which
  stays the same across versions: editing a step in a PCR draft forks a new Step
  row, and only a real change should show.
- Substeps are grouped under their parent step's identity (`substeps` block).
- Computing the diff is read-only. Nothing replays a diff: when the approved process
  moved underneath a PCR, its author brings it up to date (`rebase.py`) and the diff it
  proposed before is kept beside the fresh draft (`previous_change_diff`).
"""
from __future__ import annotations

import re
from typing import Any, Dict, List, TYPE_CHECKING

if TYPE_CHECKING:
    from Tracker.models import Processes


# Process-level scalar fields we diff. Skip identity / lifecycle fields.
_PROCESS_DIFF_FIELDS = (
    "name",
    "is_remanufactured",
    "is_disassembly",
    "category",
    "default_scrap_rate",
)

# Step-level scalar fields we diff: every field the editor can change (change-control
# hunt round 3, 5 — a draft's terminal status, decision type or outside-process supplier
# changed under review and the approvals stood). A new field goes here or in
# _STEP_NOT_ROUTING; test_change_control_r3_1210 fails on one in neither.
_STEP_DIFF_FIELDS = (
    "name",
    "operation_number",
    "description",
    "expected_duration",
    "max_continuous_minutes",
    "pass_threshold",
    "step_type",
    "is_decision_point",
    "decision_type",
    "is_terminal",
    "terminal_status",
    "max_visits",
    "sampling_required",
    "min_sampling_rate",
    "sequencing_mode",
    "work_center_id",
    "part_advancement_mode",
    "labor_model",
    "scrap_rate",
    "block_on_spc_violation",
    "override_expiry_hours",
    "undo_window_minutes",
    "rollback_requires_approval",
    "requires_batch_completion",
    "is_outside_process",
    "outside_supplier_id",
    "outside_special_process",
    "outside_process_lead_days",
    # A Repair node's code: which repair a check can send a unit to.
    "repair_code_id",
)
# Diffed as lists (_diff_routing): the measurements a step records, its tooling.
_STEP_DIFF_M2M = ("required_measurements", "required_tooling")

# Where a step sits on the routing (ProcessStep).
_PROCESS_STEP_DIFF_FIELDS = ("order", "is_entry_point", "is_exit_point", "auto_advance")

# A measurement a step records (MeasurementDefinition, by its step FK): matched by label
# across versions, as its rows are forked with the step (change-control round 4, 3a).
_MEASUREMENT_DIFF_FIELDS = ("type", "unit", "nominal", "upper_tol", "lower_tol", "required",
                            "spc_enabled", "characteristic_number", "default_equipment_id",
                            "backup_equipment_id")
# How the step's measurements are asked for (StepMeasurementRequirement).
_MEASUREMENT_REQ_DIFF_FIELDS = ("is_mandatory", "sequence", "tolerance_upper_override",
                                "tolerance_lower_override", "substep_id")
# A step's decomposed times (StepTiming).
_TIMING_DIFF_FIELDS = ("setup_minutes", "cycle_time_minutes", "load_unload_per_piece",
                       "attention_type", "external_setup_minutes", "first_piece_buyoff_minutes")
# Training a step or process requires (TrainingRequirement) (round 4, 3c).
_TRAINING_DIFF_FIELDS = ("training_type_id", "min_level")
# What a substep needs on hand (SubstepResource).
_RESOURCE_DIFF_FIELDS = ("equipment_type_id", "quantity", "required", "notes")

_BOOKKEEPING = {"id", "tenant_id", "external_id", "archived", "deleted_at", "created_at",
                "updated_at", "version", "previous_version_id", "is_current_version"}

# Fields that aren't part of the routing: the row's bookkeeping, version chain and
# owner, the matching key, and who's notified.
_NOT_ROUTING = {
    "Substep": _BOOKKEEPING | {"identity_id", "step_id", "source_library_substep_id",
                               "source_library_version"},
    "MeasurementDefinition": _BOOKKEEPING | {"step_id", "label"},   # label is the match key
    "StepMeasurementRequirement": {"id", "step_id", "measurement_id"},
    "StepTiming": _BOOKKEEPING | {"step_id"},
    # The target is the step or process being compared; the other targets aren't routing.
    "TrainingRequirement": _BOOKKEEPING | {"step_id", "process_id", "equipment_type_id",
                                           "job_role_id", "all_staff", "notes"},
    "SubstepResource": _BOOKKEEPING | {"substep_id"},
    # Matched by supplier; its owner, name and lifecycle aren't the plan. The fallback
    # is diffed as its own text beside its main ruleset.
    "SamplingRuleSet": _BOOKKEEPING | {"part_type_id", "process_id", "step_id", "supplier_id",
                                       "name", "origin", "active", "supersedes_id",
                                       "fallback_ruleset_id", "created_by_id", "modified_by_id",
                                       "is_fallback"},
    "SamplingRule": _BOOKKEEPING | {"ruleset_id", "created_by_id", "modified_by_id",
                                    "algorithm_description", "last_validated"},
    "Processes": {"id", "tenant_id", "external_id", "archived", "deleted_at", "created_at",
                  "updated_at", "version", "previous_version_id", "is_current_version",
                  "part_type_id", "status", "change_description", "approved_at",
                  "approved_by_id", "is_temporary", "temporary_until", "temporary_change_id"},
    "Steps": {"id", "tenant_id", "external_id", "archived", "deleted_at", "created_at",
              "updated_at", "version", "previous_version_id", "is_current_version",
              "identity_id", "part_type_id", "material_id", "notification_users"},
    "ProcessStep": {"id", "process_id", "step_id"},
    "StepEdge": {"id", "process_id", "from_step_id", "to_step_id"},
}

# Every record that points at a routing model is diffed (by its accessor) or listed
# here with why it isn't part of the routing. test_change_control_r4_1215 fails on a
# relation in neither, so the next attached record can't slip past review
# (change-control round 4, 3d).
_DIFFED_RELATIONS = {
    "Processes": {"process_steps", "step_edges", "training_requirements"},
    "Steps": {"measurement_definitions", "stepmeasurementrequirement_set", "requirements", "sampling_ruleset",
              "equipment_affinities", "substeps", "training_requirements", "timing",
              "process_memberships", "outgoing_edges", "incoming_edges"},
    "Substep": {"resources", "measurement_requirements"},
}
_HISTORY = "what happened at the step: history, not routing"
_NOT_ROUTING_RELATIONS = {
    "Processes": {
        "default_for_disassembly": "the part type's pointer to its process",
        "change_requests": "the change record itself",
        "next_versions": "the version chain",
        "work_orders": "orders running the process, not its content",
        "samplingruleset_set": "every ruleset belongs to a step (required) and is diffed there",
    },
    "Steps": {
        "assembly_installations": _HISTORY, "batch_executions": _HISTORY, "capa_set": _HISTORY,
        "fpi_records": _HISTORY, "material_stagings": _HISTORY, "material_usages": _HISTORY,
        "ncrs": _HISTORY, "outside_process_shipments": _HISTORY, "qa_approvals": _HISTORY,
        "qualityreports_set": _HISTORY, "dispositions": _HISTORY,
        "severity_states": _HISTORY, "samplingtriggerstate_set": _HISTORY,
        "scheduled_tasks": _HISTORY, "incoming_executions": _HISTORY, "executions": _HISTORY,
        "stepgatefiring_set": _HISTORY, "steptransitionlog_set": _HISTORY,
        "time_entries": _HISTORY,
        "active_parts": "the parts at the step now",
        "bom_lines_consumed_here": "the BOM's, changed with the BOM",
        "next_versions": "the version chain",
        "three_d_models": "a versioned product-definition document of its own",
        "changeovers_from": "the work centre's setup matrix, scheduling configuration",
        "changeovers_to": "the work centre's setup matrix, scheduling configuration",
    },
    "Substep": {
        "quality_reports": _HISTORY, "sampling_decisions": _HISTORY,
        "step_execution_measurements": _HISTORY, "completions": _HISTORY,
        "gate_completions": _HISTORY, "responses": _HISTORY,
        "next_versions": "the version chain",
        "translations": "a translation of the substep's text; the text itself is diffed",
    },
    "ProcessStep": {},
    "StepEdge": {},
}

# An edge's identity: the logical step at each end (Step.identity_id), its type, and
# `pre_approved` — so making a repair pre-approved at a check, or taking that away,
# shows as a changed branch rather than as no change at all. Ends are matched by step
# IDENTITY, not row id: editing a step in a PCR draft forks a new version and
# re-points the draft's edges to it, and keyed by row id every connection of an
# edited step read as removed and re-added though the routing hadn't changed.


def compute_process_diff(from_process: "Processes", to_process: "Processes") -> Dict[str, Any]:
    """Compare two Process versions and return a structured diff dict.

    `from_process` is the baseline (typically the APPROVED process the
    PCR targets); `to_process` is the DRAFT being proposed. The diff
    shape is documented in this module's header.

    Read-only — does not mutate either process. Safe to call repeatedly.
    """
    diff: Dict[str, Any] = {
        "from_process_id": str(from_process.id),
        "to_process_id": str(to_process.id),
        "from_version": getattr(from_process, "version", None),
        "to_version": getattr(to_process, "version", None),
        "process": {**_diff_scalars(from_process, to_process, _PROCESS_DIFF_FIELDS),
                    **_diff_training(from_process, to_process)},
        "steps": _diff_steps(from_process, to_process),
        "edges": _diff_edges(from_process, to_process),
        "substeps": _diff_substeps(from_process, to_process),
    }
    return diff


def diff_has_changes(diff: Dict[str, Any] | None) -> bool:
    """Whether a diff from `compute_process_diff` changes anything at all."""
    if not diff:
        return False
    steps = diff.get("steps") or {}
    edges = diff.get("edges") or {}
    return bool(
        diff.get("process")
        or steps.get("added") or steps.get("removed") or steps.get("modified")
        or edges.get("added") or edges.get("removed")
        or diff.get("substeps")
    )


# ---------------------------------------------------------------------------
# Internal helpers
# ---------------------------------------------------------------------------

def _gate_setting(row) -> str:
    """How a step's gate row is set, in words, for the diff."""
    if row.gate == 'first_piece':
        # The editor's words for the scope, so the diff reads as the screen does.
        scope = {'PER_WORKORDER': 'Per work order', 'PER_SHIFT': 'Per shift',
                 'PER_EQUIPMENT': 'Per equipment'}.get(row.fpi_scope or 'PER_WORKORDER',
                                                       row.fpi_scope)
        pieces = f", {row.fpi_quantity} pieces" if (row.fpi_quantity or 1) > 1 else ''
        signed = ", buy-off signature + password" if row.qa_assurance == 'PASSWORD' else ''
        return f"on ({scope}{pieces}{signed})"
    if row.gate == 'qa_signoff':
        return f"on ({'signature + password' if row.qa_assurance == 'PASSWORD' else 'check off'})"
    if row.gate == 'revisit_rule':
        role = f": {row.revisit_role.name}" if row.revisit_assignment == 'ROLE' and row.revisit_role else ''
        return f"on ({row.revisit_assignment}{role})"
    return "on"


def _diff_gates(a, b) -> Dict[str, Dict[str, Any]]:
    """{'gate:<code>': {from, to}} for each gate added, removed or set differently
    between two versions of a step — its StepRequirement rows (2026-11-11). Absent
    reads "off"."""
    ra = {r.gate: _gate_setting(r) for r in a.requirements.filter(archived=False)}
    rb = {r.gate: _gate_setting(r) for r in b.requirements.filter(archived=False)}
    return {f"gate:{g}": {"from": ra.get(g, "off"), "to": rb.get(g, "off")}
            for g in sorted(set(ra) | set(rb)) if ra.get(g) != rb.get(g)}


def _diff_routing(a, b) -> Dict[str, Dict[str, Any]]:
    """{'machines' / 'tooling': {from, to}} when a step version's machine list (each
    with its grade) or its required tooling differs (10b, 2026-11-16): both are
    controlled content, changed through the process change, so the PCR shows them."""
    def machines(step):
        rows = step.equipment_affinities.filter(archived=False).select_related('equipment') \
            if hasattr(step, 'equipment_affinities') else []
        # The grade's short name ("dialed in"), not its long label ("Dialed in (proven
        # best)"), which read as nested brackets in the diff.
        return ", ".join(sorted(f"{r.equipment.name} ({r.affinity.replace('_', ' ')})"
                                for r in rows)) or "none"

    def tooling(step):
        return ", ".join(sorted(f.name for f in step.required_tooling.filter(archived=False))) or "none"

    def measurements(step):
        # How each is asked for, not just which: mandatory, order, overrides, substep.
        rows = (step.stepmeasurementrequirement_set.select_related('measurement', 'substep')
                .order_by('measurement__label', 'sequence'))
        return "; ".join(_row_text(r.measurement.label, r, _MEASUREMENT_REQ_DIFF_FIELDS)
                         for r in rows) or "none"

    out = {}
    for key, read in (("machines", machines), ("tooling", tooling),
                      ("measurements", measurements)):
        va, vb = read(a), read(b)
        if va != vb:
            out[key] = {"from": va, "to": vb}
    return out


def _chain_root(obj):
    """The first version of `obj`'s version chain — the entity it is a version of."""
    seen, cur = set(), obj
    while getattr(cur, "previous_version_id", None) and cur.pk not in seen:
        seen.add(cur.pk)
        cur = cur.previous_version
    return cur


_UUID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")


def _reference_models() -> list:
    """The models a diffed `*_id` field can point at (every field list the diff reads)."""
    from Tracker.models import (MeasurementDefinition, ProcessStep, Processes, SamplingRuleSet,
                                StepMeasurementRequirement, Steps, SubstepResource,
                                TrainingRequirement)
    fields = {**{f: Steps for f in _STEP_DIFF_FIELDS}, **{f: Processes for f in _PROCESS_DIFF_FIELDS},
              **{f: ProcessStep for f in _PROCESS_STEP_DIFF_FIELDS},
              **{f: MeasurementDefinition for f in _MEASUREMENT_DIFF_FIELDS},
              **{f: StepMeasurementRequirement for f in _MEASUREMENT_REQ_DIFF_FIELDS},
              **{f: TrainingRequirement for f in _TRAINING_DIFF_FIELDS},
              **{f: SubstepResource for f in _RESOURCE_DIFF_FIELDS},
              **{f: SamplingRuleSet for f in _SAMPLING_DIFF_FIELDS}}
    out = []
    for f, model in fields.items():
        if not f.endswith("_id"):
            continue
        try:
            related = model._meta.get_field(f.removesuffix("_id")).related_model
        except Exception:  # noqa: BLE001 - a field a model lacks isn't a reference here
            continue
        if related is not None and related not in out:
            out.append(related)
    return out


def normalise_refs(diff, _cache=None):
    """`diff` with every reference to a versioned row read as its version-chain root — the
    identity _field_value compares by. A diff stored before references were (an order's
    approved_diff, a change's proposed diff: row ids) and a fresh one then compare alike,
    so an order approved then isn't refused as changed (change-control round 6, 5
    follow-up). Ids of anything else (a process, a step identity) are left as they are."""
    cache = {} if _cache is None else _cache
    models = cache.setdefault("__models__", _reference_models())

    def root(uid):
        if uid not in cache:
            cache[uid] = uid
            for model in models:
                manager = getattr(model, "all_tenants", None) or model._default_manager
                obj = manager.filter(pk=uid).first()
                if obj is not None:
                    cache[uid] = str(_chain_root(obj).pk)
                    break
        return cache[uid]

    if isinstance(diff, dict):
        return {k: normalise_refs(v, cache) for k, v in diff.items()}
    if isinstance(diff, list):
        return [normalise_refs(v, cache) for v in diff]
    if isinstance(diff, str):
        return _UUID.sub(lambda m: root(m.group(0)), diff)
    return diff


def _field_value(row, field):
    """A field as the diff compares it — the one rule for every field it reads. A
    reference (`*_id`) by the referenced entity's stable identity, not its row id: a new
    version of a work centre, supplier, repair code or machine is the same entity (user
    ruling 2026-12-09), so re-pointing to it isn't a change (change-control round 6, 5).
    A version-chain root for a versioned row; a substep by its identity; a measurement
    definition by its label (a re-forked step clones its definitions — round 5, 7)."""
    if not field.endswith("_id"):
        # As stored, compared as values (0 and 0.0000 are one rate); _jsonable on output.
        return getattr(row, field, None)
    if getattr(row, field, None) is None:
        return None
    ref = getattr(row, field.removesuffix("_id"), None)
    if ref is None:
        return _jsonable(getattr(row, field))
    if field == "substep_id":
        return str(ref.identity_id)
    if field == "variables_characteristic_id":
        return ref.label
    return str(_chain_root(ref).pk)


def _row_text(name: str, row, fields: tuple[str, ...]) -> str:
    """A related row in words for the diff: its name and each field's value
    (_field_value: references by their stable identity)."""
    return f"{name} (" + ", ".join(f"{f.removesuffix('_id')}={_jsonable(_field_value(row, f))}"
                                   for f in fields) + ")"


def _diff_rows(prefix: str, rows_a, rows_b, key, fields) -> Dict[str, Dict[str, Any]]:
    """{'<prefix>:<key>': {from, to}} for each attached row added, removed or changed —
    rows matched by `key(row)`, compared field by field. Absent reads "none"."""
    ra = {key(r): _row_text(key(r), r, fields) for r in rows_a}
    rb = {key(r): _row_text(key(r), r, fields) for r in rows_b}
    return {f"{prefix}:{k}": {"from": ra.get(k, "none"), "to": rb.get(k, "none")}
            for k in sorted(set(ra) | set(rb)) if ra.get(k) != rb.get(k)}


def _training_rows(owner):
    return owner.training_requirements.filter(archived=False).select_related('training_type')


def _diff_training(a, b) -> Dict[str, Dict[str, Any]]:
    """The training a step or process requires, by training type (round 4, 3c)."""
    return _diff_rows("training", _training_rows(a), _training_rows(b),
                      lambda r: r.training_type.name, ("min_level",))


# A sampling rule as the diff lists it.
_SAMPLING_RULE_DIFF_FIELDS = ("rule_type", "value", "order")
# A sampling ruleset's plan and gate (round 4b); its rules are listed beside them.
_SAMPLING_DIFF_FIELDS = ("aql", "inspection_level", "severity", "strategy",
                         "variables_characteristic_id", "fallback_duration", "gate_metric",
                         "gate_threshold", "gate_window", "gate_window_n", "gate_min_sample",
                         "gate_actions", "gate_capa_type", "gate_capa_severity",
                         "gate_approval_template_id")


def _sampling_value(rs, field):
    """A plan field as the diff compares it (_field_value, the one rule)."""
    return _jsonable(_field_value(rs, field))


def _sampling_text(rs) -> str:
    rules = ", ".join(f"{r.rule_type}={r.value}" for r in rs.rules.filter(archived=False).order_by("order"))
    plan = ", ".join(f"{f.removesuffix('_id')}={_sampling_value(rs, f)}"
                     for f in _SAMPLING_DIFF_FIELDS if getattr(rs, f) not in (None, "", []))
    fallback = f"; fallback: {_sampling_text(rs.fallback_ruleset)}" if rs.fallback_ruleset_id else ""
    return f"rules [{rules}]" + (f"; {plan}" if plan else "") + fallback


def _diff_sampling(rows_a, rows_b) -> Dict[str, Dict[str, Any]]:
    """{'sampling:<supplier or all>': {from, to}} — the rulesets in force (not fallbacks,
    which ride on their main ruleset), matched by supplier (round 4b: an inspection-
    frequency change is routing content)."""
    def key(rs):
        return rs.supplier.name if rs.supplier_id else "all suppliers"
    ra = {key(r): _sampling_text(r) for r in rows_a}
    rb = {key(r): _sampling_text(r) for r in rows_b}
    return {f"sampling:{k}": {"from": ra.get(k, "none"), "to": rb.get(k, "none")}
            for k in sorted(set(ra) | set(rb)) if ra.get(k) != rb.get(k)}


def _rulesets(**where):
    from Tracker.models import SamplingRuleSet
    return (SamplingRuleSet.objects  # tenant-safe: .objects auto-scopes
            .filter(archived=False, active=True, is_fallback=False, **where)
            .select_related("supplier", "fallback_ruleset"))


def _diff_attached(a, b) -> Dict[str, Dict[str, Any]]:
    """What hangs off two versions of a step besides its fields: its measurement
    definitions (round 4, 3a), its training, and its times."""
    def defs(step):
        # The current version only: a rename or new tolerance is one change, not an old
        # row and a new one (change-control round 5, 10).
        return step.measurement_definitions.filter(archived=False, is_current_version=True)

    def timing(step):
        # No row raises RelatedObjectDoesNotExist, an AttributeError: getattr's default.
        t = getattr(step, 'timing', None)
        return [t] if t is not None and not t.archived else []

    ta, tb = timing(a), timing(b)
    return {
        **_diff_rows("measurement", defs(a), defs(b), lambda m: m.label,
                     _MEASUREMENT_DIFF_FIELDS),
        **_diff_training(a, b),
        **_diff_rows("timing", ta, tb, lambda t: "times", _TIMING_DIFF_FIELDS),
        **_diff_sampling(_rulesets(step=a), _rulesets(step=b)),
    }


def _diff_scalars(a, b, fields: tuple[str, ...]) -> Dict[str, Dict[str, Any]]:
    """Return {field: {from, to}} for any field that differs between a and b."""
    result: Dict[str, Dict[str, Any]] = {}
    for f in fields:
        va = _field_value(a, f)   # references by their stable identity (round 6, 5)
        vb = _field_value(b, f)
        if va != vb:
            result[f] = {"from": _jsonable(va), "to": _jsonable(vb)}
    return result


def _diff_steps(from_process: "Processes", to_process: "Processes") -> Dict[str, Any]:
    """Step-membership + per-step scalar diff. Steps are matched by id.

    Steps are matched across processes by `identity_id` — a stable UUID
    copied unchanged across versions. Two Step rows that share an
    identity_id are versions of the same logical step, even if their
    row ids differ (which happens when one side has been versioned via
    the PCR-DRAFT editing flow). Field changes between them surface as
    a "modified" entry.

    Steps that appear on only one identity_id after reconciliation are
    genuinely added or removed.
    """
    from_rows = list(from_process.process_steps.select_related('step'))
    to_rows = list(to_process.process_steps.select_related('step'))
    from_by_identity = {ps.step.identity_id: ps.step for ps in from_rows}
    to_by_identity = {ps.step.identity_id: ps.step for ps in to_rows}
    # Where each sits on the routing (entry / exit, auto-advance, order).
    from_ps = {ps.step.identity_id: ps for ps in from_rows}
    to_ps = {ps.step.identity_id: ps for ps in to_rows}

    added: List[Dict[str, Any]] = []
    removed: List[Dict[str, Any]] = []
    modified: List[Dict[str, Any]] = []

    for identity, b in to_by_identity.items():
        a = from_by_identity.get(identity)
        if a is None:
            added.append(_step_summary(b))
            continue
        changes = {**_diff_scalars(a, b, _STEP_DIFF_FIELDS), **_diff_gates(a, b),
                   **_diff_routing(a, b), **_diff_attached(a, b),
                   **_diff_scalars(from_ps[identity], to_ps[identity], _PROCESS_STEP_DIFF_FIELDS)}
        if changes:
            modified.append({**_step_summary(b), "changes": changes})

    for identity, a in from_by_identity.items():
        if identity not in to_by_identity:
            removed.append(_step_summary(a))

    return {"added": _by_identity(added), "removed": _by_identity(removed),
            "modified": _by_identity(modified)}


_SUBSTEP_DIFF_FIELDS = (
    "title",
    "order",
    "is_optional",
    "is_critical",
    "is_inspection_point",
    "requires_signature",
    "allow_not_applicable",
    "scope",
    "expected_duration",
    # How it's sampled, and whether it seals a load or runs once per lot (round 4, 3b).
    "sampling_rule_id",
    "seals_load",
    "once_per_lot",
)


def _diff_substeps(from_process: "Processes", to_process: "Processes") -> Dict[str, Any]:
    """Per-Step substep diff, keyed by parent Step's identity_id.

    Each Step on the process has its own Substep rows (forked when the
    Step is versioned). Match substeps by their stable `identity_id`,
    grouped under their parent Step's identity_id so the consumer can
    show "substeps changed on the Cleaning step."

    body_blocks comparisons are intentionally shallow — a deep TipTap
    JSON diff would be expensive and noisy; we just flag that the
    block changed so the UI can offer a side-by-side body view.
    """
    from Tracker.models.dwi import Substep

    result: Dict[str, Any] = {}

    from_steps_by_identity = {
        ps.step.identity_id: ps.step for ps in from_process.process_steps.all()
    }
    to_steps_by_identity = {
        ps.step.identity_id: ps.step for ps in to_process.process_steps.all()
    }
    shared_step_identities = (
        set(from_steps_by_identity) & set(to_steps_by_identity)
    )
    if not shared_step_identities:
        return result

    for step_identity in shared_step_identities:
        from_step = from_steps_by_identity[step_identity]
        to_step = to_steps_by_identity[step_identity]
        from_subs = {
            s.identity_id: s for s in Substep.objects.filter(archived=False, step=from_step)
        }
        to_subs = {
            s.identity_id: s for s in Substep.objects.filter(archived=False, step=to_step)
        }
        added: List[Dict[str, Any]] = []
        removed: List[Dict[str, Any]] = []
        modified: List[Dict[str, Any]] = []

        for identity, b in to_subs.items():
            a = from_subs.get(identity)
            if a is None:
                added.append(_substep_summary(b))
                continue
            changes = {
                **_diff_scalars(a, b, _SUBSTEP_DIFF_FIELDS),
                # What it needs on hand, and the measurements it asks for.
                **_diff_rows("resource", a.resources.filter(archived=False).select_related('equipment_type'),
                             b.resources.filter(archived=False).select_related('equipment_type'),
                             lambda r: r.equipment_type.name, _RESOURCE_DIFF_FIELDS),
                **_diff_rows("measurement", a.measurement_requirements.select_related('measurement'),
                             b.measurement_requirements.select_related('measurement'),
                             lambda r: r.measurement.label,
                             tuple(f for f in _MEASUREMENT_REQ_DIFF_FIELDS if f != "substep_id")),
            }
            if a.body_blocks != b.body_blocks:
                changes["body_blocks"] = {"changed": True}
            if changes:
                modified.append({**_substep_summary(b), "changes": changes})

        for identity, a in from_subs.items():
            if identity not in to_subs:
                removed.append(_substep_summary(a))

        if added or removed or modified:
            result[str(step_identity)] = {
                "added": _by_identity(added),
                "removed": _by_identity(removed),
                "modified": _by_identity(modified),
            }

    return result


def _substep_summary(substep) -> Dict[str, Any]:
    return {
        "id": str(substep.id),
        "identity_id": str(substep.identity_id),
        "title": substep.title,
        "order": substep.order,
    }


def _diff_edges(from_process: "Processes", to_process: "Processes") -> Dict[str, Any]:
    """Edge-membership diff, edges matched by `_edge_key`."""
    related = ('from_step', 'to_step', 'condition_measurement')
    from_edges = {_edge_key(e): e for e in from_process.step_edges.select_related(*related)}
    to_edges = {_edge_key(e): e for e in to_process.step_edges.select_related(*related)}

    # Sorted: a set difference comes out in hash order, which a restart changes, and a
    # recomputed diff in a new order read as a changed draft and withdrew the approvals
    # (change-control round 4, 5).
    added = [_edge_summary(to_edges[k]) for k in sorted(to_edges.keys() - from_edges.keys(), key=repr)]
    removed = [_edge_summary(from_edges[k]) for k in sorted(from_edges.keys() - to_edges.keys(), key=repr)]
    return {"added": added, "removed": removed}


def _by_identity(rows: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """A diff list in a fixed order (round 4, 5): by identity, then id."""
    return sorted(rows, key=lambda r: (r.get("identity_id", ""), r.get("id", "")))


def _step_summary(step) -> Dict[str, Any]:
    return {
        "id": str(step.id),
        # identity_id is the stable cross-version key — use it when
        # cross-referencing changes between two diffs (e.g. detecting
        # whether two PCRs touched the same logical step at approval).
        "identity_id": str(step.identity_id),
        "name": step.name,
        "step_type": getattr(step, "step_type", None),
    }


# The edge fields its key carries (with the ends' identities): every editable one, so a
# changed condition, continuity rule or time limit reads as a changed branch.
_EDGE_DIFF_FIELDS = ("edge_type", "pre_approved", "tech_continuity", "max_minutes",
                     "condition_measurement_id", "condition_operator", "condition_value")


def _edge_key(edge) -> tuple:
    # The condition's measurement by its label: a versioned step's measurements are
    # new rows, as its steps are (matched by identity).
    cond = edge.condition_measurement.label if edge.condition_measurement_id else None
    return (edge.from_step.identity_id, edge.to_step.identity_id,
            edge.edge_type, edge.pre_approved, edge.tech_continuity, edge.max_minutes,
            cond, edge.condition_operator, _jsonable(edge.condition_value))


def _edge_summary(edge) -> Dict[str, Any]:
    return {
        "from_step": str(edge.from_step_id),
        "to_step": str(edge.to_step_id),
        # The key the edge was matched on — what rebase resolves the ends by.
        "from_step_identity": str(edge.from_step.identity_id),
        "to_step_identity": str(edge.to_step.identity_id),
        # Names for the reader; the ids above are what rebase resolves.
        "from_step_name": edge.from_step.name,
        "to_step_name": edge.to_step.name,
        "edge_type": edge.edge_type,
        "pre_approved": edge.pre_approved,
        "tech_continuity": _jsonable(edge.tech_continuity),
        "max_minutes": edge.max_minutes,
        "condition_measurement": (edge.condition_measurement.label
                                  if edge.condition_measurement_id else None),
        "condition_operator": edge.condition_operator,
        "condition_value": _jsonable(edge.condition_value),
    }


def _jsonable(v: Any) -> Any:
    """Coerce values into JSON-serializable form for the diff payload."""
    if v is None or isinstance(v, (bool, int, float, str)):
        return v
    return str(v)
