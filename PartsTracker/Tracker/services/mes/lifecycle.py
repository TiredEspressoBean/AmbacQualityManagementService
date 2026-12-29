"""
Step-execution lifecycle transitions — the operator work-start state machine.

Owns the waiting -> in-process transition and its gates (competence +
reassignment) in ONE place, instead of re-implementing them across the
create / claim / update viewset actions. The viewset stays thin: it handles
HTTP and the second-person supervisor password verification, then delegates
here and translates the domain errors below into responses.

Split:
  - `authorize_start(...)` — the competence RULE. Returns the authorization
    snapshot to persist on `StepExecution.training_authorization`, or raises.
    Used by `create` (pre-save) and `update` (serializer-driven save).
  - `start_execution(...)` — applies the transition (reassignment + competence,
    then assigned_to / status / snapshot / save) to an existing row. Used by
    `claim` (and any future non-serializer caller).

The `authorizer` passed in is an already-verified supervisor (a DIFFERENT user
holding the override permission — the viewset checks the password). Keeping
credential verification out of here is deliberate: the state machine has no
business touching request/auth internals.
"""
from dataclasses import dataclass

from django.utils import timezone


class StartGateError(Exception):
    """Base class for work-start gate refusals (translated to HTTP by the viewset)."""


class NotQualified(StartGateError):
    """Operator isn't qualified and no supervisor override was supplied."""

    def __init__(self, missing):
        self.missing = missing
        super().__init__("Operator is not qualified for this step.")


class NeedsReassignment(StartGateError):
    """The step is assigned to a different operator; a supervisor must reassign."""

    def __init__(self, current_operator):
        self.current_operator = current_operator
        super().__init__("Step is assigned to another operator.")


class RevisitRefused(StartGateError):
    """A repeat visit to a step whose revisit rule this operator doesn't meet:
    DIFFERENT (they worked an earlier visit) or ROLE (they lack the step's revisit
    role). SAME is the assignment gate: the revisit is assigned to the previous worker
    (`parts._get_operator_for_step`), so anyone else meets `NeedsReassignment`."""

    def __init__(self, detail):
        self.detail = detail
        super().__init__(detail)


class OverrideReasonRequired(StartGateError):
    """A supervisor authorization was supplied without the required reason.

    `detail` lets callers keep a context-specific message (e.g. reassignment vs
    competence override) while sharing one error code.
    """

    def __init__(self, missing=None, detail=None):
        self.missing = missing
        self.detail = detail or "An override reason is required."
        super().__init__(self.detail)


def _person(user):
    return user.get_full_name() or user.get_username()


def _iso(at=None):
    """ISO-8601 string for a supplied datetime, or now. Callers that need a
    deterministic timestamp (the demo seed) pass `at`; live gates pass nothing."""
    return (at or timezone.now()).isoformat()


@dataclass(frozen=True)
class SupervisorOverride:
    """A supervisor authorizing an operator who isn't qualified to start/perform
    a step anyway. Serialized onto `StepExecution.training_authorization`; the
    competence gate trusts a snapshot that carries one.

    This is a frozen DTO (per the repo convention) precisely so the JSON shape
    lives in one place — it was previously hand-built in both `authorize_start`
    and the demo seed, and the two had already drifted (`missing` was a list of
    lists in one, a list of dicts in the other)."""
    worker_id: int
    worker_name: str
    authorized_by_id: int
    authorized_by_name: str
    reason: str
    at: str  # ISO-8601

    def to_dict(self):
        return {
            'worker': self.worker_id,
            'worker_name': self.worker_name,
            'authorized_by': self.authorized_by_id,
            'authorized_by_name': self.authorized_by_name,
            'reason': self.reason,
            'at': self.at,
        }


@dataclass(frozen=True)
class Reassignment:
    """A supervisor moving a step from one operator to another at start."""
    from_id: int
    from_name: str
    to_id: int
    to_name: str
    authorized_by_id: int
    authorized_by_name: str
    reason: str
    at: str  # ISO-8601

    def to_dict(self):
        return {
            'from': self.from_id,
            'from_name': self.from_name,
            'to': self.to_id,
            'to_name': self.to_name,
            'authorized_by': self.authorized_by_id,
            'authorized_by_name': self.authorized_by_name,
            'reason': self.reason,
            'at': self.at,
        }


