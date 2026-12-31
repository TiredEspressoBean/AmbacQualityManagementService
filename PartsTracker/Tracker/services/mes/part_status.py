"""Changing a part's status by hand: only through a dedicated action, each with its reason
recorded (user rulings 2026-11-30).

A part's status is the floor's record of where the unit stands, and most of it is set by
events: a FAIL quarantines it, shipping ships it, a decision scraps or releases it, the
advancement engine moves it on. A free status field let any operator take a unit past
all of that — and one case was a real escape: a unit set "ready for next step" by hand
rode its lot's move past its own gates. So the field is read-only, and what's left to do
by hand is an action of its own:

- **Scrap** (`scrap_parts`) — a reason, recorded; QA-level (change_ncr). An open
  disposition decides instead.
- **Hold / release** (`hold_parts` / `release_parts`) — a reason both ways. Anyone who
  works parts may stop one; releasing is a lead's (clear_workorder_hold). Release returns
  the unit to the status it had before the hold.
- **Correct status** (`correct_status`) — a lead's correction of a wrong record
  (correct_part_status): only between the ordinary in-work and stock statuses, or to
  CANCELLED for a unit that shouldn't exist. Never to or from a status an event sets.

Each change is a RecordEdit on the part (field `part_status`, old -> new, the reason), so
the part's history says who changed it and why.
"""
from __future__ import annotations

from django.db import transaction

from Tracker.models import PartsStatus
from Tracker.models import part_status_meaning as status_meaning

S = PartsStatus

# What a migration may load (user ruling 2026-11-30: go-live is current state only).
IMPORTABLE_STATUSES = frozenset({S.PENDING, S.IN_PROGRESS, S.IN_STOCK, S.AWAITING_PICKUP})

# What a correction may move a unit between; CANCELLED may also be set (a unit that
# shouldn't exist), never left.
CORRECTABLE_STATUSES = IMPORTABLE_STATUSES

# Set (and left) only by their own events.
_SET_BY = {
    S.SHIPPED: "shipping",
    S.QUARANTINED: "a failed inspection or an NCR",
    S.SCRAPPED: "Scrap, or a disposition decision",
    S.COMPLETED: "finishing the last step",
    S.REWORK_NEEDED: "Send to rework",
    S.REWORK_IN_PROGRESS: "Send to rework",
    S.ON_HOLD: "Hold and Release",
    S.READY_FOR_NEXT_STEP: "the step's own completion (its gates)",
    S.AWAITING_QA: "an outside-process return",
    S.AT_OUTSIDE_PROCESS: "sending it to an outside process",
    S.CORE_BANKED: "the reman core bank",
    S.RMA_CLOSED: "a customer return",
    S.CANCELLED: "cancelling it",
}


def set_by_its_own_action(status) -> str:
    label = S(status).label if status in S.values else status
    how = _SET_BY.get(status)
    return f"{label} is set by its own action ({how}), not by hand." if how else \
        f"{label} is set by its own action, not by hand."


class StatusChangeRefused(ValueError):
    pass


def _record(part, old, new, reason, user) -> None:
    from Tracker.services.core.reasoned_edit import record
    record(part, {'part_status': (old, new)}, reason, user)


def _reason(reason) -> str:
    reason = (reason or '').strip()
    if not reason:
        raise StatusChangeRefused("Say why.")
    return reason


def _each(tenant_id, part_ids, fn):
    """Run `fn(part)` per part in its own savepoint; per-part refusals are results."""
    from Tracker.services.mes.parts import BulkResult, _load_parts_scoped
    results = []
    with transaction.atomic():
        parts = _load_parts_scoped(tenant_id, part_ids, lock=True)
        for pid in part_ids:
            part = parts.get(str(pid))
            if part is None:
                results.append(BulkResult(id=pid, ok=False, error="Part not found"))
                continue
            sid = transaction.savepoint()
            try:
                fn(part)
                transaction.savepoint_commit(sid)
                results.append(BulkResult(id=pid, ok=True))
            except Exception as exc:  # noqa: BLE001 - per-part refusals are reported, not raised
                transaction.savepoint_rollback(sid)
                results.append(BulkResult(id=pid, ok=False, error=str(exc)))
    return results


