"""
Production gates: one decision function per stage, called by every enforcement point.

A gate is a check that refuses or holds shop-floor work (user decisions 2026-11-11).
Two stages:

- START — "is the process fit to run?": checked before work starts, on every start
  path (Start Work / claim, creating a visit IN_PROGRESS, PATCHing one to IN_PROGRESS,
  starting a load). `decide_start` is the one function they call.
- RELEASE — "is this work acceptable?": checked when the part leaves the step
  (`release_blockers`, behind `Steps.can_advance_from_step`).

Every refusal is a `Blocker` with a stable `GateCode` — overrides key on the code,
never on the message text — plus who clears it and what the floor is waiting on.

Escapes are tiered (user decision): a supervisor override for workflow rules
(training, revisit, reassignment), a bypass request approved by someone else for the
release gates a StepOverride may clear, and none at all for the floor gates whose
owner acts upstream (a disposition, change control, the customer, the order's hold).

Every passed or escaped gate is written to the decision log (`GateDecision`): one row
per visit per gate per stage. Refusals that are later cleared are not kept.

Decisions read recorded facts. Which gates apply to a step is the engineer's choice,
recorded as the step's StepRequirement rows (services/mes/step_gates.py): a gate with
no row doesn't apply to that step.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from enum import StrEnum
from typing import TYPE_CHECKING, Optional

from django.core.exceptions import ValidationError
from django.utils import timezone

if TYPE_CHECKING:
    from Tracker.models import Parts, StepExecution, Steps, WorkOrder


class Stage(StrEnum):
    START = 'START'
    RELEASE = 'RELEASE'


class Escape(StrEnum):
    NONE = 'NONE'                          # its owner acts upstream; nobody on the floor clears it
    SUPERVISOR_OVERRIDE = 'SUPERVISOR_OVERRIDE'
    SIGNED_WAIVER = 'SIGNED_WAIVER'        # reason + segregation of duties + signature
    BYPASS_REQUEST = 'BYPASS_REQUEST'      # a StepOverride someone else approves
    LIMIT_EXTENSION = 'LIMIT_EXTENSION'    # life limits: an approved extension


class GateCode(StrEnum):
    # --- START: no escape on the floor
    CORE_AWAITING_AUTHORISATION = 'core_awaiting_authorisation'
    DEVIATION_EXPIRED = 'deviation_expired'
    WORK_ORDER_NOT_WORKABLE = 'work_order_not_workable'
    PART_QUARANTINED = 'part_quarantined'
    PART_ON_HOLD = 'part_on_hold'
    EQUIPMENT_DOWN = 'equipment_down'
    # --- START: an approved extension (or, for a tool, a reset)
    LIFE_LIMIT = 'life_limit'
    TOOL_LIFE = 'tool_life'
    # --- START: a QA waiver
    FIRST_PIECE_PENDING = 'first_piece_pending'
    # --- START: supervisor override (the codes the API already answers with)
    REVISIT_RULE = 'revisit_rule'
    ASSIGNED_TO_OTHER = 'assigned_to_other'
    TRAINING = 'training_not_authorized'
    # --- RELEASE
    QUARANTINE_HOLD = 'quarantine_hold'
    QA_SIGNOFF = 'qa_signoff'
    FIRST_PIECE = 'first_piece'
    SAMPLING_REQUIRED = 'sampling_required'
    SAMPLING_FAILED = 'sampling_failed'
    MEASUREMENT_OUT_OF_SPEC = 'measurement_out_of_spec'
    SUBSTEPS_INCOMPLETE = 'substeps_incomplete'
    QUALIFIED_OPERATOR = 'qualified_operator'
    OPTIONAL_PART_UNANSWERED = 'optional_part_unanswered'
    NOT_WORKED = 'not_worked'


@dataclass(frozen=True)
class GateSpec:
    code: GateCode
    stage: Stage
    escape: Escape
    clears: str        # who clears it
    waiting_on: str    # what the floor waits for, for the operator screen


_SPECS = [
    GateSpec(GateCode.CORE_AWAITING_AUTHORISATION, Stage.START, Escape.NONE,
             "Reman lead", "the customer's authorisation"),
    GateSpec(GateCode.DEVIATION_EXPIRED, Stage.START, Escape.NONE,
             "Change control", "change control to extend the deviation or return the order to baseline"),
    GateSpec(GateCode.WORK_ORDER_NOT_WORKABLE, Stage.START, Escape.NONE,
             "Production manager", "the work order's hold to clear"),
    GateSpec(GateCode.PART_QUARANTINED, Stage.START, Escape.NONE,
             "QA", "the part's disposition"),
    GateSpec(GateCode.PART_ON_HOLD, Stage.START, Escape.NONE,
             "Supervisor", "the part's hold to be released"),
    GateSpec(GateCode.EQUIPMENT_DOWN, Stage.START, Escape.NONE,
             "Maintenance", "the machine to return to service"),
    GateSpec(GateCode.LIFE_LIMIT, Stage.START, Escape.LIMIT_EXTENSION,
             "Engineering", "an approved life-limit extension"),
    GateSpec(GateCode.TOOL_LIFE, Stage.START, Escape.LIMIT_EXTENSION,
             "Tooling", "the tool to be reset after refurbishment, or an approved extension"),
    GateSpec(GateCode.FIRST_PIECE_PENDING, Stage.START, Escape.SIGNED_WAIVER,
             "QA", "QA to buy off the first piece"),
    GateSpec(GateCode.REVISIT_RULE, Stage.START, Escape.SUPERVISOR_OVERRIDE,
             "Supervisor", "a supervisor to authorise the repeat visit"),
    GateSpec(GateCode.ASSIGNED_TO_OTHER, Stage.START, Escape.SUPERVISOR_OVERRIDE,
             "Supervisor", "a supervisor to reassign the step"),
    GateSpec(GateCode.TRAINING, Stage.START, Escape.SUPERVISOR_OVERRIDE,
             "Supervisor", "a supervisor to authorise an operator without the training"),
    GateSpec(GateCode.QUARANTINE_HOLD, Stage.RELEASE, Escape.BYPASS_REQUEST,
             "QA", "the part's disposition"),
    GateSpec(GateCode.QA_SIGNOFF, Stage.RELEASE, Escape.BYPASS_REQUEST,
             "QA", "QA's sign-off"),
    GateSpec(GateCode.FIRST_PIECE, Stage.RELEASE, Escape.BYPASS_REQUEST,
             "QA", "the first piece to be bought off"),
    GateSpec(GateCode.SAMPLING_REQUIRED, Stage.RELEASE, Escape.BYPASS_REQUEST,
             "QA", "the sampling inspection"),
    GateSpec(GateCode.SAMPLING_FAILED, Stage.RELEASE, Escape.BYPASS_REQUEST,
             "QA", "a disposition of the failed sample"),
    GateSpec(GateCode.MEASUREMENT_OUT_OF_SPEC, Stage.RELEASE, Escape.BYPASS_REQUEST,
             "QA", "the out-of-spec reading to be dealt with"),
    GateSpec(GateCode.SUBSTEPS_INCOMPLETE, Stage.RELEASE, Escape.NONE,
             "Operator", "the work instruction's required substeps"),
    GateSpec(GateCode.QUALIFIED_OPERATOR, Stage.RELEASE, Escape.NONE,
             "Supervisor", "a qualified operator on record"),
    # Not composable: wherever a step asks "used?" about an optional part, the draw is
    # made from the answer as the unit leaves (services/mes/optional_usage).
    GateSpec(GateCode.OPTIONAL_PART_UNANSWERED, Stage.RELEASE, Escape.NONE,
             "Operator", "whether the optional part was used"),
    # Not composable: a step with work content is never passed unseen (has_work_content).
    GateSpec(GateCode.NOT_WORKED, Stage.RELEASE, Escape.NONE,
             "Operator", "the work at the step to be started"),
]
SPECS: dict[GateCode, GateSpec] = {s.code: s for s in _SPECS}

# A gate whose cause changes what the floor waits on (and who the andon calls):
# a machine past its calibration waits on calibration, not maintenance (P1 walk,
# 2026-11-12). Keyed (gate, cause).
CAUSE_WAITING_ON = {
    (GateCode.EQUIPMENT_DOWN, 'calibration'): "the machine to be calibrated",
    (GateCode.EQUIPMENT_DOWN, 'downtime'): "the machine's downtime to be resolved",
}


@dataclass(frozen=True)
class Blocker:
    code: GateCode
    message: str
    # Where it's cleared, when there's a page for it (a life limit's reset / extend).
    link: str = ''
    # A supervisor gate the start will also meet once the floor refusal ahead of it
    # clears — listed so nobody is surprised twice (P5, user ruling 2026-11-11). It
    # doesn't refuse on its own here, and the andon doesn't call for it.
    pending: bool = False
    # Why, where one gate has more than one cause the floor or the andon tells apart
    # (CAUSE_WAITING_ON; 'calibration' on equipment_down). Empty otherwise.
    cause: str = ''
    # What it holds back, for the andon's call (services/mes/andon.py). Set by the
    # start decision; not part of the API body.
    part: Optional['Parts'] = field(default=None, compare=False, repr=False)
    step: Optional['Steps'] = field(default=None, compare=False, repr=False)
    work_order: Optional['WorkOrder'] = field(default=None, compare=False, repr=False)

    @property
    def spec(self) -> GateSpec:
        return SPECS[self.code]

    @property
    def waiting_on(self) -> str:
        return CAUSE_WAITING_ON.get((self.code, self.cause), self.spec.waiting_on)

    def to_dict(self) -> dict:
        return {'code': str(self.code), 'message': self.message, 'stage': str(self.spec.stage),
                'escape': str(self.spec.escape), 'clears': self.spec.clears,
                'waiting_on': self.waiting_on, 'cause': self.cause, 'link': self.link,
                'pending_behind_floor': self.pending}


class StartRefused(ValidationError):
    """A start refused by a gate nobody on the floor can override. A ValidationError so
    every existing caller and the API handler treat it as the refusal it always was; it
    carries the structured blockers for the response."""

    def __init__(self, blockers: list[Blocker]):
        self.blockers = list(blockers)
        super().__init__([b.message for b in self.blockers])


# ============================================================================
# START
# ============================================================================

@dataclass(frozen=True)
class StartContext:
    part: Optional['Parts']
    step: 'Steps'
    work_order: Optional['WorkOrder']
    operator: object
    visit_number: int = 1
    execution: Optional['StepExecution'] = None
    # The production machine the operator chose at Start Work, if they did.
    machine: Optional['Equipments'] = None

    @property
    def process(self):
        return getattr(self.work_order, 'process', None)


def context_for_execution(execution, operator) -> StartContext:
    return StartContext(
        part=execution.part if execution.part_id else None,
        step=execution.step,
        work_order=execution.subject_work_order,
        operator=operator,
        visit_number=execution.visit_number or 1,
        execution=execution,
    )


def _refusal_text(exc: ValidationError) -> str:
    return '; '.join(exc.messages)


def _carries(step, code: GateCode) -> bool:
    """Does the step carry this gate? With no step to ask (a caller checking the floor
    alone), every gate applies."""
    return step is None or step.has_gate(str(code))


def floor_blockers(ctx: StartContext, *, only: set | None = None) -> list[Blocker]:
    """The start gates nobody on the floor can override that the step carries, every
    one that refuses (`only`: just these gates).

    - a reman unit parked on the customer's authorisation;
    - a QUARANTINED part: its disposition decides what happens to it (user decision
      2026-10-20) — except a voided result being re-captured, the one piece of work a
      held part may take;
    - an expired temporary change (deviation);
    - a held, cancelled or completed work order.
    """
    out: list[Blocker] = []
    part, wo, step = ctx.part, ctx.work_order, ctx.step

    def want(code):
        return (only is None or code in only) and _carries(step, code)

    if part is not None and want(GateCode.CORE_AWAITING_AUTHORISATION):
        from Tracker.services.reman.core_steps import assert_workable
        try:
            assert_workable(part)
        except ValidationError as exc:
            out.append(Blocker(GateCode.CORE_AWAITING_AUTHORISATION, _refusal_text(exc)))
    if part is not None and want(GateCode.PART_QUARANTINED):
        from Tracker.models import PartsStatus
        from Tracker.services.qms.report_supersede import awaiting_recapture
        if part.part_status == PartsStatus.QUARANTINED and not awaiting_recapture(part):
            from Tracker.services.qms.nonconformance import nonconformance_hold
            out.append(Blocker(GateCode.PART_QUARANTINED, nonconformance_hold(
                part, then="work it from there.")))
    if part is not None and want(GateCode.PART_ON_HOLD):
        from Tracker.models import PartsStatus
        # REWORK_NEEDED is work to do, not a hold: it stays startable.
        if part.part_status == PartsStatus.ON_HOLD:
            out.append(Blocker(GateCode.PART_ON_HOLD,
                               f"{part.ERP_id} is on hold — release the hold before starting it."))
    if part is not None and want(GateCode.LIFE_LIMIT):
        out += [Blocker(GateCode.LIFE_LIMIT, m, link=f"/details/Parts/{part.id}")
                for m in _life_limit_refusals(part)]
    # Tool life is opt-in, so it needs the step's own row (no `step is None` default).
    if step is not None and (only is None or GateCode.TOOL_LIFE in only) \
            and step.has_gate(str(GateCode.TOOL_LIFE)):
        from Tracker.services.life_tracking.tool_life import start_refusals
        # Each names the tool, and leads to its page (reset / extend there).
        out += [Blocker(GateCode.TOOL_LIFE, m, link=(f"/editor/equipment/{tool.id}/edit"
                                                     if tool is not None else "/editor/tooling"))
                for tool, m in start_refusals(step, ctx.execution)]
    if step is not None and want(GateCode.EQUIPMENT_DOWN):
        machine = start_machine(step, part, ctx.execution, ctx.machine)
        down = machine_down(machine) if machine is not None else no_machine_can_run(step)
        if down:
            out.append(Blocker(GateCode.EQUIPMENT_DOWN, down[0], cause=down[1]))
    if wo is not None and want(GateCode.DEVIATION_EXPIRED):
        from Tracker.services.change_control.temporary import refusal as deviation_refusal
        expired = deviation_refusal(wo)
        if expired:
            out.append(Blocker(GateCode.DEVIATION_EXPIRED, expired))
    if wo is not None and want(GateCode.WORK_ORDER_NOT_WORKABLE):
        from Tracker.services.mes.work_order import start_refusal
        held_or_ended = start_refusal(wo)
        if held_or_ended:
            out.append(Blocker(GateCode.WORK_ORDER_NOT_WORKABLE, held_or_ended))
    # What each holds back, for the andon's call.
    from dataclasses import replace
    return [replace(b, part=part, step=step, work_order=wo) for b in out]


def machine_refusal(machine) -> str | None:
    """Why `machine` can't run work now, or None: not in service, or past its
    calibration (user ruling 2026-11-11: overdue calibration on the production machine
    refuses the start until it is calibrated, as an overdue gauge is refused at
    capture)."""
    found = machine_down(machine)
    return found[0] if found else None


def no_machine_can_run(step) -> tuple[str, str] | None:
    """`(message, cause)` of the first of `step`'s machines when none of them can run
    work now, else None (and None for a step on no machine). With no machine chosen or
    planned, the start runs on whichever the operator picks — refused only when there is
    none to pick (N13)."""
    from Tracker.services.mes.parts import production_machines
    reasons = []
    for m in production_machines(step.id):
        down = machine_down(m)
        if down is None:
            return None
        reasons.append(down)
    return reasons[0] if reasons else None


def machine_down(machine) -> tuple[str, str] | None:
    """`(message, cause)` when `machine` can't run work now, else None. The cause tells
    the andon what the floor waits on (CAUSE_WAITING_ON): 'calibration', 'downtime',
    or '' for a machine not in service.

    An open downtime record — started, not resolved — refuses it too (user ruling
    2026-11-16): the plan already keeps work off a machine for its downtime, so the
    start gate now agrees, and resolving the downtime clears it."""
    if machine is None:
        return None
    if machine.status != 'IN_SERVICE':
        return (f"{machine.name} is {machine.get_status_display().lower()} — it can't run "
                "work until it is back in service.", '')
    down = open_downtime(machine)
    if down is not None:
        from Tracker.services.core.clock import plant_tz
        since = down.start_time.astimezone(plant_tz(machine.tenant_id))   # the plant's clock
        return (f"{machine.name} is down ({down.reason}) since {since:%Y-%m-%d %H:%M} — it "
                "can't run work until the downtime is resolved.", 'downtime')
    if getattr(machine, 'calibration_status', None) in ('OVERDUE', 'FAILED'):
        return (f"{machine.name} is past its calibration — it can't run work until it "
                "is calibrated.", 'calibration')
    return None


def open_downtime(machine):
    """The machine's downtime in force now — started, and not resolved (or ending
    later) — or None. The same window the plan keeps work out of."""
    from django.db.models import Q
    from Tracker.models import DowntimeEvent
    now = timezone.now()
    return (DowntimeEvent.objects  # tenant-safe: .objects auto-scopes
            .filter(equipment=machine, archived=False, start_time__lte=now)
            .filter(Q(end_time__isnull=True) | Q(end_time__gt=now))
            .order_by('start_time').first())


def resume_blockers(ctx: StartContext) -> list[Blocker]:
    """What stops someone going back to a visit they already started. Start-only
    fit-to-run gates (deviation, life limit, training, machine state…) were decided at
    the start and aren't re-checked: work begun inside them is finished (user rulings
    2026-11-11). Only the holds stop it: the work order held or ended, the part on
    hold or quarantined."""
    keep = {GateCode.WORK_ORDER_NOT_WORKABLE, GateCode.PART_ON_HOLD, GateCode.PART_QUARANTINED}
    return floor_blockers(ctx, only=keep)


def start_machine(step, part, execution=None, chosen=None):
    """The machine a start runs on, judged as it is now (gate review 2026-11-11):

    - the one the operator chose at Start Work;
    - a visit already running keeps the machine recorded on it;
    - otherwise the one it is planned for now (live schedule, else authored) — the
      machine stamped when the part arrived may since have been re-planned;
    - else whatever was recorded on the visit."""
    if chosen is not None:
        return chosen
    link = None
    if execution is not None and execution.pk:
        from Tracker.services.mes.equipment import production_link
        link = production_link(execution)
        if link is not None and execution.status == 'IN_PROGRESS':
            return link.equipment
    from Tracker.services.mes.parts import planned_production_machine
    planned = planned_production_machine(step.id, getattr(part, 'id', None))
    return planned if planned is not None else (link.equipment if link else None)


def assert_machine_eligible(step, machine) -> None:
    """A machine chosen at Start Work must be one the step runs on (any authored
    affinity), and not tooling. A step with no authored machines takes any."""
    from django.core.exceptions import ValidationError
    from Tracker.services.mes.parts import production_machines
    allowed = production_machines(step.id)
    if allowed and machine.id not in {m.id for m in allowed}:
        raise ValidationError(f"{machine.name} isn't a machine {step.name} runs on.")


def record_machine(execution, machine) -> None:
    """The visit's PRODUCTION machine is the one it started on: replaces whatever was
    stamped when the part arrived (equipment.set_production_machine)."""
    from Tracker.services.mes.equipment import set_production_machine
    set_production_machine(execution, machine)


def _life_limit_refusals(part) -> list[str]:
    """Each life limit the part (or the core it is) has reached. Read live, not the
    cached status, so calendar expiries are caught."""
    from Tracker.services.life_tracking.reman_cycles import is_reman_cycles
    from Tracker.services.reman.core_steps import core_of
    core = core_of(part)
    # A reman-cycle count is the remans BEGUN: it refuses a new reman (a core not yet
    # started), never the later steps of the reman that reached the limit.
    starting_reman = core is not None and core.status == 'RECEIVED'
    if starting_reman:
        # A core received before its definition existed has no count yet: create it
        # (from the serial's history) so a refusal has a tracking to extend.
        from Tracker.services.life_tracking.reman_cycles import ensure_reman_trackings
        ensure_reman_trackings(core)
    from Tracker.services.life_tracking.life_tracking import amount
    return [f"Life limit reached: {lt.definition.name} ({amount(lt.current_value)} of "
            f"{amount(lt.effective_hard_limit)}) — it needs an approved extension to start."
            for lt in _life_trackings(part)
            # A tracking against a superseded version of its limit doesn't refuse: the
            # current version's spec does (the revision may have raised it).
            if lt.definition.is_current_version and not lt.definition.archived
            and lt.is_blocked and (starting_reman or not is_reman_cycles(lt.definition))]


def _floor_applies(ctx: StartContext) -> list[GateCode]:
    codes = []
    if ctx.part is not None:
        codes += [GateCode.CORE_AWAITING_AUTHORISATION, GateCode.PART_QUARANTINED,
                  GateCode.PART_ON_HOLD, GateCode.LIFE_LIMIT]
    # Logged only when there was a machine to judge: a check that didn't run isn't a pass.
    if ctx.step is not None and start_machine(ctx.step, ctx.part, ctx.execution,
                                              ctx.machine) is not None:
        codes.append(GateCode.EQUIPMENT_DOWN)
    if ctx.step is not None and ctx.step.has_gate(str(GateCode.TOOL_LIFE)):
        codes.append(GateCode.TOOL_LIFE)
    if ctx.work_order is not None:
        codes += [GateCode.DEVIATION_EXPIRED, GateCode.WORK_ORDER_NOT_WORKABLE]
    return [c for c in codes if _carries(ctx.step, c)]


@dataclass
class Outcome:
    code: GateCode
    outcome: str                      # GateDecision.Outcome value
    by: object = None
    reason: str = ''
    reference: str = ''


@dataclass
class StartDecision:
    """What a start was cleared on: the training snapshot to keep on the visit, and
    the outcome of each gate that applied (for the decision log)."""
    snapshot: dict
    outcomes: list[Outcome] = field(default_factory=list)


def _pending_supervisor_gates(ctx: StartContext, authorizer=None) -> list[Blocker]:
    """The supervisor gates this start will meet once the floor refusal ahead of them
    clears (P5, user ruling 2026-11-11): repeat-visit rule, reassignment, training (the
    machine type's too). Judged without raising; nothing written. None when a
    supervisor is already signing in."""
    if authorizer is not None:
        return []
    from Tracker.services.mes.lifecycle import RevisitRefused, check_revisit_rule
    also = "Also needed once that's cleared: a supervisor"
    out: list[Blocker] = []
    part, step, operator = ctx.part, ctx.step, ctx.operator
    if part is not None and ctx.visit_number > 1 and step.has_gate(str(GateCode.REVISIT_RULE)):
        try:
            check_revisit_rule(part, step, operator, visit_number=ctx.visit_number)
        except RevisitRefused as exc:
            out.append(Blocker(GateCode.REVISIT_RULE, f"{also} ({exc.detail})", pending=True))
    ex = ctx.execution
    if ex is not None and ex.assigned_to_id and ex.assigned_to_id != operator.id:
        holder = ex.assigned_to.get_full_name() or ex.assigned_to.get_username()
        out.append(Blocker(GateCode.ASSIGNED_TO_OTHER,
                           f"{also} to reassign it from {holder}.", pending=True))
    missing = training_missing(ctx)
    if missing:
        out.append(Blocker(GateCode.TRAINING, f"{also} (not qualified: {missing}).", pending=True))
    return [replace_ctx(b, ctx) for b in out]


def training_missing(ctx: StartContext) -> str:
    """The training `ctx.operator` lacks for the step (the machine type's too), named, or
    '' when qualified or the step carries no training gate — the competence test a start
    applies (authorize_start), judged without raising."""
    step = ctx.step
    if not step.has_gate(str(GateCode.TRAINING)):
        return ''
    from Tracker.services.training import check_training_authorization
    machine = start_machine(step, ctx.part, ctx.execution, ctx.machine)
    result = check_training_authorization(
        ctx.operator, step, process=ctx.process,
        equipment_type=getattr(machine, 'equipment_type', None))
    return '' if result.authorized else ', '.join(name for name, _ in result.missing)


def queue_refusal(step, work_order, operator, machine=None) -> str | None:
    """Why `operator` can start nothing on `work_order` at `step` now, or None — the
    start gates that don't depend on which unit (the work order, the step's machines,
    a deviation, a tool, competence), as Start Work applies them. The work queue reads
    it per row, so what it offers is what Start Work accepts (N8, N11, N13). A missing
    training reads as a refusal: without a supervisor present, Start Work refuses it."""
    ctx = StartContext(part=None, step=step, work_order=work_order, operator=operator,
                       machine=machine)
    refused = floor_blockers(ctx)
    if refused:
        return refused[0].message
    missing = training_missing(ctx)
    if missing:
        return f"Not trained for {step.name} ({missing}) — a supervisor can authorise the start."
    return None


def replace_ctx(blocker: Blocker, ctx: StartContext) -> Blocker:
    from dataclasses import replace
    return replace(blocker, part=ctx.part, step=ctx.step, work_order=ctx.work_order)


def decide_start(ctx: StartContext, *, authorizer=None, reason=None) -> StartDecision:
    """The one start decision. Raises `StartRefused` for a floor refusal, or a
    `lifecycle.StartGateError` for a supervisor-overridable one (the caller asks for a
    supervisor and calls again with `authorizer`). Writes nothing.

    Reassignment applies only to an existing visit held by someone else."""
    from Tracker.services.mes.lifecycle import (
        NeedsReassignment, OverrideReasonRequired, authorize_start, build_reassignment,
        check_revisit_rule,
    )

    refused = floor_blockers(ctx)
    # The first piece: only its N pieces start until QA buys it off (or waives it).
    from Tracker.services.qms.first_piece import start_blocker
    first_piece = start_blocker(ctx.step, ctx.work_order, ctx.part, ctx.execution, ctx.machine)
    if first_piece is not None:
        refused.append(first_piece)
    if refused:
        # The supervisor gates waiting behind the floor are named now too (P5): the
        # sign-in still opens only once the floor is clear.
        raise StartRefused(refused + _pending_supervisor_gates(ctx, authorizer))
    outcomes = [Outcome(c, 'PASSED') for c in _floor_applies(ctx)]
    if ctx.part is not None and ctx.work_order is not None and ctx.step.has_gate('first_piece'):
        outcomes.append(Outcome(GateCode.FIRST_PIECE_PENDING, 'PASSED'))

    # The repeat-visit rule before the reassignment, training after (the order a
    # supervisor is asked in) — both through the one rule, competence_gates.
    revisit = competence_gates(ctx, authorizer=authorizer, reason=reason, training=False)
    outcomes += revisit.outcomes

    reassignment = None
    ex = ctx.execution
    if ex is not None and ex.assigned_to_id and ex.assigned_to_id != ctx.operator.id:
        if authorizer is None:
            raise NeedsReassignment(current_operator=ex.assigned_to)
        if not (reason or '').strip():
            raise OverrideReasonRequired(detail="A reason is required to reassign.")
        reassignment = build_reassignment(prior=ex.assigned_to, operator=ctx.operator,
                                          authorizer=authorizer, reason=reason)
        outcomes.append(Outcome(GateCode.ASSIGNED_TO_OTHER, 'OVERRIDDEN', authorizer, reason or ''))

    competence = competence_gates(ctx, authorizer=authorizer, reason=reason, revisit=False)
    outcomes += competence.outcomes
    snapshot = competence.snapshot
    if revisit.snapshot.get('revisit_override'):
        snapshot['revisit_override'] = revisit.snapshot['revisit_override']
    if reassignment is not None:
        snapshot['reassignment'] = reassignment.to_dict()
    return StartDecision(snapshot=snapshot, outcomes=outcomes)


def competence_gates(ctx: StartContext, *, authorizer=None, reason=None,
                     revisit: bool = True, training: bool = True) -> StartDecision:
    """Whether `ctx.operator` may work the visit — the repeat-visit rule and training,
    each only where the step carries its gate, training judged on the start machine.
    The one rule a start (decide_start), a hand-off (lifecycle.reassign_execution) and the
    hand-off list (in_flight.hand_off_candidates) read: a hand-off skipped the repeat-visit
    rule, and enforced training where the step's gate is off (a false override on the
    review). Raises RevisitRefused / NotQualified / OverrideReasonRequired as the start
    does; returns the snapshot (with a revisit override when one was given) and the
    gates' outcomes."""
    from Tracker.services.mes.lifecycle import authorize_start, check_revisit_rule
    outcomes = []
    override = None
    if (revisit and ctx.part is not None and ctx.visit_number > 1
            and ctx.step.has_gate(str(GateCode.REVISIT_RULE))):
        override = check_revisit_rule(ctx.part, ctx.step, ctx.operator, visit_number=ctx.visit_number,
                                      authorizer=authorizer, reason=reason)
        outcomes.append(Outcome(GateCode.REVISIT_RULE, 'OVERRIDDEN', authorizer, reason or '')
                        if override is not None else Outcome(GateCode.REVISIT_RULE, 'PASSED'))
    if training and ctx.step.has_gate(str(GateCode.TRAINING)):
        machine = start_machine(ctx.step, ctx.part, ctx.execution, ctx.machine)
        snapshot = authorize_start(ctx.operator, ctx.step, ctx.process, authorizer=authorizer,
                                   reason=reason,
                                   equipment_type=getattr(machine, 'equipment_type', None))
        outcomes.append(Outcome(GateCode.TRAINING, 'OVERRIDDEN', authorizer, reason or '')
                        if snapshot.get('override') else Outcome(GateCode.TRAINING, 'PASSED'))
    else:
        # The step doesn't carry the training gate: the start is recorded as gated (the
        # snapshot the advancement backstop trusts), with nothing checked.
        snapshot = {'authorized': True, 'missing': [], 'verified': [], 'training_gate': False}
    if override is not None:
        snapshot['revisit_override'] = override
    return StartDecision(snapshot=snapshot, outcomes=outcomes)