def build_supervisor_override(*, worker, authorizer, reason, at=None) -> SupervisorOverride:
    return SupervisorOverride(
        worker_id=worker.id,
        worker_name=_person(worker),
        authorized_by_id=authorizer.id,
        authorized_by_name=_person(authorizer),
        reason=(reason or '').strip(),
        at=_iso(at),
    )


def build_reassignment(*, prior, operator, authorizer, reason, at=None) -> Reassignment:
    return Reassignment(
        from_id=prior.id,
        from_name=_person(prior),
        to_id=operator.id,
        to_name=_person(operator),
        authorized_by_id=authorizer.id,
        authorized_by_name=_person(authorizer),
        reason=(reason or '').strip(),
        at=_iso(at),
    )


def authorization_snapshot(result, *, override: SupervisorOverride | None = None,
                           reassignment: Reassignment | None = None) -> dict:
    """Assemble the `training_authorization` JSON from a competence result plus
    optional supervisor override / reassignment. Single source of truth for the
    snapshot shape — the start gate and the demo seed both build through here,
    so they cannot diverge."""
    snap = result.to_dict()
    if override is not None:
        snap['override'] = override.to_dict()
    if reassignment is not None:
        snap['reassignment'] = reassignment.to_dict()
    return snap


def override_summary(execution) -> dict | None:
    """The supervisor override recorded on a step execution's training snapshot, flat
    for display (who worked it, who authorized it, why, when, and the training that was
    missing), or None when the operator was qualified or the step never started."""
    snap = execution.training_authorization or {}
    override = snap.get('override')
    if not override:
        return None
    flag = override.get('flag') or {}
    return {
        'execution_id': str(execution.id),
        'visit_number': execution.visit_number or 1,
        # Flagged for QA review as given wrongly (the override itself stands).
        'flagged': bool(flag),
        'flag_reason': flag.get('reason') or '',
        'flagged_by_name': flag.get('by_name') or '',
        'flagged_at': flag.get('at'),
        'worker_name': override.get('worker_name') or '',
        'authorized_by_name': override.get('authorized_by_name') or '',
        'reason': override.get('reason') or '',
        'at': override.get('at'),
        'missing_training': [m.get('training', '') for m in snap.get('missing') or []
                             if isinstance(m, dict)],
    }


def flag_override(execution, user, reason: str):
    """An override that shouldn't have been given: flag it for QA review (user decision
    2026-10-26, Corrections #11). The override stays — the work happened under it — and
    the flag, with who raised it, why and when, rides on the same record, so the QA
    manager's overrides review shows it.

    Raises:
        ValueError: no reason, no override on this execution, or already flagged.
    """
    reason = (reason or '').strip()
    if not reason:
        raise ValueError("Say why the override is being flagged.")
    snap = dict(execution.training_authorization or {})
    override = dict(snap.get('override') or {})
    if not override:
        raise ValueError("No training override was given on this step.")
    if override.get('flag'):
        raise ValueError("This override is already flagged for QA review.")
    override['flag'] = {'by': user.id, 'by_name': _person(user), 'reason': reason, 'at': _iso()}
    snap['override'] = override
    execution.training_authorization = snap
    execution.save(update_fields=['training_authorization', 'updated_at'])
    return execution


def _aware(dt):
    """A stored timestamp as aware: `_iso` writes aware ones; an older naive one is UTC."""
    from datetime import timezone as dt_timezone
    return dt if timezone.is_aware(dt) else timezone.make_aware(dt, dt_timezone.utc)