# Statuses that take a unit out of work: its open visit ends with it, or the traveler
# reads the step "In Progress" for good. Nothing else ends a visit — a release back to
# rework, say, keeps the rework visit it was on (review 2026-11-30). One rule for the
# status actions and the import (`ends_visit`).
LEAVES_WORK = status_meaning.ENDS_A_VISIT


def ends_visit(new_status) -> bool:
    return new_status in LEAVES_WORK


# A unit leaves the work: scrapped or cancelled. One service for every path that does
# it (`end_unit`), so each gets all of what it means.
UNIT_ENDS = status_meaning.DISCARDED


def end_unit(part, new_status, *, user=None, reason: str = "", by_disposition=None,
             record: bool = True, reoffer: bool = True) -> None:
    """Take a unit out of the work — SCRAPPED or CANCELLED — the one way every path does
    it (a hand scrap or cancel, a disposition's scrap or return, short-close, a smaller
    work order, a split's scrap). In the caller's transaction:

    1. Refused while a disposition is open on it, unless that disposition is the caller
       (`by_disposition`): the decision is QA's, and a short-close scrap left one open
       with the unit scrapped (shop-floor hunt 2026-12-08, M).
    2. Its open visit ends — left open, the traveler read the step In Progress for good
       (short-close and a smaller order left it open).
    3. Its lot is offered the move it was waiting on: lot-mates staged for it, or a
       lock-step lot it was the last one holding.
    4. Its work order completes if this was its last live unit (a smaller order never
       checked).

    `record` writes the change and its reason on the part (a disposition is its own
    record). `reoffer=False` for a caller ending the whole order (short-close), whose
    other units it disposes of itself."""
    from Tracker.services.mes.parts import status_set_refusal
    if new_status not in UNIT_ENDS:
        raise ValueError(f"{new_status} doesn't take a unit out of the work.")
    if by_disposition is None:
        refusal = status_set_refusal(part, new_status)
        if refusal:
            raise StatusChangeRefused(refusal)
    old, step_id = part.part_status, part.step_id
    part.part_status = new_status
    part.save(update_fields=['part_status', 'updated_at'])
    if record and user is not None:   # a record names who; a system change has no one
        _record(part, old, new_status, reason, user)
    after_status_change(part, old, new_status, user, step_id=step_id, reoffer=reoffer)


def after_status_change(part, old, new, user, *, step_id=None, reoffer: bool = True) -> None:
    """Everything entering `new` implies, read off part_status_meaning — the one function
    every part-status writer calls after it saves (pattern search 12/17; it absorbs shop
    floor round 4, 1's leave_cohort):

    - leaving the live cohort (TERMINAL, or out of the work: LEAVES_WORK) ends the open
      visit (and expires an override pending on it);
    - an ENDED status runs the order completion cascade (which follows a customer
      return); any other follows the return (customer_return.follow);
    - leaving the cohort, or staging READY_FOR_NEXT_STEP, offers the lot the move it was
      waiting on.

    `step_id`: the step the unit was at, read before the write (default: where it is).
    `reoffer=False` is a deliberate opt-out — a caller ending the whole order (short-close,
    cancel) disposes of the other units itself."""
    from Tracker.services.mes.parts import _cascade_work_order_completion, end_open_executions
    if step_id is None:
        step_id = part.step_id
    left = new in status_meaning.TERMINAL or ends_visit(new)
    if left:
        end_open_executions(part)
    if new in status_meaning.ENDED:
        _cascade_work_order_completion(part)   # follows a customer return too
    else:
        from Tracker.services.qms.customer_return import follow
        follow(part)
    if reoffer and (left or (new == S.READY_FOR_NEXT_STEP and old != new)):
        _reoffer_lot(part, step_id, user)


def _reoffer_lot(part, step_id, user) -> None:
    """The lot `part` has just left, offered the move it was waiting on."""
    wo = part.work_order
    if wo is None or step_id is None:
        return
    wo.refresh_from_db(fields=['workorder_status'])
    if not wo.is_working:
        return
    from Tracker.services.mes.advancement import try_advance_lot
    from Tracker.services.mes.work_order import move_staged_lots_on
    try:
        # Its own savepoint: moving the rest on mustn't undo the unit leaving.
        with transaction.atomic():
            move_staged_lots_on(wo, user)
            try_advance_lot(work_order_id=str(wo.id), step_id=str(step_id),
                            tenant_id=str(part.tenant_id), operator=user)
    except Exception:  # noqa: BLE001 - the unit has left; the lot waits for the next event
        import logging
        logging.getLogger(__name__).exception("Re-offering %s's lot after it left failed", part.pk)


