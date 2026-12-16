"""A part's state across its dispositions — the one rule (user rulings 2026-12-15).

A part can have several decisions open at once: two findings at one step, a check and a
visit cap's MRB escalation, a customer return's NCR. Each path used to re-derive the
combined answer its own way (undecided-elsewhere, pending-rework, decided-escalation,
terminal ranks), and every new combination found a gap. Here it is answered once:

- the STANDING decisions: decided, and live for where the part is now — open; a rework
  not yet carried round its loop; an MRB escalation only while the part is at MRB;
- an undecided open disposition HOLDS the part (except over an ending: scrap and
  return don't wait);
- the GOVERNING decision is the worst standing one, as verdicts are (12/09): SCRAP >
  RETURN_TO_SUPPLIER / RETURN_TO_CUSTOMER > REWORK / REPAIR > USE_AS_IS /
  NOT_NONCONFORMANCE — so use as is never carries a part past an undone rework;
- and from that, the part's NEXT move: END, HOLD, REWORK, RELEASE or NONE.

disposition.apply_disposition_to_part sets the part's status from it and
disposition.route_after_decision moves the part from it (MRB exits included).
"""
from __future__ import annotations

from dataclasses import dataclass

# Worst first.
RANK = {'SCRAP': 4, 'RETURN_TO_SUPPLIER': 3, 'RETURN_TO_CUSTOMER': 3,
        'REWORK': 2, 'REPAIR': 2, 'USE_AS_IS': 1, 'NOT_NONCONFORMANCE': 1}
ENDING = ('SCRAP', 'RETURN_TO_SUPPLIER', 'RETURN_TO_CUSTOMER')
REWORKING = ('REWORK', 'REPAIR')
RELEASING = ('USE_AS_IS', 'NOT_NONCONFORMANCE')

END, HOLD, REWORK, RELEASE, NONE = 'END', 'HOLD', 'REWORK', 'RELEASE', 'NONE'


@dataclass(frozen=True)
class PartDecision:
    governing: object | None     # the QuarantineDisposition that governs, or None
    held: bool                   # an undecided open disposition holds the part
    next: str                    # END | HOLD | REWORK | RELEASE | NONE
    escalation: object | None    # the live MRB escalation (the part is at MRB), or None


def _at_mrb(part) -> bool:
    from Tracker.services.qms.mrb import is_hold_step
    process = part.work_order.process if part.work_order_id else None
    return bool(process is not None and part.step_id and is_hold_step(process, part.step))


def _rework_carried_round(part, d) -> bool:
    """A rework or repair already carried out: the part has moved since it was decided
    (it went round its rework loop and waits on re-inspection there)."""
    from Tracker.models import StepTransitionLog
    since = d.decision_authorized_at or d.updated_at
    return StepTransitionLog.objects.filter(  # tenant-safe: part FK
        part_id=d.part_id, timestamp__gt=since).exists()


def part_decision(part, *, deciding=None) -> PartDecision:
    """The part's combined answer (module docstring). ``deciding``: the disposition being
    applied now — it counts even if its decision closed it at once (not a
    nonconformance)."""
    from Tracker.models import QuarantineDisposition
    at_mrb = _at_mrb(part)
    rows = list(QuarantineDisposition.objects  # tenant-safe: part FK
                .filter(part_id=part.pk, archived=False).order_by('created_at'))
    standing, held, escalation = [], False, None
    for d in rows:
        if d.current_state == 'CLOSED' and (deciding is None or d.pk != deciding.pk):
            continue
        if d.escalated_from_step_id and not at_mrb:
            continue   # an old MRB escalation never governs once the part has left MRB
        if d.escalated_from_step_id:
            escalation = d
        if not d.disposition_type:
            held = True
            continue
        if d.disposition_type in REWORKING and _rework_carried_round(part, d):
            continue
        standing.append(d)
    governing = max(standing, key=lambda d: (RANK.get(d.disposition_type, 0), d.created_at),
                    default=None)
    kind = governing.disposition_type if governing is not None else ''
    if kind in ENDING:
        nxt = END
    elif held:
        nxt = HOLD
    elif kind in REWORKING:
        nxt = REWORK
    elif kind in RELEASING:
        nxt = RELEASE
    else:
        nxt = NONE
    return PartDecision(governing=governing, held=held, next=nxt, escalation=escalation)


def carried_out(disposition, *, fresh: bool = True) -> bool:
    """Has this decision been carried out? A lot's is at once. A part's is, unless the
    part still waits for it — held at the step that raised it, the decision blocked by a
    twin still undecided. A part at the customer counts as carried out: nothing here
    changes what happened to it. ``fresh=False``: read the part as loaded (a list)."""
    from Tracker.models import PartsStatus
    from Tracker.models import part_status_meaning as status_meaning
    if not disposition.disposition_type:
        return False
    if disposition.material_lot_id:
        return True
    part = disposition.part
    if part is None:
        return False
    if fresh:
        part.refresh_from_db()
    if part.part_status in status_meaning.AT_THE_CUSTOMER:
        return True
    waiting = (part.part_status == PartsStatus.QUARANTINED
               and (disposition.step_id is None or part.step_id == disposition.step_id))
    return not waiting