def record_start(execution, decision: StartDecision, *, by=None, at=None) -> None:
    """Log the start's gate outcomes against the visit, and let a first-piece start join
    (or open) its context's first piece — the call to QA."""
    _record(execution, Stage.START, decision.outcomes, by=by, at=at)
    from Tracker.services.qms.first_piece import join_on_start
    join_on_start(execution)
    # Its tools go on the visit and the run is counted against their life.
    from Tracker.services.life_tracking.tool_life import on_start as tools_on_start
    tools_on_start(execution)


# ============================================================================
# RELEASE
# ============================================================================

def has_work_content(step) -> bool:
    """Whether `step` has work to do: any work instruction (a substep, optional or not,
    per part or per batch) or a batch to complete. A step with none is a pass-through;
    every other step is left only once its work was recorded (rulings 11/03, 12/30)."""
    from Tracker.models import Substep
    return (bool(getattr(step, 'requires_batch_completion', False))
            or Substep.objects.filter(step=step, archived=False).exists())  # tenant-safe: FK to a scoped step


def worked_here(step_execution) -> bool:
    """Whether someone recorded work on the visit: started (or under way), completed, a
    substep recorded on it, or in a load. Arriving isn't work."""
    if step_execution is None:
        return False
    if (step_execution.started_at is not None
            or step_execution.status in ('IN_PROGRESS', 'COMPLETED')):
        return True
    from Tracker.models import BatchExecution, SubstepCompletion
    return (SubstepCompletion.objects.filter(  # tenant-safe: FK-correlated to a scoped visit
                step_execution=step_execution, is_voided=False).exists()
            or BatchExecution.objects.filter(  # tenant-safe: FK-correlated to a scoped part
                step_id=step_execution.step_id, parts=step_execution.part_id).exists())