def _write(part, new, reason, user) -> None:
    if new in UNIT_ENDS:
        end_unit(part, new, user=user, reason=reason)
        return
    old, step_id = part.part_status, part.step_id
    part.part_status = new
    part.save(update_fields=['part_status', 'updated_at'])
    _record(part, old, new, reason, user)
    after_status_change(part, old, new, user, step_id=step_id)


# Gone already: nothing left to scrap. A unit on the shelf or awaiting pickup can still
# be damaged, so those scrap like any other (review 2026-11-30).
# A part fitted into another unit is scrapped by removing it from that unit first.
_NOT_SCRAPPABLE = status_meaning.NOT_SCRAPPABLE


def scrap_part(part, *, reason: str, user, core_scrap: dict | None = None) -> None:
    """Scrap one part, its reason recorded. Refused while a disposition is open (its
    decision scraps it) and for a part that's already gone. A core takes `core_scrap`
    ({'category', 'destruction'}) as its own Scrap does (scrap_if_core)."""
    from Tracker.services.mes.parts import status_set_refusal
    from Tracker.services.reman.core_part import scrap_if_core
    reason = _reason(reason)
    if part.part_status in _NOT_SCRAPPABLE:
        raise StatusChangeRefused(f"{part.ERP_id} is {part.get_part_status_display()}; "
                                  f"there's nothing to scrap.")
    refusal = status_set_refusal(part, S.SCRAPPED)
    if refusal:
        raise StatusChangeRefused(refusal)
    old = part.part_status
    if scrap_if_core(part, reason=reason, user=user, core_scrap=core_scrap):  # a core scraps through its stage
        part.refresh_from_db(fields=['part_status'])
        _record(part, old, part.part_status, reason, user)
        return
    _write(part, S.SCRAPPED, reason, user)


def scrap_parts(tenant_id, part_ids, *, reason: str, user, core_scrap: dict | None = None):
    _reason(reason)
    return _each(tenant_id, part_ids,
                 lambda p: scrap_part(p, reason=reason, user=user, core_scrap=core_scrap))


# The table's: INSTALLED and DISMANTLED were missing from the hand-kept copy.
_NOT_HOLDABLE = status_meaning.NOT_HOLDABLE


# --- quarantine: held for a quality decision ------------------------------------------------
#
# One way in and one way back (quality hunt 2026-12-09, A). A unit quarantined from stock
# or awaiting pickup was released by use as is / not a nonconformance as IN_PROGRESS — at
# its last step with no visit open — and dropped out of stock and shipping.

def quarantine(part, *, save: bool = True) -> list[str]:
    """Hold `part` for a quality decision, keeping the status it had for the decision
    that lets it carry on. Already quarantined: the status it had then stands (a second
    finding, or an unscrap back to held). Returns the fields changed; `save=False` leaves
    saving to a caller writing other fields too."""
    if part.part_status == S.QUARANTINED:
        return []
    fields = ['part_status']
    if part.part_status not in status_meaning.DISCARDED:
        part.status_before_quarantine = part.part_status
        fields.append('status_before_quarantine')
    old = part.part_status
    part.part_status = S.QUARANTINED
    if save:
        part.save(update_fields=fields)
        after_status_change(part, old, S.QUARANTINED, None)
    return fields


def released_status(part) -> str:
    """What a quarantined `part` goes back to when a decision lets it carry on: the status
    it had, finished ones included. Unknown (held before it was kept): IN_PROGRESS.

    Held on its way into rework (REWORK_NEEDED / REWORK_IN_PROGRESS — escalated to MRB
    past the Rework step's cap, say): a decision that lets it carry on (use as is, not a
    nonconformance) ends that rework, so it carries on IN_PROGRESS. It went on down the
    pass edge still "rework needed" (quality hunt 1 round 2, M3). An undone rework
    decision is caught before this (part_decisions.part_decision: rework governs)."""
    prior = part.status_before_quarantine
    if prior in _IN_TRANSIT_REWORK:
        return S.IN_PROGRESS
    if prior and prior in S.values and prior != S.QUARANTINED:
        return prior
    return S.IN_PROGRESS