def training_override_rows(executions, *, since=None, until=None, limit=500,
                           tz=None) -> list[dict]:
    """Supervisor training overrides across `executions` (already narrowed to what the
    reader may see), newest first, for review. `since`/`until` are ISO dates and bound
    the override's own time; the part's arrival at the step pre-filters (an override
    is given at start, which is never before arrival). The dates are the plant's days
    (`tz`, default the current tenant's): on the UTC day an evening override in New York
    was reported on the day after."""
    from datetime import date, datetime, time, timedelta
    from Tracker.services.core.clock import plant_tz
    tz = tz or plant_tz()
    qs = executions.filter(training_authorization__has_key='override')
    lo = date.fromisoformat(since) if since else None
    hi = date.fromisoformat(until) if until else None
    if hi:
        qs = qs.filter(entered_at__lt=timezone.make_aware(
            datetime.combine(hi + timedelta(days=1), time.min), tz))
    rows = []
    for ex in qs.select_related('part', 'part__work_order', 'step').order_by('-entered_at')[:limit * 2]:
        summary = override_summary(ex)
        if summary is None:
            continue
        at = summary['at']
        day = timezone.localtime(_aware(datetime.fromisoformat(at)), tz).date() if at else None
        if day and ((lo and day < lo) or (hi and day > hi)):
            continue
        wo = ex.part.work_order if ex.part_id else None
        rows.append({
            'execution_id': ex.id,
            'part_id': ex.part_id,
            'part_erp_id': ex.part.ERP_id if ex.part_id else '',
            'work_order_erp_id': wo.ERP_id if wo else None,
            'step_name': ex.step.name if ex.step_id else '',
            **summary,
        })
    rows.sort(key=lambda r: r['at'] or '', reverse=True)
    return rows[:limit]


def authorize_start(operator, step, process, *, authorizer=None, reason=None,
                    equipment_type=None):
    """Competence rule for starting a step — on its machine, when `equipment_type` (the
    start machine's type) carries training of its own.

    Returns the authorization snapshot (dict for
    `StepExecution.training_authorization`), or raises `NotQualified` /
    `OverrideReasonRequired`. When the operator isn't qualified, a valid
    `authorizer` (verified upstream) plus a `reason` records a supervisor
    override on the snapshot.
    """
    from Tracker.services.training import check_training_authorization

    result = check_training_authorization(operator, step, process=process,
                                          equipment_type=equipment_type)
    if result.authorized:
        return authorization_snapshot(result)

    if authorizer is None:
        raise NotQualified(missing=result.to_dict()['missing'])
    if not (reason or '').strip():
        raise OverrideReasonRequired(missing=result.to_dict()['missing'])

    override = build_supervisor_override(worker=operator, authorizer=authorizer, reason=reason)
    return authorization_snapshot(result, override=override)


def check_revisit_rule(part, step, operator, *, visit_number, authorizer=None,
                       reason=None) -> dict | None:
    """Enforce the step's revisit rule on a repeat visit (user decisions 2026-11-04).

    A per-step option, never a requirement: ANY (the default) constrains nothing, and a
    first visit is never constrained. DIFFERENT refuses whoever worked an earlier visit
    of this step on this part; ROLE refuses anyone without the step's revisit role.

    A refusal raises `RevisitRefused` — unless a supervisor (`authorizer`, verified
    upstream) authorizes past it with a `reason`, as the training gate allows; that
    returns the override for the execution's snapshot (`revisit_override`, kept apart
    from the training `override` so the training-override report doesn't count it).
    Returns None when nothing was refused."""
    if part is None or visit_number <= 1:
        return None
    rule = (getattr(step, 'revisit_assignment', None) or 'ANY').upper()
    refusal = None
    if rule == 'DIFFERENT':
        from Tracker.models import StepExecution
        before = StepExecution.objects.filter(  # tenant-safe: scoped by the part FK
            part=part, step=step, visit_number__lt=visit_number, archived=False)  # a deleted visit wasn't worked
        worked = (set(before.values_list('completed_by_id', flat=True))
                  | set(before.values_list('assigned_to_id', flat=True))) - {None}
        if operator.pk in worked:
            refusal = (f"This is visit {visit_number} to {step.name}, and the step wants a "
                       "different operator from whoever worked it before.")
    elif rule == 'ROLE':
        role = getattr(step, 'revisit_role', None)
        # Fails closed: a rule whose role is gone (deleted, or never set) lets nobody
        # through on their own — a supervisor authorises, or an engineer fixes the rule.
        if role is None:
            refusal = (f"This is visit {visit_number} to {step.name}, and its repeat-visit "
                       "rule names a role that no longer exists.")
        elif not operator.user_roles.filter(group=role).exists():  # the group itself, not its name
            refusal = (f"This is visit {visit_number} to {step.name}, and a repeat visit "
                       f"needs the {role.name} role.")
    if refusal is None:
        return None
    if authorizer is None:
        raise RevisitRefused(refusal)
    if not (reason or '').strip():
        raise OverrideReasonRequired(detail="A reason is required to authorize past the repeat-visit rule.")
    return {'rule': rule, 'refused': refusal,
            **build_supervisor_override(worker=operator, authorizer=authorizer, reason=reason).to_dict()}