def release_blockers(step: 'Steps', step_execution, work_order, part=None, *,
                     acted: bool = False) -> list[Blocker]:
    """Everything that holds `step_execution`'s part at `step`, before any bypass.

    `step_execution` may be None — a unit at the step with no visit recorded (placed
    there, or a new order's unit nobody has opened). That is "nothing done yet", not
    "nothing to check": the step's gates hold it as they would an opened unit with
    nothing recorded (user ruling 2026-11-24). Pass `part` then.

    `acted`: a person is moving this very unit on now (its Complete, a force advance,
    shipping, a return accepted) — that records its work here. Without one, a unit at a
    step with work content waits until its work is recorded: the engine never carries a
    unit through a worked step unseen (N9, ruling 12/30)."""
    out: list[Blocker] = []
    if step_execution is not None:
        part = step_execution.part  # None for a core's teardown execution.

    if (not acted and part is not None and not worked_here(step_execution)
            and has_work_content(step)):
        out.append(Blocker(GateCode.NOT_WORKED, f"{part.ERP_id} hasn't been started at this step."))

    # A nonconformance holds the part until its disposition is decided — one question
    # for the quarantine hold, an out-of-spec reading and a failed sample alike
    # (services/qms/nonconformance.py; user ruling 2026-11-17). Each reason once.
    from Tracker.services.qms.nonconformance import nonconformance_hold

    def held(code, why):
        if why and why not in [b.message for b in out]:
            out.append(Blocker(code, why))

    # Quarantine (Parts only — cores carry no quarantine state).
    if part is not None and step.block_on_quarantine:
        held(GateCode.QUARANTINE_HOLD, nonconformance_hold(part))

    # QA sign-off. A first-piece release covers its own context only.
    if step.requires_qa_signoff:
        from Tracker.services.qms.fpi_scope import qa_released
        if not qa_released(step, work_order, part=part):
            out.append(Blocker(GateCode.QA_SIGNOFF, "QA signoff required but not received"))

    # First piece (Parts only).
    if part is not None and step.requires_first_piece_inspection:
        from Tracker.services.qms.fpi_scope import made_under_old_setup
        fpi_status = step.get_fpi_status(work_order, part=part)
        if (fpi_status['status'] not in ('PASSED', 'WAIVED', 'NOT_REQUIRED')
                and not made_under_old_setup(step, work_order, part)):
            ctx = fpi_status.get('context_label')
            out.append(Blocker(GateCode.FIRST_PIECE,
                               f"First Piece Inspection required{f' for {ctx}' if ctx else ''}: "
                               f"{fpi_status['status']}"))

    # Sampling (Parts only).
    if part is not None and step.sampling_required and part.requires_sampling:
        # This visit's sample (user ruling 2026-12-08). Any report at the step satisfied
        # it, so a unit back on a rework loop was released on its first visit's sample
        # (shop-floor hunt, H). The rule is visit_reports, which routing reads too.
        # Decided by the visit's verdict, worst wins (visit_verdict): a PENDING report or
        # placeholder is an inspection not done, which waits (ruling 2026-12-09, "Result
        # pending waits") — the latest report alone let a PENDING one, or a PASS beside a
        # PENDING placeholder, satisfy the gate (shop-floor round 3, 7).
        from Tracker.services.qms.quality_report import visit_reports, visit_verdict
        verdict, _report = visit_verdict(part, step, step_execution)
        if verdict in (None, 'PENDING'):
            out.append(Blocker(GateCode.SAMPLING_REQUIRED, "Sampling inspection required but not completed"))
        elif verdict == 'FAIL':
            # This visit's failures, each on its disposition — by the link (M1).
            held(GateCode.SAMPLING_FAILED, nonconformance_hold(
                part, failures=list(visit_reports(part, step, step_execution).filter(status='FAIL'))))

    # An out-of-spec reading at this visit, when the step blocks on one: held until the
    # disposition it raised is decided. A core's teardown visit has no part and no
    # disposition, so its reading holds it as it stands.
    if step.block_on_measurement_failure and step_execution is not None:  # no visit, no readings
        from Tracker.models import StepExecutionMeasurement
        # A voided reading is taken back (counting()): it doesn't hold the part — the
        # void reopened its substep, which holds it until re-captured (S2).
        if StepExecutionMeasurement.objects.counting().filter(  # tenant-safe: FK-correlated to a scoped visit
                step_execution=step_execution, is_within_spec=False).exists():
            # Held until the visit's failure is on a disposition, decided — by the link
            # (M1); none recorded yet holds it until one is raised.
            from Tracker.services.qms.quality_report import visit_reports
            held(GateCode.MEASUREMENT_OUT_OF_SPEC,
                 nonconformance_hold(part, failures=list(
                     visit_reports(part, step, step_execution).filter(status='FAIL')),
                     since=step_execution.started_at or step_execution.entered_at)
                 if part is not None
                 else "A reading here is out of specification.")

    # The work instruction's required substeps (Parts only).
    if part is not None and step.has_gate(str(GateCode.SUBSTEPS_INCOMPLETE)):
        from Tracker.services.dwi.advancement_gate import substep_completion_blockers
        out += [Blocker(GateCode.SUBSTEPS_INCOMPLETE, m)
                for m in substep_completion_blockers(step, step_execution, work_order, part=part)]

    # A "used?" question on an optional part, whatever gates the step carries: the unit's
    # draw is made from the answer as it leaves, so it doesn't leave unanswered (user
    # ruling 2026-11-24; services/mes/optional_usage).
    if part is not None:
        from Tracker.services.mes.optional_usage import unanswered
        out += [Blocker(GateCode.OPTIONAL_PART_UNANSWERED,
                        f"Say whether {name} was used on {part.ERP_id}")
                for name in unanswered(part, step)]

    # Competence backstop: a visit that never passed a start gate has no training
    # snapshot; it doesn't leave a step that needs training unless the recorded
    # operator is qualified. Visits gated at start are trusted (a cert lapsing
    # mid-step doesn't re-block them).
    if _needs_operator_backstop(step, step_execution, work_order):
        from Tracker.services.training import check_training_authorization
        worker = step_execution.assigned_to if step_execution is not None else None
        if worker is None:
            out.append(Blocker(GateCode.QUALIFIED_OPERATOR,
                               "No qualified operator recorded for a step that requires training"))
        elif not check_training_authorization(worker, step, process=getattr(work_order, 'process', None)).authorized:
            who = worker.get_full_name() or worker.get_username()
            out.append(Blocker(GateCode.QUALIFIED_OPERATOR, f"Operator {who} is not qualified for this step"))
    return out