# A unit on its way into, or through, a rework loop.
_IN_TRANSIT_REWORK = status_meaning.IN_REWORK


def _refuse_core(part) -> None:
    """A core's status follows its reman stage (its ON_HOLD is the stage's: waiting on
    the release call or the customer), so a person's hold can't be put on or taken off."""
    from Tracker.services.reman.core_steps import core_of
    core = core_of(part)
    if core is not None:
        raise StatusChangeRefused(f"{core.core_number} is a reman core; its status follows "
                                  f"its stage.")


def hold_part(part, *, reason: str, user) -> None:
    """Stop a unit where it stands. Its open visit stays open: work already done can be
    completed (the part stays held); nothing moves it on until Release."""
    from Tracker.services.mes.parts import status_set_refusal
    reason = _reason(reason)
    _refuse_core(part)
    if part.part_status in _NOT_HOLDABLE:
        raise StatusChangeRefused(f"{part.ERP_id} is {part.get_part_status_display()} and "
                                  f"can't be put on hold.")
    # An open disposition decides what happens to the unit; no hand change crosses it.
    refusal = status_set_refusal(part, S.ON_HOLD)
    if refusal:
        raise StatusChangeRefused(refusal)
    _write(part, S.ON_HOLD, reason, user)


def hold_parts(tenant_id, part_ids, *, reason: str, user):
    _reason(reason)
    return _each(tenant_id, part_ids, lambda p: hold_part(p, reason=reason, user=user))


def held_spans(part_ids, cap) -> dict:
    """{part_id: [(start, end), ...]} — when each unit was held (UNDER_A_HOLD), read from
    the records that mark it: a quarantine from its disposition opening to its decision
    (or its close), a person's hold from the Hold to the Release (their RecordEdits). An
    open one runs to `cap`. The one reading labour and measured times cut by (10/29:
    direct labour excludes hold time)."""
    from collections import defaultdict
    from django.contrib.contenttypes.models import ContentType
    from Tracker.models import Parts, QuarantineDisposition, RecordEdit
    out = defaultdict(list)
    part_ids = [p for p in part_ids if p]
    if not part_ids:
        return out
    for d in (QuarantineDisposition.objects.filter(  # tenant-safe: keyed to in-tenant parts
                  part_id__in=part_ids, archived=False)
              .values('part_id', 'created_at', 'decision_authorized_at', 'resolution_completed_at')):
        out[d['part_id']].append((d['created_at'],
                                  d['decision_authorized_at'] or d['resolution_completed_at'] or cap))
    ct = ContentType.objects.get_for_model(Parts)
    since = {}
    for e in (RecordEdit.objects.filter(  # tenant-safe: keyed to in-tenant parts
                  content_type=ct, object_id__in=part_ids, field_name='part_status')
              .order_by('edited_at').values('object_id', 'old_value', 'new_value', 'edited_at')):
        pid = e['object_id']
        if e['new_value'] == S.ON_HOLD:
            since.setdefault(pid, e['edited_at'])
        elif e['old_value'] == S.ON_HOLD and pid in since:
            out[pid].append((since.pop(pid), e['edited_at']))
    for pid, start in since.items():
        out[pid].append((start, cap))
    return out


def hold_record(part):
    """The Hold that put `part` where it is: the latest part_status RecordEdit, when it is
    a hold and the audit log shows no status change since. None otherwise — an older
    hold's prior status would be restored stale (review 2026-11-30)."""
    from auditlog.models import LogEntry
    from django.contrib.contenttypes.models import ContentType
    from Tracker.models import RecordEdit
    ct = ContentType.objects.get_for_model(type(part))
    edit = (RecordEdit.objects  # tenant-safe: keyed to an in-tenant part
            .filter(content_type=ct, object_id=part.id, field_name='part_status')
            .order_by('-edited_at').first())
    if edit is None or edit.new_value != S.ON_HOLD:
        return None
    changed_since = (LogEntry.objects
                     .filter(content_type=ct, object_pk=str(part.pk),
                             timestamp__gt=edit.edited_at, changes__has_key='part_status')
                     .exists())
    return None if changed_since else edit