def assert_startable(part, work_order) -> None:
    """The start refusals nobody on the floor can override (`gates.floor_blockers`),
    for callers that only need the floor. Start paths call `gates.decide_start`.

    Raises:
        gates.StartRefused (a ValidationError): naming every refusal.
    """
    from Tracker.services.mes.gates import StartContext, StartRefused, floor_blockers
    refused = floor_blockers(StartContext(part=part, step=None, work_order=work_order, operator=None))
    if refused:
        raise StartRefused(refused)


REASSIGNABLE_STATUSES = ('PENDING', 'CLAIMED', 'IN_PROGRESS')


def carry_to_load(execution, *, to, snapshot, authorizer=None, reason=None) -> int:
    """A visit that changes hands while its part is in an open load at the step takes
    the load's other open visits with it: the load is one piece of work, and the
    operator never moves through its parts one by one (walk 2026-11-03 — a take-over
    at Start Work moved one visit of four, and the load stayed with its old holder).

    Each carried visit records the same hand-off (`snapshot`, with its own previous
    holder and snapshot, and which visit it was carried with). Its status is left as
    it was. Returns how many were carried.
    """
    from Tracker.models import BatchExecution, StepExecution

    if not execution.part_id:
        return 0
    load = (BatchExecution.objects
            .filter(step_id=execution.step_id, parts=execution.part_id,
                    completed_at__isnull=True, archived=False)
            .first())
    if load is None:
        return 0
    others = (StepExecution.objects.open()  # tenant-safe: FK-correlated to a scoped load's parts
              .filter(step_id=execution.step_id, part__in=load.parts.all(),
                      status__in=REASSIGNABLE_STATUSES)
              .exclude(pk=execution.pk).exclude(assigned_to=to)
              .select_related('assigned_to'))
    # Each carried visit passes the competence gates for its own part as the new holder
    # (a repeat visit there may refuse them) — all checked before any is moved, so a
    # refusal moves nothing. The override given for the visit itself covers the load.
    from Tracker.services.mes.gates import competence_gates, context_for_execution
    others = list(others)
    gated = {}
    for v in others:
        own = competence_gates(context_for_execution(v, to), authorizer=authorizer, reason=reason)
        gated[v.pk] = own.snapshot.get('revisit_override')
    carried = 0
    for v in others:
        snap = {k: val for k, val in snapshot.items() if k not in ('previous', 'revisit_override')}
        if gated[v.pk]:
            snap['revisit_override'] = gated[v.pk]
        hand = dict(snap.get('reassignment') or {})
        hand.update({'from': v.assigned_to_id,
                     'from_name': _person(v.assigned_to) if v.assigned_to else ''})
        snap['reassignment'] = hand
        snap['carried_with'] = str(execution.id)
        if v.training_authorization:
            snap['previous'] = v.training_authorization
        v.assigned_to = to
        v.training_authorization = snap
        v.save(update_fields=['assigned_to', 'training_authorization', 'updated_at'])
        carried += 1
    return carried