def _life_trackings(part):
    """The part's life trackings, and its core's when it is one (reman cycles are
    counted on the core)."""
    from django.contrib.contenttypes.models import ContentType
    from django.db.models import Q
    from Tracker.models import LifeTracking
    from Tracker.services.reman.core_steps import core_of
    on = Q(content_type=ContentType.objects.get_for_model(part), object_id=part.pk)
    core = core_of(part)
    if core is not None:
        on |= Q(content_type=ContentType.objects.get_for_model(core), object_id=core.pk)
    return LifeTracking.objects.filter(on).select_related('definition')  # tenant-safe: generic FK to a scoped part


def _needs_operator_backstop(step, step_execution, work_order) -> bool:
    if step_execution is not None and step_execution.training_authorization is not None:
        return False
    if not step.has_gate(str(GateCode.QUALIFIED_OPERATOR)):
        return False
    from Tracker.services.training import get_required_training
    return bool(get_required_training(step, getattr(work_order, 'process', None)))


# Release gates a StepOverride clears, and the block type it names.
BYPASS_BLOCK_TYPE = {
    GateCode.QUARANTINE_HOLD: 'QUARANTINE',
    GateCode.QA_SIGNOFF: 'QA_SIGNOFF',
    GateCode.FIRST_PIECE: 'FPI_REQUIRED',
    GateCode.SAMPLING_REQUIRED: 'SAMPLING_REQUIRED',
    GateCode.SAMPLING_FAILED: 'SAMPLING_REQUIRED',
    GateCode.MEASUREMENT_OUT_OF_SPEC: 'MEASUREMENT_FAILED',
}


