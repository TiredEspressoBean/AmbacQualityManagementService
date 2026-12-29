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
    holding: object | None = None  # the oldest undecided open disposition holding it

    @property
    def cited(self):
        """The disposition a record names for where the part stands: the governing
        decision when it ends the part (an ending doesn't wait), else the undecided one
        holding it, else the governing one (reports hunt round 4, 6 — the newest open
        row was named, though another governed or held the part)."""
        if self.next == END:
            return self.governing
        return self.holding or self.governing


def _at_mrb(part) -> bool:
    from Tracker.services.qms.mrb import is_hold_step
    process = part.work_order.process if part.work_order_id else None
    return bool(process is not None and part.step_id and is_hold_step(process, part.step))


def _rework_carried_round(part, d) -> bool:
    """A rework or repair carried round its loop: the part has LEFT its rework step since
    — rework_done, the one fact (quality hunt 1 round 8, 3). Any move since the decision
    counted, the routing's own included, so a twin use as is released a part still in
    its rework loop."""
    return rework_done(d)


def part_decision(part, *, deciding=None) -> PartDecision:
    """The part's combined answer (module docstring). ``deciding``: the disposition being
    applied now — it counts even if its decision closed it at once (not a
    nonconformance)."""
    from Tracker.models import QuarantineDisposition
    at_mrb = _at_mrb(part)
    rows = list(QuarantineDisposition.objects.live()  # tenant-safe: part FK
                .filter(part_id=part.pk).order_by('created_at'))
    standing, held, escalation, holding = [], False, None, None
    for d in rows:
        if d.current_state == 'CLOSED' and (deciding is None or d.pk != deciding.pk):
            continue
        if d.escalated_from_step_id and not at_mrb:
            continue   # an old MRB escalation never governs once the part has left MRB
        if d.escalated_from_step_id:
            escalation = d
        if not d.disposition_type:
            held = True
            holding = holding or d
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
    return PartDecision(governing=governing, held=held, next=nxt, escalation=escalation,
                        holding=holding)


# Decisions that accept a nonconformance under a concession: the unit conforms except as
# that decision permits (CoC ruling 2026-12-17).
CONCESSIONS = ('USE_AS_IS', 'REPAIR')


def concessions(part) -> list:
    """The decisions a unit ships under as concessions: decided use as is or repair (the
    customer-approved departures) still standing on its record — not deleted, not closed
    moot, not corrected to something else. Read off the unit's own dispositions as
    part_decision reads them. Oldest first."""
    from Tracker.models import QuarantineDisposition
    return list(QuarantineDisposition.objects.live()  # tenant-safe: part FK
                .filter(part_id=part.pk, disposition_type__in=CONCESSIONS, moot_under__isnull=True)
                .decided()
                .select_related('ncr', 'decision_authorized_by').order_by('created_at'))


def rework_done(disposition) -> bool:
    """Has this rework / repair been done — a fact read off its effect record and the
    part's visits, not the record's state (batch 47): the part completed the rework step
    the decision sent it to (the effect's `to_step`) after the decision, and has left
    it. Leaving the rework step is the re-inspection passed — the step's inspection
    gates the advance (2e reads the same). Decided before effects were kept: any rework
    step completed since, and left."""
    from Tracker.models import Parts, StepExecution
    if disposition.part_id is None or disposition.disposition_type not in REWORKING:
        return False
    effect = disposition.effect or {}
    if effect.get('kind') == 'WAITING':
        return False   # not carried out yet
    # Completions that stand: a rework visit a rollback undid isn't rework carried out.
    visits = StepExecution.objects.completed().filter(  # tenant-safe: keyed to an in-tenant part
        part_id=disposition.part_id, exited_at__isnull=False)
    if disposition.decision_authorized_at:
        visits = visits.filter(exited_at__gt=disposition.decision_authorized_at)
    # The rework step: where the effect left the part — the decision's own step when it
    # was decided there, a second loop at the rework step (from == to; quality hunt 1
    # round 8, 1) — else the decision's step. Decided before effects were kept: any
    # REWORK step, or its own.
    if effect.get('kind') in (None, 'LEGACY'):
        from django.db.models import Q
        visits = visits.filter(Q(step__step_type='REWORK') | Q(step_id=disposition.step_id))
    else:
        rework_step = effect.get('to_step') or (str(disposition.step_id) if disposition.step_id else None)
        if rework_step is None:
            return False
        visits = visits.filter(step_id=rework_step)
    left = [v.step_id for v in visits.only('step_id')]
    if not left:
        return False
    step_now = Parts.objects.filter(pk=disposition.part_id).values_list('step_id', flat=True).first()  # tenant-safe: by FK
    if any(s != step_now for s in left):
        return True
    # A rework routed to the route's LAST step: completing it is the rework done — the
    # part never leaves a terminal step (shop floor round 4, 2), still a recorded fact
    # (the completed visit there).
    from Tracker.models import Steps
    return Steps.objects.filter(pk__in=set(left), is_terminal=True).exists()  # tenant-safe: ids from the part's own visits


def rework_outstanding(disposition) -> bool:
    """A part's rework or repair not yet done: it closes itself when the reworked part
    passes re-inspection (2e), never by hand (user ruling 2026-12-16). Done
    (rework_done), it may be closed by hand like any decision — a 2e close its other
    blockers refused (containment) left it open for good (batch 47). A rework recorded
    on a part it couldn't act on (NO_EFFECT) closes as any record does."""
    return bool(disposition.part_id and disposition.disposition_type in REWORKING
                and disposition.current_state != 'CLOSED'
                and (disposition.effect or {}).get('kind') != 'NO_EFFECT'
                and not rework_done(disposition))


def carried_out(disposition, *, fresh: bool = True) -> bool:
    """Has this decision been carried out? A lot's is at once. A part's is when it has an
    effect record (disposition.effect — what carrying it out did, NO_EFFECT included),
    never inferred from where the part is now (quality hunt 1 round 6): a decision still
    blocked by an undecided twin has none. ``fresh``: re-read the record."""
    if not disposition.disposition_type:
        return False
    if disposition.material_lot_id:
        return True
    if disposition.part_id is None:
        return False
    if fresh and disposition.pk:
        from Tracker.models import QuarantineDisposition
        effect = (QuarantineDisposition.objects  # tenant-safe: by pk of a scoped row
                  .filter(pk=disposition.pk).values_list('effect', flat=True).first())
    else:
        effect = disposition.effect
    # WAITING holds only an order a correction reopened: not carried out (round 7, 4).
    return effect is not None and effect.get('kind') != 'WAITING'