def finished_visit_here(part):
    """The visit `part` finished at the step it stands at, still to be carried on from,
    or None — the one answer to "did this unit finish its work here?" that Release, the
    lot engine and its split path read (shop floor round 4, 7). It counts only when:
    nothing is open; it is the unit's newest visit; it is at the unit's current step (by
    step identity: a process change may re-point a held unit to its step's new version;
    review 2026-11-30); and the unit hasn't moved since it finished. Unbounded, a
    rework-split unit advanced off its rework step on the visit it finished at its old
    step, gates skipped."""
    from Tracker.models import StepExecution, StepTransitionLog
    if part.step_id is None or StepExecution.get_current_execution(part) is not None:
        return None
    newest = (StepExecution.objects  # tenant-safe: keyed to an in-tenant part
              .filter(part=part, archived=False).select_related('step')
              .order_by('-entered_at').first())
    if newest is None or newest.status != 'COMPLETED' or newest.exited_at is None:
        return None
    here = part.step
    if newest.step_id != here.pk and (newest.step.identity_id is None
                                      or newest.step.identity_id != here.identity_id):
        return None
    moved = (StepTransitionLog.objects  # tenant-safe: keyed to an in-tenant part
             .filter(part=part, timestamp__gt=newest.exited_at).exists())
    return None if moved else newest


def _visit_finished_while_held(part, hold):
    """The visit completed after the hold, with nothing open since: the work is done and
    Release should carry the part on from it (finished_visit_here, the one rule — not
    only against this hold: a unit re-held and released again still re-offers)."""
    return finished_visit_here(part)


def released_finished_visit(part):
    """For the lot engine: the visit a released part finished while it was held, or None.
    Such a part has done its work at the step and has no open visit; on a lock-step step
    it moves with its lot, from that visit, when the lot clears (finished_visit_here)."""
    from django.contrib.contenttypes.models import ContentType
    from Tracker.models import RecordEdit
    last = (RecordEdit.objects  # tenant-safe: keyed to an in-tenant part
            .filter(content_type=ContentType.objects.get_for_model(type(part)),
                    object_id=part.id, field_name='part_status')
            .order_by('-edited_at').first())
    if last is None or last.old_value != S.ON_HOLD:
        return None
    return finished_visit_here(part)


def release_part(part, *, reason: str, user) -> None:
    """Take the hold off. The part gets back the status it had; if its visit was finished
    while it was held, it goes on exactly as that completion would have taken it — the
    next step, READY at a batch step, its end at the last — and its lot is offered the
    move it was waiting on (user ruling 2026-11-30)."""
    from Tracker.services.mes.parts import advance_part_step, status_set_refusal
    reason = _reason(reason)
    _refuse_core(part)
    if part.part_status != S.ON_HOLD:
        raise StatusChangeRefused(f"{part.ERP_id} isn't on hold.")
    hold = hold_record(part)
    if hold is None:
        raise StatusChangeRefused(
            "There's no hold on record to release; a lead can correct its status.")
    prior = hold.old_value
    if prior not in S.values or prior in _NOT_HOLDABLE:
        prior = S.IN_PROGRESS
    refusal = status_set_refusal(part, prior)
    if refusal:
        raise StatusChangeRefused(refusal)
    finished = _visit_finished_while_held(part, hold)
    from Tracker.services.mes.advancement import movement_frozen, moves_with_its_lot, try_advance_lot
    # Release carries a finished unit on, as its completion would have — and a completion
    # doesn't move anything on an order that's on hold. Refused until the order's hold
    # clears: it moved the unit on regardless (shop-floor hunt 2026-12-08, O).
    frozen = movement_frozen(part.work_order) if finished is not None else None
    if frozen:
        raise StatusChangeRefused(f"{frozen} — clear the order's hold first; "
                                  f"{part.ERP_id} moves on with it then.")
    _write(part, prior, reason, user)
    wo, step_id = part.work_order, part.step_id
    if wo is None or step_id is None:
        return
    if finished is not None and not moves_with_its_lot(part):
        # On its own (a per-part step, a split part): on from the finished visit now.
        advance_part_step(part, operator=user, decision_result=finished.decision_result or None,
                          skip_gate_check=True, _resume_after_hold=True)
    elif prior == S.READY_FOR_NEXT_STEP:
        # Held after it was staged: the lot it was holding may be ready to go.
        from Tracker.services.mes.work_order import move_staged_lots_on
        move_staged_lots_on(wo, user)
    elif finished is None:
        # Its visit is still open: it's back to work where it stands, and nothing moves
        # until someone completes it — Release completes nothing.
        return
    # Its finished work is what its lot was waiting on. A lock-step lot moves only when
    # every member clears: the engine counts this part's finished visit as done and moves
    # it with the rest (review 2026-11-30: moving it alone left a lot-mate with work
    # still open behind).
    try_advance_lot(work_order_id=str(wo.id), step_id=str(step_id),
                    tenant_id=str(part.tenant_id), operator=user)