def reassign_execution(execution, *, by, to, reason):
    """A supervisor taking over a step in progress (`to` is themselves) or handing it
    to a named operator (user decision 2026-11-03). Holding `reassign_stepexecution` is
    checked by the caller; no second person signs, because the supervisor is the one
    signed in.

    The step keeps its status and its draft: the new holder continues where it was
    left. The training gate still applies to whoever ends up holding it — the
    advancement gate trusts this snapshot, so carrying the previous holder's forward
    would let unqualified work through. When `to` isn't qualified, a supervisor handing
    it on authorizes the training override themselves (recorded, with the reason); a
    supervisor can't authorize their own, so an untrained supervisor can't take a step
    over — a second person does that, through Start Work's supervisor override.

    The record carries the hand-off (from, to, by, why, when) and the snapshot it
    replaced, under `previous`.

    Raises:
        ValidationError: no reason, the step isn't open, or it's already `to`'s.
        NotQualified: `to` isn't trained for the step and `by` can't authorize it
            (taking over themselves, or not holding the override).
    """
    from django.core.exceptions import ValidationError

    reason = (reason or '').strip()
    if not reason:
        raise ValidationError("Say why the step is changing hands.")
    if execution.status not in REASSIGNABLE_STATUSES or execution.exited_at is not None:
        raise ValidationError("Only a step still in progress can change hands.")
    # Only to someone who does floor work here: a customer-portal account or a
    # read-only role was offered nothing in the list but taken by the API (batch 61, 17).
    from Tracker.services.mes.in_flight import takes_floor_work
    if not takes_floor_work(to, execution.tenant):
        raise ValidationError(f"{_person(to)} doesn't record shop-floor work here; "
                              f"pick someone who does.")
    # Already theirs: nothing to move — unless the part is in an open load whose other
    # visits aren't, which is taking over the load (carried below).
    already = execution.assigned_to_id == to.id
    if already and not _load_has_others(execution, to):
        raise ValidationError(f"This step is already {_person(to)}'s.")

    # An override at hand-off only for a visit already started: an unstarted one is
    # judged again when its new holder starts it (without the supervisor), so the
    # override would list on the review and apply to nothing — Start Work's supervisor
    # override is the way for that.
    may_authorize = (by.id != to.id and execution.status == 'IN_PROGRESS'
                     and by.has_tenant_perm('override_training_gate', execution.tenant))
    # The new holder passes the step's competence gates as a start would — its
    # repeat-visit rule and its training, each where the step carries the gate
    # (gates.competence_gates): a hand-off skipped the revisit rule, and enforced
    # training on a step whose gate is off.
    from Tracker.services.mes.gates import competence_gates, context_for_execution
    snapshot = competence_gates(context_for_execution(execution, to),
                                authorizer=by if may_authorize else None, reason=reason).snapshot
    prior = execution.assigned_to
    if prior is not None:
        snapshot['reassignment'] = build_reassignment(
            prior=prior, operator=to, authorizer=by, reason=reason).to_dict()
    else:
        snapshot['reassignment'] = {
            'from': None, 'from_name': '', 'to': to.id, 'to_name': _person(to),
            'authorized_by': by.id, 'authorized_by_name': _person(by),
            'reason': reason, 'at': _iso(),
        }
    if execution.training_authorization:
        snapshot['previous'] = execution.training_authorization

    # All or nothing: a load member's refusal in carry_to_load undoes the primary visit's
    # hand-off too — a caller that answers the refusal (a 400) would otherwise commit
    # half a hand-off.
    from django.db import transaction
    with transaction.atomic():
        if not already:
            execution.assigned_to = to
            execution.training_authorization = snapshot
            execution.save(update_fields=['assigned_to', 'training_authorization', 'updated_at'])
        carry_to_load(execution, to=to, snapshot=snapshot,
                      authorizer=by if may_authorize else None, reason=reason)
    return execution


def _load_has_others(execution, to) -> bool:
    """Is the visit's part in an open load at the step with visits `to` doesn't hold?"""
    from Tracker.models import BatchExecution, StepExecution
    if not execution.part_id:
        return False
    load = (BatchExecution.objects
            .filter(step_id=execution.step_id, parts=execution.part_id,
                    completed_at__isnull=True, archived=False).first())
    return bool(load) and (StepExecution.objects.open()  # tenant-safe: FK-correlated to a scoped load's parts
                           .filter(step_id=execution.step_id, part__in=load.parts.all(),
                                   status__in=REASSIGNABLE_STATUSES)
                           .exclude(assigned_to=to).exists())