def _release_applies(step, step_execution, work_order) -> list[GateCode]:
    """The release gates that applied to this visit — for the decision log. Cheap:
    read from the step's configuration and the part's own facts, not re-checked."""
    from Tracker.models import Substep
    part = step_execution.part
    codes = []
    if part is not None and step.block_on_quarantine:
        codes.append(GateCode.QUARANTINE_HOLD)
    if step.requires_qa_signoff:
        codes.append(GateCode.QA_SIGNOFF)
    if part is not None and step.requires_first_piece_inspection:
        codes.append(GateCode.FIRST_PIECE)
    if part is not None and step.sampling_required and part.requires_sampling:
        codes.append(GateCode.SAMPLING_REQUIRED)
    if step.block_on_measurement_failure:
        codes.append(GateCode.MEASUREMENT_OUT_OF_SPEC)
    if (part is not None and step.has_gate(str(GateCode.SUBSTEPS_INCOMPLETE))
            and Substep.objects.filter(step=step, archived=False).exists()):  # tenant-safe: FK-correlated to a scoped step
        codes.append(GateCode.SUBSTEPS_INCOMPLETE)
    if _needs_operator_backstop(step, step_execution, work_order):
        codes.append(GateCode.QUALIFIED_OPERATOR)
    return codes


def record_release(step_execution, work_order, *, by=None, at=None) -> None:
    """Log a release that went through: each gate that applied passed, or was cleared
    by the approved bypass that names it."""
    from Tracker.services.mes.step_override import live_bypasses
    step = step_execution.step
    if step is None:
        return
    bypasses = {o.block_type: o for o in live_bypasses(step_execution).select_related('approved_by')}
    outcomes = []
    for code in _release_applies(step, step_execution, work_order):
        override = bypasses.get(BYPASS_BLOCK_TYPE.get(code))
        if override is not None:
            outcomes.append(Outcome(code, 'BYPASSED', override.approved_by, override.reason or '',
                                    str(override.id)))
        else:
            outcomes.append(Outcome(code, 'PASSED'))
    _record(step_execution, Stage.RELEASE, outcomes, by=by, at=at)


# ============================================================================
# Decision log
# ============================================================================

def _record(step_execution, stage: Stage, outcomes: list[Outcome], *, by=None, at=None) -> None:
    from Tracker.models import GateDecision
    if step_execution is None or step_execution.pk is None:
        return
    at = at or timezone.now()
    # Appended, never overwritten: a takeover's start doesn't erase the override the
    # visit was first started on.
    GateDecision.objects.bulk_create([  # tenant-safe: keyed to a scoped visit
        GateDecision(tenant_id=step_execution.tenant_id, step_execution=step_execution,
                     gate=str(o.code), stage=str(stage), outcome=o.outcome,
                     decided_by=o.by if o.by is not None else by, decided_at=at,
                     reason=o.reason or '', reference=o.reference or '')
        for o in outcomes])