def release_parts(tenant_id, part_ids, *, reason: str, user):
    _reason(reason)
    return _each(tenant_id, part_ids, lambda p: release_part(p, reason=reason, user=user))


def correct_status_refusal(part, new_status) -> str | None:
    """Why a lead may not correct `part`'s status to `new_status`, or None."""
    from Tracker.services.mes.parts import status_set_refusal
    if new_status not in S.values:
        return f"'{new_status}' isn't a part status."
    if part.part_status == S.CANCELLED:
        return "A cancelled part stays cancelled."
    # An ON_HOLD with no hold on record can't be released (it has nothing to restore):
    # that is a wrong record, which is what a correction is for.
    from Tracker.services.mes.parts import is_held_by_hand
    stranded_hold = is_held_by_hand(part) and hold_record(part) is None
    if part.part_status not in CORRECTABLE_STATUSES and not stranded_hold:
        return set_by_its_own_action(part.part_status) + " Correct it through that action."
    if new_status not in CORRECTABLE_STATUSES and new_status != S.CANCELLED:
        return set_by_its_own_action(new_status)
    return (in_progress_refusal(part, new_status) or pending_refusal(part, new_status)
            or status_set_refusal(part, new_status))


def pending_refusal(part, new_status) -> str | None:
    """Back to Pending once its step has started would leave a started visit under a
    unit that says nothing has begun; closing it would make the next start a visit too
    many. A started step is finished, or rolled back (review 2026-11-30)."""
    if new_status != S.PENDING or part is None or part.part_status == S.PENDING:
        return None
    # Back to work on an order that has ended: In Progress's rule, Pending's too
    # (shop-floor round 3, 9).
    ended = ended_order_refusal(getattr(part, 'work_order', None))
    if ended:
        return ended
    from Tracker.models import StepExecution
    started = (StepExecution.objects.open()  # tenant-safe: keyed to an in-tenant part
               .filter(part=part, status='IN_PROGRESS').exists())
    if started:
        return (f"{part.ERP_id} has started its step; finish it or roll it back rather "
                f"than set it to Pending.")
    return None


def in_progress_refusal(part, new_status, *, step_id=None, work_order=None) -> str | None:
    """In Progress means at a step of a work order still being worked: a unit with no
    step, or one put back to work on a finished order, is a status nothing else agrees
    with. `part` is None for a unit being created; `step_id` / `work_order` are what an
    import row sets with the status, if anything."""
    if new_status != S.IN_PROGRESS or (part is not None and part.part_status == S.IN_PROGRESS):
        return None
    if (step_id or getattr(part, 'step_id', None)) is None:
        return "In Progress needs a step."
    return ended_order_refusal(work_order or getattr(part, 'work_order', None))


def ended_order_refusal(wo) -> str | None:
    """A unit isn't put back to work (Pending or In Progress) on an order that has ended,
    completed or cancelled: nothing would pick it up, and the order reads closed over it."""
    if wo is not None and wo.is_ended:
        return (f"{wo.ERP_id} is {wo.get_workorder_status_display().lower()}; a unit can't go "
                f"back to work on it. Rework it through an NCR or a new work order.")
    return None


def correct_status(tenant_id, part_ids, new_status, *, reason: str, user):
    """A lead's correction of a wrong record, between the ordinary statuses (or to
    CANCELLED), its reason recorded."""
    from Tracker.services.reman.core_part import assert_status_settable
    _reason(reason)

    def one(part):
        if part.part_status == new_status:
            return
        refusal = correct_status_refusal(part, new_status)
        if refusal:
            raise StatusChangeRefused(refusal)
        assert_status_settable(part, new_status)
        _write(part, new_status, reason, user)
    return _each(tenant_id, part_ids, one)
