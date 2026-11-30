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


# Statuses whose unit has an open visit worth keeping: in work, or held where it stands.
# Anything else ends the visit, or the traveler reads the step "In Progress" for good.
_KEEPS_VISIT = frozenset({S.IN_PROGRESS, S.ON_HOLD})


def _write(part, new, reason, user) -> None:
    from Tracker.services.mes.parts import (
        TERMINAL_PART_STATUSES, _cascade_work_order_completion, end_open_executions,
    )
    old = part.part_status
    part.part_status = new
    part.save(update_fields=['part_status', 'updated_at'])
    _record(part, old, new, reason, user)
    if new not in _KEEPS_VISIT:
        end_open_executions(part)
    if new in TERMINAL_PART_STATUSES:
        _cascade_work_order_completion(part)


# Gone already: nothing left to scrap. A unit on the shelf or awaiting pickup can still
# be damaged, so those scrap like any other (review 2026-11-30).
_NOT_SCRAPPABLE = frozenset({S.SHIPPED, S.SCRAPPED, S.CANCELLED, S.RMA_CLOSED, S.DISMANTLED})


def scrap_part(part, *, reason: str, user) -> None:
    """Scrap one part, its reason recorded. Refused while a disposition is open (its
    decision scraps it) and for a part that's already gone."""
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
    if scrap_if_core(part, reason=reason):     # a core scraps through its stage
        part.refresh_from_db(fields=['part_status'])
        _record(part, old, part.part_status, reason, user)
        return
    _write(part, S.SCRAPPED, reason, user)


def scrap_parts(tenant_id, part_ids, *, reason: str, user):
    _reason(reason)
    return _each(tenant_id, part_ids, lambda p: scrap_part(p, reason=reason, user=user))


_NOT_HOLDABLE = frozenset({S.ON_HOLD, S.QUARANTINED, S.AT_OUTSIDE_PROCESS, S.CORE_BANKED,
                           S.RMA_CLOSED, S.COMPLETED, S.SCRAPPED, S.CANCELLED, S.SHIPPED})


def hold_part(part, *, reason: str, user) -> None:
    from Tracker.services.reman.core_part import assert_status_settable
    reason = _reason(reason)
    if part.part_status in _NOT_HOLDABLE:
        raise StatusChangeRefused(f"{part.ERP_id} is {part.get_part_status_display()} and "
                                  f"can't be put on hold.")
    assert_status_settable(part, S.ON_HOLD)
    _write(part, S.ON_HOLD, reason, user)


def hold_parts(tenant_id, part_ids, *, reason: str, user):
    _reason(reason)
    return _each(tenant_id, part_ids, lambda p: hold_part(p, reason=reason, user=user))


def _status_before_hold(part):
    """What the part was before its hold, from the hold's own record."""
    from django.contrib.contenttypes.models import ContentType
    from Tracker.models import RecordEdit
    edit = (RecordEdit.objects  # tenant-safe: keyed to an in-tenant part
            .filter(content_type=ContentType.objects.get_for_model(type(part)), object_id=part.id,
                    field_name='part_status', new_value=S.ON_HOLD)
            .order_by('-edited_at').first())
    prior = edit.old_value if edit is not None else None
    return prior if prior in S.values and prior not in _NOT_HOLDABLE else S.IN_PROGRESS


def release_part(part, *, reason: str, user) -> None:
    reason = _reason(reason)
    if part.part_status != S.ON_HOLD:
        raise StatusChangeRefused(f"{part.ERP_id} isn't on hold.")
    _write(part, _status_before_hold(part), reason, user)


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
    if part.part_status not in CORRECTABLE_STATUSES:
        return set_by_its_own_action(part.part_status) + " Correct it through that action."
    if new_status not in CORRECTABLE_STATUSES and new_status != S.CANCELLED:
        return set_by_its_own_action(new_status)
    return in_progress_refusal(part, new_status) or status_set_refusal(part, new_status)


def in_progress_refusal(part, new_status, *, step_id=None) -> str | None:
    """In Progress means at a step of a work order still being worked: a unit with no
    step, or one put back to work on a finished order, is a status nothing else agrees
    with. `step_id` is the step being set with it (an import row), if any."""
    if new_status != S.IN_PROGRESS or part is None or part.part_status == S.IN_PROGRESS:
        return None
    if (step_id or part.step_id) is None:
        return "In Progress needs a step."
    wo = part.work_order
    if wo is not None and wo.workorder_status == 'COMPLETED':
        return (f"{wo.ERP_id} is complete; a unit can't go back to work on it. "
                f"Rework it through an NCR or a new work order.")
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