def start_execution(execution, operator, *, authorizer=None, reason=None, machine=None):
    """Apply the waiting -> in-process transition to an existing execution.

    The gates are `gates.decide_start` (floor, revisit rule, reassignment if the row
    is another operator's, competence); the outcome is kept on the snapshot and in
    the decision log. Raises `StartRefused` / `StartGateError` subclasses; the row is
    untouched on any raise (all checks precede the save).

    `machine`: the production machine the operator chose at Start Work (one the step
    runs on). Without it, the one planned now. The gates judge that machine, and it is
    recorded on the visit as its PRODUCTION machine (gate review 2026-11-11).
    """
    from dataclasses import replace
    from Tracker.services.mes.gates import (
        StartRefused, assert_machine_eligible, context_for_execution, decide_start,
        record_machine, record_start, resume_blockers, start_machine,
    )
    if machine is not None and execution.step_id is not None:
        assert_machine_eligible(execution.step, machine)
    # A visit that has ended (completed, rolled back, exited) isn't started again: a
    # stale screen would otherwise reopen it as an orphan that takes captures.
    if execution.exited_at is not None or execution.status in ('COMPLETED', 'ROLLED_BACK', 'SKIPPED'):
        from django.core.exceptions import ValidationError
        raise ValidationError("This visit has ended — work the part's current step instead.")
    ctx = replace(context_for_execution(execution, operator), machine=machine)
    # Resuming your own visit (Start Work on a part you already started) isn't a new
    # start: re-running the gates replaced the start record, dropping the supervisor
    # override / reassignment / revisit override given at the real start — it fell off
    # the Training Overrides review, and an operator started under an override was
    # "not qualified" again (hunt 2026-11-05). Only the holds stop resumed work; the
    # start-only gates were decided at the start (user rulings 2026-11-11).
    if execution.status == 'IN_PROGRESS' and execution.assigned_to_id == operator.id:
        refused = resume_blockers(ctx)
        if refused:
            raise StartRefused(refused)
        return execution

    from Tracker.services.mes import start_refusals
    try:
        decision = decide_start(ctx, authorizer=authorizer, reason=reason)
    except (StartRefused, StartGateError) as exc:
        start_refusals.record(exc, part=execution.part, step=execution.step)  # for planning (item 11)
        raise
    reassigned = 'reassignment' in decision.snapshot
    # The machine it starts on, judged above: resolved before the row says it's running.
    on = (start_machine(execution.step, ctx.part, execution, machine)
          if execution.step_id is not None and ctx.part is not None else None)

    execution.assigned_to = operator
    execution.status = 'IN_PROGRESS'
    execution.training_authorization = decision.snapshot
    for name, value in start_refusals.clear_fields().items():
        setattr(execution, name, value)   # it started: no refusal stands
    execution.save()
    record_machine(execution, on)
    record_start(execution, decision, by=operator)
    # Taking over a part in an open load takes the load: its other visits come too.
    if reassigned:
        carry_to_load(execution, to=operator, snapshot=decision.snapshot,
                      authorizer=authorizer, reason=reason)
    # Work has actually begun, so the work order is no longer merely pending. No-op
    # once it is past PENDING. Distinct from release, which authorizes it (release.py).
    from Tracker.services.mes.work_order import mark_started
    mark_started(execution.subject_work_order)
    # The first step started on a RECEIVED core begins its teardown. No-op otherwise.
    if execution.part_id:
        from Tracker.services.reman.core_steps import on_step_started
        on_step_started(execution.part, operator)
        mark_part_started(execution.part)
    return execution


def mark_part_started(part) -> None:
    """A unit's work has begun: Pending becomes In Progress, as an advance makes it.

    Left Pending through its whole first step, a started unit read as unstarted — to a
    hold's record, a correction, a quantity split, a shortened order (walk 2026-11-30).
    Only from Pending; any other status is the part's own. Saved, so the audit log
    records it. Called by every start: start_execution, and the Start Work that opens
    a part's first visit (StepExecutionViewSet.perform_create)."""
    from Tracker.models import PartsStatus
    part.refresh_from_db(fields=['part_status'])
    if part.part_status == PartsStatus.PENDING:
        part.part_status = PartsStatus.IN_PROGRESS
        part.save(update_fields=['part_status', 'updated_at'])
