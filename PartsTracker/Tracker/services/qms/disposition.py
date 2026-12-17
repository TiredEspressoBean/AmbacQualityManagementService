"""
QuarantineDisposition aggregate services.

Holds the disposition aggregate's business logic: applying a disposition's
decision to its part's status (`apply_disposition_to_part`) and the top-level
close flow (`complete_disposition_resolution`). `QuarantineDisposition.save()`
delegates the part cascade here rather than carrying it inline.
"""
from __future__ import annotations

import logging

from django.db import transaction
from django.db.models import Q
from django.utils import timezone

from Tracker.services.core.clock import tenant_today
from Tracker.models import part_status_meaning as status_meaning

from Tracker.models import QuarantineDisposition

logger = logging.getLogger(__name__)


def open_disposition_for_failed_report(report) -> QuarantineDisposition:
    """The decision a failed in-process report needs, under its NCR (report.ncr, set by
    ncr.ncr_for_failed_report first): the one still undecided for this part at this step
    on this visit, or a new one.

    One finding is one decision. A step can file several reports for a single finding — a
    visual with a defect and a measurement that's out — and each opened its own
    disposition, so QA owed two decisions and had to close both before the part could
    move (walk 2026-10-20). A later visit, or another step, needs its own decision. Auto-
    opened dispositions are unassigned: the QA queue takes them (user decision 2026-10-20).
    """
    from Tracker.models import StepExecution
    from Tracker.services.qms.ncr import ncr_for_failed_report, refresh_description

    ncr, _ = ncr_for_failed_report(report)
    part, step = report.part, report.step
    if part is not None and step is not None:
        visit = (StepExecution.objects  # tenant-safe: scoped by the part FK
                 .filter(archived=False, part=part, step=step)
                 .order_by('-entered_at').first())
        if visit is not None:
            # Only one still to be decided: a decided one (IN_PROGRESS, a type chosen)
            # already settled its finding, and a new failure joined to it never got a
            # decision — the part stayed quarantined (round-3 #7).
            from django.db.models import Q
            same_finding = (QuarantineDisposition.objects  # tenant-safe: scoped by the part FK
                            .filter(archived=False, part=part, step=step, ncr=ncr,
                                    current_state='OPEN',
                                    created_at__gte=visit.entered_at)
                            .filter(Q(disposition_type='') | Q(disposition_type__isnull=True))
                            .order_by('created_at').first())
            if same_finding is not None:
                same_finding.quality_reports.add(report)
                refresh_description(ncr)
                return same_finding

    existing_rework_count = 0
    if part is not None and step is not None:
        existing_rework_count = QuarantineDisposition.objects.filter(  # tenant-safe: part FK
            part=part, step=step, disposition_type='REWORK').count()
    from Tracker.services.qms.quality_report import _NOT_QUARANTINED_ON_FAIL
    disposition = QuarantineDisposition.objects.create(
        assigned_to=None,
        ncr=ncr,
        part=part,
        step=step,
        rework_attempt_at_step=existing_rework_count + 1,
        # A part already gone (shipped, completed) isn't held: its decision is a record.
        held=part is None or part.part_status not in _NOT_QUARANTINED_ON_FAIL,
    )
    disposition.quality_reports.add(report)
    return disposition


def record_operator_rework(part, user, reason: str):
    """An operator sends a part to rework directly (WO control, not from a disposition):
    say why, and it becomes a nonconformance QA sees (user decision 2026-10-21).

    Writes a FAIL report carrying the reason — who, when, at which step — and puts it on
    a disposition: the one already open on the part if QA got there first (their record
    stands; the operator's report joins it), else a new UNASSIGNED one of type Rework
    for the QA queue, under the part's open NCR or a new one. The part is not held: it
    goes straight to rework (the caller splits it). Nothing here stops QA deciding the
    disposition differently, taking it, or raising their own report. Returns the
    disposition.
    """
    from Tracker.models import QualityReports
    from Tracker.services.qms.ncr import open_ncr_for_part, raise_ncr

    reason = (reason or "").strip()
    if not reason:
        raise ValueError("Say why the part is going to rework.")
    where = part.step.name if part.step_id else 'its step'
    with transaction.atomic():
        # Joins only one still undecided, or a decided rework not yet routed — the move
        # this is. Any other decision (a routed rework, a release, a record) keeps its own
        # record, and the split's note_moved would have rewritten its effect (round 7, 3).
        existing = next((d for d in (QuarantineDisposition.objects  # tenant-safe: scoped by the part FK
                                     .filter(part=part, archived=False,
                                             current_state__in=["OPEN", "IN_PROGRESS"])
                                     .order_by("created_at"))
                         if _joinable_by_operator_rework(d)), None)
        ncr = (existing.ncr if existing is not None and existing.ncr_id else None) or open_ncr_for_part(part)
        if ncr is None:
            ncr = raise_ncr(tenant=part.tenant, description=f"Sent to rework at {where}: {reason}",
                            step=part.step, work_order=part.work_order, raised_by=user)
        # PENDING first, linked, then FAIL: the post_save disposition signal sees it
        # already on its NCR and a disposition, and opens no second one. A plain save,
        # not on_report_resolved — the part isn't quarantined; it's going to rework now.
        report = QualityReports.objects.create(
            tenant=part.tenant, part=part, step=part.step, status="PENDING", ncr=ncr,
            description=f"Sent to rework: {reason}", detected_by=user)
        from Tracker.services.qms.quality_report import sync_personnel
        sync_personnel(report)
        if existing is not None:
            existing.quality_reports.add(report)
            disposition = existing
        else:
            # The operator's own rework call is the decision (10/21), so the record
            # carries them as who authorized it, as decide_disposition does (ISO 9001
            # 8.7.2) — user decision 2026-11-04. Joining an open disposition above
            # leaves that one's decision to QA.
            disposition = QuarantineDisposition.objects.create(
                tenant=part.tenant, assigned_to=None, part=part, step=part.step, ncr=ncr,
                resolution_notes=f"Sent to rework at {where}: {reason}",
                disposition_type="REWORK",
                decision_authorized_by=user if getattr(user, "is_authenticated", False) else None,
                decision_authorized_at=timezone.now() if getattr(user, "is_authenticated", False) else None)
            disposition.quality_reports.add(report)
        report.status = "FAIL"
        report.save(update_fields=["status"])
    return disposition


def _joinable_by_operator_rework(d) -> bool:
    """An operator's Send to rework may join `d`: undecided, or a rework decided and not
    yet routed (no record, or one that left the part where it was decided)."""
    if not d.disposition_type:
        return True
    if d.disposition_type not in ('REWORK', 'REPAIR'):
        return False
    effect = d.effect
    return effect is None or (effect.get('kind') == ROUTED_TO_REWORK
                              and effect.get('to_step') == effect.get('from_step'))


# --- The effect record (quality hunt 1 round 6) ----------------------------------------
# What carrying a part's decision out actually did, kept on the disposition
# (QuarantineDisposition.effect). A correction undoes exactly that, or refuses when the
# part has moved on from it. It used to infer the effect from where the part was now, and
# every round found a state where that was wrong.
ENDED, ROUTED_TO_REWORK, RELEASED, NO_EFFECT, LEGACY = (
    'ENDED', 'ROUTED_TO_REWORK', 'RELEASED', 'NO_EFFECT', 'LEGACY')
# Not carried out yet, holding only an order a correction reopened (round 7, 4): the
# decision's effect takes it over when it is carried out.
WAITING = 'WAITING'


def _sid(pk):
    return str(pk) if pk else None


def _effect(part, kind: str, **extra) -> dict:
    """An effect record of `kind`, starting from `part` as it is now (before the change):
    its status — and, held, the status it had before the failure — and its step."""
    from Tracker.models import PartsStatus
    held = part.part_status == PartsStatus.QUARANTINED
    return {'kind': kind, 'from_status': part.part_status,
            'before_failure': (part.status_before_quarantine or '') if held else '',
            'from_step': _sid(part.step_id), 'to_step': _sid(part.step_id),
            'to_status': part.part_status, 'rework_delta': 0, 'closed_order': None,
            'reopened_order': None, 'removed_from_assembly': None, **extra}


def _landed(effect: dict, part) -> dict:
    """`effect` with where the part ended up."""
    return {**effect, 'to_status': part.part_status, 'to_step': _sid(part.step_id)}


def _keep(disposition, effect: dict) -> None:
    """Record `effect` on `disposition`: over none, or over a NO_EFFECT that a decision
    now governing replaces, or a WAITING one (whose reopened order it takes over) —
    never over a real effect (re-applying is a no-op)."""
    current = (QuarantineDisposition.objects  # tenant-safe: by pk of a scoped row
               .filter(pk=disposition.pk).values_list('effect', flat=True).first())
    if current and current.get('kind') not in (NO_EFFECT, WAITING):
        return
    if current and current.get('reopened_order') and not effect.get('reopened_order'):
        effect = {**effect, 'reopened_order': current['reopened_order']}
    disposition.effect = effect
    QuarantineDisposition.objects.filter(pk=disposition.pk).update(  # tenant-safe: by pk
        effect=effect, updated_at=timezone.now())


def note_moved(disposition) -> None:
    """The part was just moved on carrying `disposition` out (routed to rework, out of
    MRB, split off by WO control): its effect records where it landed."""
    from Tracker.models import Parts
    disposition.refresh_from_db(fields=['effect'])
    effect = disposition.effect
    if not effect or effect.get('kind') not in (ROUTED_TO_REWORK, RELEASED):
        return
    part = Parts.objects.get(pk=disposition.part_id)  # tenant-safe: by the disposition's FK
    _keep_over(disposition, _landed(effect, part))


def _keep_over(disposition, effect: dict) -> None:
    disposition.effect = effect
    QuarantineDisposition.objects.filter(pk=disposition.pk).update(  # tenant-safe: by pk
        effect=effect, updated_at=timezone.now())


def _finished(effect: dict) -> bool:
    """The record's part had finished (in stock, completed, awaiting pickup) — ended so,
    or held by a failure after it finished: put back, it isn't back at work."""
    from Tracker.models import PartsStatus
    was = effect.get('from_status') or ''
    return (was in status_meaning.ENDED
            or (was == PartsStatus.QUARANTINED
                and (effect.get('before_failure') or '') in status_meaning.ENDED))


def _end_part(part, governing, user) -> None:
    """Carry out the ending that governs the part — scrap or return to supplier — the one
    way every ending goes: a fitted component out of its unit first (the 12/15 scrap
    ruling; refused, pointing to an RMA, if the unit has gone), a core through its stage
    (scrap_if_core), anything else through end_unit. Then the part's other open
    decisions close as moot: an ended part has nothing left to decide, and there is never
    a second scrap (user ruling 2026-12-15). Return to customer is the customer return's
    own flow (customer_return.return_unrepaired). The ending is recorded on the governing
    decision (its effect)."""
    from Tracker.models import PartsStatus
    status = {'SCRAP': PartsStatus.SCRAPPED,
              'RETURN_TO_SUPPLIER': PartsStatus.CANCELLED}.get(governing.disposition_type)
    if status is None or part.part_status == status:
        return
    removed = None
    if part.part_status == PartsStatus.INSTALLED:
        from Tracker.models import AssemblyUsage
        from Tracker.services.mes.assembly_usage import remove_assembly_usage
        usage = AssemblyUsage.objects.installed().filter(component=part).first()  # tenant-safe: .objects auto-scopes
        if usage is not None:
            remove_assembly_usage(usage, user, reason=f"disposition {governing.disposition_number}")
            removed = _sid(usage.pk)
        part.refresh_from_db()
    # From where it stands after any removal: a correction revives it there, out of its
    # unit (the removal stands; refitting is the assembly's own move).
    effect = _effect(part, ENDED, removed_from_assembly=removed)
    from Tracker.services.reman.core_part import scrap_if_core
    if not (status == PartsStatus.SCRAPPED and scrap_if_core(
            part, reason=f"disposition {governing.disposition_number}", disposition=governing, user=user)):
        from Tracker.services.mes.part_status import end_unit
        end_unit(part, status, user=user, by_disposition=governing, record=False)
    part.refresh_from_db()
    wo = part.work_order if part.work_order_id else None
    if wo is not None and wo.auto_closed_by_id == part.pk and wo.workorder_status in ('COMPLETED', 'CANCELLED'):
        effect['closed_order'] = _sid(wo.pk)
    _keep(governing, _landed(effect, part))
    _close_moot(part, governing, user)


def _ending_verb(kind: str) -> str:
    """What an ending did to the part, in words (the moot note, the reopen refusal)."""
    return {'SCRAP': 'scrapped', 'RETURN_TO_CUSTOMER': 'returned to the customer'}.get(
        kind, 'returned to the supplier')


def _close_moot(part, governing, user) -> None:
    """Close the part's other open decisions as moot under ``governing`` (no decision
    type; why, and what each said, in its notes). Correcting the ending reopens them."""
    verb = _ending_verb(governing.disposition_type)
    under = governing.disposition_number + (f" ({governing.ncr.ncr_number})" if governing.ncr_id else "")
    for d in (QuarantineDisposition.objects  # tenant-safe: part FK
              .filter(part_id=part.pk, archived=False).exclude(current_state='CLOSED')
              .exclude(pk=governing.pk)):
        said = d.get_disposition_type_display() if d.disposition_type else 'undecided'
        note = f"Moot: the part was {verb} under {under}; this decision was {said.lower()}."
        if d.effect:
            # What it had done stays in the note; the record clears, so a reopened one
            # decides afresh and reads as not carried out (round 7, 2).
            e = d.effect
            note += (f" It had been carried out ({e.get('kind', '').lower().replace('_', ' ')}: "
                     f"{e.get('from_status', '')} to {e.get('to_status', '')}).")
        d.effect = None
        d.resolution_notes = f"{d.resolution_notes}\n{note}".strip() if d.resolution_notes else note
        d.disposition_type = ''
        clear_customer_approval(d)
        d.current_state = 'CLOSED'
        d.moot_under = governing
        d.resolution_completed = True
        d.resolution_completed_by = user if getattr(user, 'is_authenticated', False) else None
        d.resolution_completed_at = timezone.now()
        try:
            d.save()
        except ValueError:   # pending annotations: left for a person to close
            logger.info("Disposition %s left open: moot, but annotations pending", d.pk)


def apply_disposition_to_part(disposition: QuarantineDisposition, *, user=None) -> None:
    """Set the part's status from its combined decision (part_decisions.part_decision —
    the one rule): END carries the governing ending out (_end_part), HOLD waits for the
    undecided twin, REWORK makes the part REWORK_NEEDED, RELEASE gives back the status it
    had before quarantine (A). Idempotent. Fires when a disposition's type is set
    (QuarantineDisposition.save), not on close.

    A rework decided after the part has moved on (no longer held, not at the step that
    raised it) is a record: someone has routed it. An ended part moves only by its
    ending, or by a correction (correct_decision). The acting user is whoever decided,
    when none is given: a removal or a reopened order names one (round 4 hunt, E3).

    What it does is recorded (the effect record): on the governing decision, what moved;
    on `disposition`, when it governs nothing that moved, NO_EFFECT. A decision still
    waiting on an undecided twin records nothing — it isn't carried out yet. Rework of a
    unit whose order has closed reopens the order (user ruling 2026-12-16, D)."""
    from Tracker.models import PartsStatus, Parts
    from Tracker.services.qms import part_decisions as pd

    if disposition.part_id is None or not disposition.disposition_type:
        return
    if disposition.current_state not in ('IN_PROGRESS', 'CLOSED'):
        return
    user = user or disposition.decision_authorized_by
    # Locked: several dispositions can target one part, and the engine writes its status.
    with transaction.atomic():
        part = Parts.objects.select_for_update().get(pk=disposition.part_id)
        state = pd.part_decision(part, deciding=disposition)
        governing, effect = state.governing, None
        old_status = part.part_status
        if part.part_status in status_meaning.AT_THE_CUSTOMER:
            pass   # a record: decide_disposition refuses; this is the save cascade's backstop
        elif part.part_status in status_meaning.ENDED and (
                state.next != pd.END or part.part_status in status_meaning.DISCARDED):
            pass   # ended already, by something else
        elif state.next == pd.HOLD:
            return   # waits on a twin still undecided: not carried out
        elif state.next == pd.END:
            _end_part(part, governing, user)
            part.refresh_from_db()
        elif state.next == pd.REWORK:
            still_there = governing.step_id is not None and part.step_id == governing.step_id
            done = governing.effect if (governing.effect or {}).get('kind') == ROUTED_TO_REWORK else None
            if done is not None:
                # Carried out already and governing again (round 7, 5): where its record
                # left the part, nothing moves; elsewhere the new move is recorded on it
                # — the rework counted once — so a correction undoes exactly what happened.
                left_it = (part.part_status == done.get('to_status')
                           and _sid(part.step_id) == done.get('to_step'))
                if (not left_it and part.part_status not in status_meaning.IN_REWORK
                        and (part.part_status in status_meaning.AWAITING_DECISION or still_there)):
                    part.part_status = PartsStatus.REWORK_NEEDED
                    part.save(update_fields=['part_status'])
                    _keep_over(governing, _landed(done, part))
                    from Tracker.services.mes.part_status import after_status_change
                    after_status_change(part, old_status, part.part_status, user)
            elif ((part.part_status in status_meaning.AWAITING_DECISION or still_there)
                    and part.part_status != PartsStatus.REWORK_NEEDED):
                effect = _effect(part, ROUTED_TO_REWORK, rework_delta=1)
                from Tracker.services.mes.parts import order_its_ending_closed, reopen_order_closed_by
                wo = order_its_ending_closed(part)
                if wo is not None:
                    effect['reopened_order'] = reopen_order_closed_by(
                        part, wo, user, f"{governing.disposition_number}: rework decided")
                part.part_status = PartsStatus.REWORK_NEEDED
                part.total_rework_count += 1
        elif state.next == pd.RELEASE:
            # Not READY_FOR_NEXT_STEP (batch staging): back at work on its step.
            from Tracker.services.mes.part_status import released_status
            new = released_status(part) if part.part_status == PartsStatus.QUARANTINED else PartsStatus.IN_PROGRESS
            if part.part_status != new:
                effect = _effect(part, RELEASED)
                part.part_status = new
        if effect is not None:
            part.save(update_fields=['part_status', 'total_rework_count'])
            _keep(governing, _landed(effect, part))
            # Everything the status implies (part_status.after_status_change): released
            # back to stock, the order completes; back to READY_FOR_NEXT_STEP, the staged
            # lot moves; and the customer return follows (pattern search 12/17, 1).
            from Tracker.services.mes.part_status import after_status_change
            after_status_change(part, old_status, part.part_status, user)
        # Every other decision carried out with this one gets its record (round 7, 1): one
        # decided earlier that waited on a twin, now superseded by the governing one, never
        # stays without a record once the part has moved — NO_EFFECT, governed by it.
        governed_by = _sid(governing.pk) if governing is not None else None
        waiting = list(QuarantineDisposition.objects  # tenant-safe: part FK
                       .filter(part_id=part.pk, archived=False)
                       .exclude(disposition_type='').exclude(disposition_type__isnull=True)
                       .exclude(current_state='CLOSED').exclude(pk=disposition.pk))
        for d in [disposition] + waiting:
            if not pd.carried_out(d):
                by = None if governing is not None and d.pk == governing.pk else governed_by
                _keep(d, _effect(part, NO_EFFECT, governed_by=by))


# USE_AS_IS and REPAIR accept known-nonconforming product, so the standard treats
# them as the highest-authority decisions — requiring recorded customer / design
# approval (a concession or deviation) before the disposition is authorized.
_APPROVAL_REQUIRED_TYPES = {'USE_AS_IS', 'REPAIR'}


def clear_customer_approval(disposition) -> None:
    """A disposition whose type no longer takes a customer approval (decided or corrected
    to another type, closed moot, a declined request) drops the one it carried: kept, a
    Scrap printed "Customer Approval: Received" (reports hunt round 4, 8). The caller
    saves. The one rule every writer of disposition_type calls."""
    disposition.requires_customer_approval = False
    disposition.customer_approval_received = False
    disposition.customer_approval_reference = ''
    disposition.customer_approval_date = None

# Decisions that act on a unit we hold — refused once it has shipped.
_OFF_SITE_REFUSED_TYPES = {'SCRAP', 'RETURN_TO_SUPPLIER'}


# All or nothing: a decision whose consequences fail (a NOT_NONCONFORMANCE close that
# can't close) must not stay half-applied — decided, part released, record still open.
@transaction.atomic
def _record_core_destruction(disposition, destruction, user) -> None:
    """Before a SCRAP decision's cascade scraps a core on a destroy order: its
    destruction record, so the scrap the cascade makes meets the one rule
    (reman.core.record_destruction). Not a core, or no destruction required: nothing."""
    from Tracker.models import Parts
    from Tracker.services.reman.core import must_destroy, record_destruction
    from Tracker.services.reman.core_steps import core_of
    core = core_of(Parts.objects.get(pk=disposition.part_id))  # tenant-safe: by the disposition's FK
    if core is not None and core.status != 'SCRAPPED' and must_destroy(core):
        record_destruction(core, destruction, user)


# Atomic: a refusal after the destruction record was written (or the cascade's own)
# leaves nothing behind, and decide_ncr's per-part refusals each roll back alone.
@transaction.atomic
def decide_disposition(
    disposition: QuarantineDisposition,
    *,
    disposition_type: str,
    authorized_by,
    notes: str = '',
    customer_approval: dict | None = None,
    destruction: dict | None = None,
    _correcting: bool = False,
) -> QuarantineDisposition:
    """Authorize and record a disposition decision (its ``disposition_type``).

    ``_correcting``: correct_decision's call, the one way a carried-out decision
    changes.

    ``destruction`` ({method, on, witness}): scrapping a core whose order requires units
    not returned to be destroyed records how it was destroyed — every scrap of such a
    unit does, the disposition's too (user ruling 2026-12-15; reman.core.record_destruction).

    Choosing rework / repair / scrap / use-as-is / return-to-supplier is the
    authorized act under AS9100 & ISO 9001 8.7 and 21 CFR 820.90: the record must
    carry who authorized it, captured here as ``decision_authorized_by`` /
    ``_at``. Setting the type drives the existing cascade in
    ``QuarantineDisposition.save()`` — OPEN -> IN_PROGRESS and the part-status
    update via ``apply_disposition_to_part``.

    ``authorized_by`` is whoever the viewset resolved as the authority: the
    caller when they hold ``approve_disposition``, or an inline co-signer.

    Raises:
        ValueError: unknown type; a decision on a closed record; or a
            USE_AS_IS / REPAIR decision without a customer/design-approval
            reference (these accept nonconforming product and need a concession).
    """
    valid = dict(QuarantineDisposition.DISPOSITION_TYPES)
    if disposition_type not in valid:
        raise ValueError(f"Unknown disposition type: {disposition_type!r}.")

    if disposition.current_state == 'CLOSED':
        raise ValueError("This disposition is closed; its decision can no longer be changed.")

    # A decision is final once carried out, on a lot or a part (user rulings 2026-12-15):
    # a re-decide in place half-applied — skipped on a lot, and on a part grew its own
    # un-scrap / reinstate branch. A wrong entry is a QA manager's correction
    # (correct_decision). Until carried out — the part still held waiting on a twin —
    # it may be changed. A unit at the customer counts as carried out (E5).
    # The same type again too: a re-decide overwrote who authorized it, when, and the
    # concession reference (quality hunt 1 round 5, 7).
    if not _correcting and disposition.is_decided:
        from Tracker.services.qms.part_decisions import carried_out
        if carried_out(disposition):
            what = (f"lot {disposition.material_lot.lot_number}" if disposition.material_lot_id
                    else disposition.part.ERP_id)
            raise ValueError(
                f"This decision has been carried out on {what}. To change it, raise a new "
                "disposition; a wrong entry can be corrected by a QA manager.")

    # Rework and repair act on a part, which a bought lot isn't: the decision was
    # recorded and the lot sat REJECTED with nothing to do. Its outcomes are back to the
    # supplier, scrap, or use as-is on a concession.
    if disposition.material_lot_id and disposition_type in ('REWORK', 'REPAIR'):
        raise ValueError(
            "A material lot can't be reworked or repaired here — return it to the supplier "
            "(who can sort or rework it), scrap it, or use it as-is on a concession.")

    # Returning a unit to the customer unrepaired is a decision on a customer's return
    # only (user ruling 2026-11-30): the unit has to be the one they sent back.
    if disposition_type == 'RETURN_TO_CUSTOMER':
        from Tracker.models import CustomerReturn
        if not (disposition.part_id and CustomerReturn.objects.filter(  # tenant-safe: keyed to an in-tenant part
                returned_part_id=disposition.part_id).exists()):
            raise ValueError("Return to customer unrepaired is a decision on a customer's "
                             "returned unit only.")

    # A shipped unit is at the customer: we can't scrap it or send it back to a
    # supplier, and writing either would make the record say it never left.
    if disposition_type in _OFF_SITE_REFUSED_TYPES and disposition.part_id:
        from Tracker.models import Parts
        # Read fresh: the cached `disposition.part` can predate the shipment.
        part = Parts.objects.select_related('customer_shipment__customer').get(  # tenant-safe: by the disposition's FK
            pk=disposition.part_id)
        if part.part_status in status_meaning.AT_THE_CUSTOMER:
            shipment = part.customer_shipment
            where = f" on {shipment.shipment_number} to {shipment.customer.name}" if shipment else ""
            raise ValueError(
                f"{part.ERP_id} has already shipped{where}. It isn't here to "
                f"{'scrap' if disposition_type == 'SCRAP' else 'return to a supplier'} "
                "— handle it as a customer return.")

    if disposition_type == 'SCRAP' and disposition.part_id:
        _record_core_destruction(disposition, destruction, authorized_by)

    if disposition_type == 'NOT_NONCONFORMANCE':
        # Only for a finding that was withdrawn: its capture voided, its report
        # superseded. And not by whoever recorded or voided it — the inspector
        # doesn't clear their own NCR (user decision 2026-10-22).
        reports = list(disposition.quality_reports.all())
        if not reports or any(r.superseded_at is None for r in reports):
            raise ValueError(
                "The finding still stands: its inspection report hasn't been superseded. "
                "If the result was wrong, void the capture first; the re-capture records "
                "a new report.")
        # Who recorded it: the column and every detector / inspector role (a signed
        # detection, a receiving inspector), not only the first.
        from Tracker.models.qms import PersonnelRole
        recorders = (PersonnelRole.DETECTED_BY, PersonnelRole.INSPECTOR)
        involved = ({r.superseded_by_id for r in reports}
                    | {r.detected_by_id for r in reports}
                    | {l.user_id for r in reports for l in r.personnel_links.all() if l.role in recorders}) - {None}
        if authorized_by is not None and authorized_by.pk in involved:
            raise ValueError(
                "You recorded or voided this finding, so someone else must close it as "
                "not a nonconformance.")
        # Re-inspect first, then close (user decision 2026-10-22): the good result is on
        # record before the finding is written off.
        # The report that stands now, down the whole chain: a re-capture voided in turn
        # (or replaced by a FAIL) isn't a PASS on record.
        from Tracker.services.qms.report_supersede import standing_report
        if any(getattr(standing_report(r), 'status', None) != 'PASS' for r in reports):
            raise ValueError(
                "Re-inspect first: the voided result hasn't been captured again with a PASS. "
                "Close this once the re-inspection is on record.")
        reasons = "; ".join(sorted({r.superseded_reason.strip().rstrip(".!?")
                                    for r in reports if r.superseded_reason}))
        notes = f"Not a nonconformance — the result was voided: {reasons}." + (
            f" {notes.strip()}" if (notes or '').strip() else "")

    if disposition_type in _APPROVAL_REQUIRED_TYPES:
        reference = str((customer_approval or {}).get('reference') or '').strip()
        if not reference:
            raise ValueError(
                f"A '{valid[disposition_type]}' decision accepts nonconforming product and "
                "requires recorded customer/design approval — provide an approval reference."
            )
        disposition.requires_customer_approval = True
        disposition.customer_approval_received = True
        disposition.customer_approval_reference = reference
        disposition.customer_approval_date = (
            (customer_approval or {}).get('date') or tenant_today(disposition.tenant)
        )
    else:
        clear_customer_approval(disposition)

    disposition.disposition_type = disposition_type
    disposition.decision_authorized_by = authorized_by
    disposition.decision_authorized_at = timezone.now()
    if notes:
        existing = disposition.resolution_notes or ''
        disposition.resolution_notes = f"{existing}\n{notes}".strip() if existing else notes

    disposition.save()
    disposition.refresh_from_db()
    if disposition_type == 'NOT_NONCONFORMANCE':
        # Nothing to carry out: the decision is the resolution.
        disposition.resolution_completed = True
        disposition.resolution_completed_by = authorized_by
        disposition.resolution_completed_at = timezone.now()
        disposition.current_state = 'CLOSED'
        disposition.save(update_fields=['resolution_completed', 'resolution_completed_by',
                                        'resolution_completed_at', 'current_state', 'updated_at'])
    # A material lot's disposition moves the lot (accepted on concession / scrapped);
    # a part's is applied by the model's own cascade.
    if disposition.material_lot_id:
        from Tracker.services.qms.lot_reject import apply_disposition_to_lot
        apply_disposition_to_lot(disposition)
    return disposition


# What a lot decision leaves the lot as, when nothing has happened to it since.
_LOT_EFFECT = {'USE_AS_IS': 'ACCEPTED', 'SCRAP': 'SCRAPPED', 'RETURN_TO_SUPPLIER': 'REJECTED'}


def lot_correction_refusal(disposition) -> str | None:
    """Why a lot decision can't be corrected now, or None: something has happened to the
    lot since — drawn from, shipped, returned, split, or its quantity changed. The
    correction is for a wrong entry on an untouched lot (user ruling 2026-12-15)."""
    from decimal import Decimal
    from Tracker.models import MaterialLot, MaterialUsage
    lot = disposition.material_lot
    if lot is None or not disposition.is_decided:
        return "Only a decided lot disposition is corrected."
    lot.refresh_from_db()
    expected = _LOT_EFFECT.get(disposition.disposition_type)
    if lot.status != expected:
        return (f"Lot {lot.lot_number} is {lot.get_status_display().lower()} since the decision; "
                "it can't be corrected. Hold what's left and raise a new disposition.")
    # Every piece the decision carried (its effect record): the delivery, not the head
    # alone — a piece moved off before the decision went with it (quality hunt 1 round 6,
    # E1). No record (decided before one was kept): the head.
    pieces = (disposition.effect or {}).get('pieces') or [
        {'id': _sid(lot.pk), 'qty': str(_decided_quantity(disposition))}]
    ids = [p['id'] for p in pieces]
    # Since the decision: draws and splits made before it (stock drawn, then held and
    # rejected) don't count (quality hunt 1 round 5, 3).
    since = ({'created_at__gt': disposition.decision_authorized_at}
             if disposition.decision_authorized_at else {})
    if MaterialUsage.objects.filter(lot_id__in=ids, **since).exists():  # tenant-safe: keyed to scoped lots
        return (f"Lot {lot.lot_number} has been drawn from since the decision; it can't be "
                "corrected. Hold what's left and raise a new disposition.")
    if MaterialLot.objects.filter(parent_lot_id__in=ids, dispositions__isnull=True, **since).exists():  # tenant-safe: keyed to scoped lots
        return f"Lot {lot.lot_number} has been split since the decision; it can't be corrected."
    # A scrap emptied every piece; anything else left each as decided.
    now = {str(pk): qty for pk, qty in MaterialLot.objects.filter(  # tenant-safe: keyed to scoped lots
        pk__in=ids).values_list('pk', 'quantity_remaining')}
    for p in pieces:
        want = Decimal('0') if lot.status == 'SCRAPPED' else Decimal(p['qty'])
        if now.get(p['id']) != want:
            return f"Lot {lot.lot_number}'s quantity has changed since the decision; it can't be corrected."
    return None


def _decided_quantity(disposition):
    """The quantity a lot decision covered: its own, else the lot's."""
    return disposition.quantity if disposition.quantity is not None else disposition.material_lot.quantity


def part_correction_refusal(disposition) -> str | None:
    """Why a part decision can't be corrected, or None. The correction undoes exactly what
    the decision did (its effect record), so it is refused where that can't be done: the
    part has left (at the customer — an RMA brings it back) or was destroyed per contract
    (user ruling 2026-12-15); the decision was carried out before effects were kept; or
    the part is no longer where the decision left it, or has been worked on since —
    something else has happened to it (quality hunt 1 round 6). A NO_EFFECT decision
    corrects as a change of record — but never on a part at the customer or destroyed,
    which are checked first (quality hunt 1 round 8, 2c: a reopened decision on a unit
    returned to its customer was corrected as a record)."""
    from Tracker.models import Steps, StepExecution
    from Tracker.services.reman.core_steps import core_of
    part = disposition.part
    part.refresh_from_db()
    disposition.refresh_from_db(fields=['effect'])
    effect = disposition.effect
    if part.part_status in status_meaning.AT_THE_CUSTOMER:
        return f"{part.ERP_id} has left; it comes back on an RMA, not by correcting the decision."
    core = core_of(part)
    if core is not None and core.destruction_method:
        return f"{core.core_number} was destroyed per contract; its decision can't be corrected."
    if effect is not None and effect.get('kind') in (NO_EFFECT, WAITING):
        return None
    if effect is None:
        return None   # not carried out: nothing to undo
    if effect.get('kind') == LEGACY:
        return (f"{disposition.disposition_number} was carried out before UQMES kept what a "
                "decision did, so it can't be undone exactly. Raise a new disposition.")
    if part.part_status != effect.get('to_status') or _sid(part.step_id) != effect.get('to_step'):
        def where(status, step_id):
            step = Steps.objects.filter(pk=step_id).first() if step_id else None  # tenant-safe: .objects auto-scopes
            label = dict(part._meta.get_field('part_status').choices).get(status, status)
            return f"{label.lower()}" + (f" at {step.name}" if step else "")
        return (f"{part.ERP_id} is {where(part.part_status, part.step_id)} now; the decision "
                f"left it {where(effect.get('to_status'), effect.get('to_step'))}. Something "
                "has happened to it since, so it can't be corrected. Raise a new disposition.")
    if effect.get('kind') in (ROUTED_TO_REWORK, RELEASED):
        # Since the decision: the failing visit that stayed open and was started through
        # the quarantine isn't work done since (quality hunt 1 round 5, 3).
        decided = disposition.decision_authorized_at
        current = StepExecution.get_current_execution(part)
        if (current is not None and current.started_at is not None
                and (decided is None or current.started_at > decided)):
            return (f"{part.ERP_id} has been worked on since the decision; it can't be "
                    "corrected. Raise a new disposition.")
    return None


def correction_refusal(disposition) -> str | None:
    """The one check correct_decision reads: a closed decision is reopened first, part or
    lot alike (quality hunt 1 round 6, E3); then, per kind, can it come back?"""
    if disposition.current_state == 'CLOSED':
        return f"{disposition.disposition_number} is closed; reopen it first."
    return (lot_correction_refusal(disposition) if disposition.material_lot_id
            else part_correction_refusal(disposition))


def _undo_part_effect(disposition, user, reason: str) -> None:
    """Undo exactly what a part decision did (its effect record; quality hunt 1 round 6),
    so the corrected one applies from where a fresh one would. NO_EFFECT: nothing — a
    record change only, never a revival. An ending: a core through Reopen core, which
    restores its stage; any other part back to the status it ended from. A routed rework
    or a release: back to the step it moved from, the status it had (and the status it
    had before the failure), its rework count put back, an order its rework reopened
    closed again as it was. A unit back at work on a closed order reopens it, whoever
    closed it (user ruling 2026-12-16, B), with an open visit at its step; a finished one
    goes back to stock or completed with no visit. Its customer return follows it (E2).

    Returns what an order this undo reopened was (reopen_order_closed_by), for the
    corrected decision's effect to carry — so correcting back closes it again as it was —
    or None."""
    from Tracker.models import PartsStatus, StepExecution, Steps
    from Tracker.services.mes.parts import (
        order_its_ending_closed, reopen_order_closed_by, restore_order,
    )
    effect = disposition.effect
    if not effect:
        return None
    why = f"{disposition.disposition_number} corrected: {reason}"
    if effect.get('kind') in (NO_EFFECT, WAITING):
        # A record change — but an order an earlier correction reopened (carried here)
        # is closed again as it was.
        if effect.get('reopened_order'):
            restore_order(effect['reopened_order'], user, why)
        return None
    part = disposition.part
    part.refresh_from_db()
    reopened = None
    finished = _finished(effect)
    core = None
    if effect['kind'] == ENDED:
        from Tracker.services.reman.core_steps import core_of
        core = core_of(part)
    if core is not None:
        from Tracker.services.reman.core import reopen_core
        reopen_core(core, user, reason)
        part.refresh_from_db()
    else:
        fields = ['part_status', 'status_before_quarantine', 'total_rework_count', 'updated_at']
        if effect['kind'] != ENDED and effect.get('from_step') and _sid(part.step_id) != effect['from_step']:
            StepExecution.objects.filter(  # tenant-safe: scoped by the part FK
                part=part, step=part.step, exited_at__isnull=True).update(
                    status='ROLLED_BACK', exited_at=timezone.now())
            from Tracker.services.mes.parts import arrive_at_step
            fields += arrive_at_step(part, Steps.objects.get(pk=effect['from_step']),  # tenant-safe: .objects auto-scopes
                                     save=False)
        part.part_status = effect['from_status']
        if part.part_status == PartsStatus.QUARANTINED:
            part.status_before_quarantine = effect.get('before_failure') or ''
        part.total_rework_count = max(0, part.total_rework_count - int(effect.get('rework_delta') or 0))
        part.save(update_fields=fields)
        if effect.get('reopened_order'):
            # Closed again as it was: the part goes back to where it stood when the order
            # was closed; the corrected decision moves it on from there (a rework reopens
            # the order again, D).
            restore_order(effect['reopened_order'], user, why)
            part.refresh_from_db()
    if not finished:
        # Back to work (parts.put_back_to_work, the one way): the order its ending closed
        # reopens — unless the decision's record restored that itself, or a core's reopen
        # did — and a visit opens at its step.
        from Tracker.services.mes.parts import put_back_to_work
        reopened = put_back_to_work(
            part, user, why,
            reopen=core is None and not effect.get('reopened_order')) or reopened
    from Tracker.services.qms.customer_return import follow
    follow(part)
    return reopened


def _reopen_moot(disposition, who: str) -> None:
    """Reopen the decisions an ending closed as moot: undecided again, for QA."""
    for d in disposition.mooted.filter(archived=False, current_state='CLOSED'):
        note = f"Reopened: {disposition.disposition_number}'s ending was corrected by {who}."
        d.resolution_notes = f"{d.resolution_notes}\n{note}".strip()
        d.current_state = 'OPEN'
        d.moot_under = None
        d.effect = None   # undecided again: its next decision records afresh (round 7, 2)
        d.resolution_completed, d.resolution_completed_by, d.resolution_completed_at = False, None, None
        d.save()


@transaction.atomic
def correct_decision(disposition, *, disposition_type: str, user, reason: str,
                     customer_approval: dict | None = None,
                     destruction: dict | None = None) -> QuarantineDisposition:
    """A QA manager corrects a wrong decision, on a part or a lot — the one correction
    (user rulings 2026-12-15): the first effect is undone (a lot back to REJECTED with its
    quantity; a part revived or taken back to held; decisions it closed as moot
    reopened), the new decision is applied through decide_disposition, and the change is
    kept as a correction — an edit of `disposition_type` with who and why, and "Corrected
    from X to Y by Z: reason" in the notes. Refused where it can't come back
    (correction_refusal).

    Raises:
        ValueError: no permission or reason; the same decision; not allowed now."""
    from django.contrib.contenttypes.models import ContentType
    from Tracker.models import RecordEdit
    from Tracker.services.mes import inventory

    if not (user and user.has_tenant_perm('approve_disposition', disposition.tenant)):
        raise ValueError("Correcting a decision is a QA manager's (approve disposition).")
    reason = (reason or '').strip()
    if not reason:
        raise ValueError("Say why the decision is being corrected.")
    old = disposition.disposition_type
    if not old:
        raise ValueError("There's no decision to correct yet; decide it.")
    if disposition_type == old:
        raise ValueError("That is the decision already recorded.")
    refusal = correction_refusal(disposition)
    if refusal:
        raise ValueError(refusal)
    who = user.get_full_name() or user.get_username()
    reopened = None
    if disposition.material_lot_id:
        lot = disposition.material_lot
        pieces = (disposition.effect or {}).get('pieces')
        if pieces:
            # Each piece of the delivery back as the decision found it (round 6, E1).
            inventory.restore_delivery(pieces)
        else:
            # Decided before the record was kept: the head, back to what THIS decision
            # covered — not the delivery's, which counted a partial reject's split-off
            # pieces back as stock (round 4 hunt).
            inventory.reopen_decision(lot)
            lot.refresh_from_db()
            decided_qty = _decided_quantity(disposition)
            if lot.quantity_remaining != decided_qty:
                lot.quantity_remaining = decided_qty
                lot.save(update_fields=['quantity_remaining', 'updated_at'])
    else:
        reopened = _undo_part_effect(disposition, user, reason)
        _reopen_moot(disposition, who)
    # Undone: the corrected decision records its own effect.
    _keep_over(disposition, None)
    valid = dict(QuarantineDisposition.DISPOSITION_TYPES)
    RecordEdit.objects.create(
        tenant=disposition.tenant, content_type=ContentType.objects.get_for_model(QuarantineDisposition),
        object_id=disposition.id, field_name='disposition_type', old_value=old,
        new_value=disposition_type, reason=reason, edited_by=user)
    disposition = decide_and_route(
        disposition, disposition_type=disposition_type, authorized_by=user,
        notes=f"Corrected from {valid.get(old, old)} to {valid.get(disposition_type, disposition_type)} "
              f"by {who}: {reason}",
        customer_approval=customer_approval, destruction=destruction, _correcting=True)
    if reopened is not None:
        # The order this correction reopened is part of what it did: correcting back
        # closes it again as it was (one reopen/restore pair). Held by an undecided twin
        # (nothing carried out yet), it is kept as WAITING — not carried out — and the
        # decision's effect takes it over when it is carried out (round 7, 4).
        disposition.refresh_from_db(fields=['effect'])
        if disposition.effect is None:
            _keep_over(disposition, {'kind': WAITING, 'reopened_order': reopened})
        elif not disposition.effect.get('reopened_order'):
            _keep_over(disposition, {**disposition.effect, 'reopened_order': reopened})
    return disposition


def complete_disposition_resolution(
    disposition: QuarantineDisposition,
    user,
    *,
    rework_verified: bool = False,
) -> QuarantineDisposition:
    """Mark resolution as completed and close the disposition if in progress.

    A rework or repair not yet done is refused (user ruling 2026-12-16): it closes itself
    when the reworked part passes re-inspection — 2e's call, ``rework_verified``.

    The blocker check + state mutation + save run inside a transaction
    with SELECT FOR UPDATE so a concurrent writer can't add a new blocker
    (e.g., a fresh quality report) between the check and the save.
    Without this, the disposition could close while a blocker is in flight,
    leaving the parts cascade in `QuarantineDisposition.save()` to act on
    a stale state.

    Raises:
        ValueError: blockers exist (pending annotations, etc.).
    """
    with transaction.atomic():
        # Lock the row so the blocker check below sees a consistent view.
        # Tenant-scoped (`.objects`): every caller runs under request or
        # tenant_context (serializer decision path, advance-off-rework close,
        # the async advance task), so this stays within the active tenant
        # rather than reaching across tenants via `.unscoped`.
        locked = (
            QuarantineDisposition.objects
            .select_for_update()
            .get(pk=disposition.pk)
        )

        blockers = locked.get_completion_blockers(rework_verified=rework_verified)
        if blockers:
            raise ValueError(
                f"Cannot complete disposition: {'; '.join(blockers)}"
            )

        # Completing a return-to-supplier on a lot means it went back: ship it, which
        # closes this record too. Closed here instead, the lot stayed REJECTED and
        # shipping it was then refused for want of an open disposition.
        if (locked.material_lot_id and locked.disposition_type == 'RETURN_TO_SUPPLIER'
                and locked.material_lot.status == 'REJECTED'):
            from Tracker.services.qms.lot_reject import ship_back
            ship_back(locked.material_lot, user)
            disposition.refresh_from_db()
            return disposition

        locked.resolution_completed = True
        locked.resolution_completed_by = user
        locked.resolution_completed_at = timezone.now()

        if locked.current_state == 'IN_PROGRESS':
            locked.current_state = 'CLOSED'

        locked.save()

    disposition.refresh_from_db()
    return disposition


def reopen_disposition(disposition: QuarantineDisposition, user, reason: str) -> QuarantineDisposition:
    """A disposition closed by mistake: the QA manager reopens it (user decision
    2026-10-26, Corrections #41). It is In progress again and its resolution is no
    longer complete, so it can be re-decided or completed again; the decision stands
    until then. What the decision did to its part stays done — a scrapped part stays
    scrapped unless a QA manager corrects the decision (correct_decision, which undoes
    its effect). The reopen is kept as an edit of `current_state` and in the notes.

    Raises:
        ValueError: no reason, or the disposition isn't closed.
    """
    from django.contrib.contenttypes.models import ContentType
    from Tracker.models import RecordEdit

    reason = (reason or '').strip()
    if not reason:
        raise ValueError("Say why the disposition is being reopened.")
    with transaction.atomic():
        locked = QuarantineDisposition.objects.select_for_update().get(pk=disposition.pk)  # tenant-safe: .objects auto-scopes
        if locked.current_state != 'CLOSED':
            raise ValueError(f"{locked.disposition_number} isn't closed — there's nothing to reopen.")
        if locked.moot_under_id:
            # Closed as moot when another decision ended the part: only correcting that
            # ending brings it back (correct_decision; quality hunt 1 round 5, 5).
            ending = locked.moot_under
            what = locked.part.ERP_id if locked.part_id else "the part"
            under = ending.ncr.ncr_number if ending.ncr_id else ending.disposition_number
            verb = _ending_verb(ending.disposition_type)
            raise ValueError(f"{locked.disposition_number} closed because {what} was {verb} "
                             f"under {under}; correct that decision instead.")
        from Tracker.services.qms.lot_reject import DECLINED_NOTE
        if (locked.material_lot_id and not locked.disposition_type
                and DECLINED_NOTE in (locked.resolution_notes or '')):
            # A declined whole-lot request: its lot went back to inspection or stock, so a
            # decision recorded on it would do nothing to the lot (round 4 hunt). Decisions
            # are final; a new reject is a new request.
            raise ValueError(f"{locked.disposition_number} was a declined whole-lot reject "
                             "request; raise a new reject request.")
        RecordEdit.objects.create(
            tenant=locked.tenant, content_type=ContentType.objects.get_for_model(QuarantineDisposition),
            object_id=locked.id, field_name='current_state', old_value='CLOSED', new_value='IN_PROGRESS',
            reason=reason, edited_by=user)
        who = (user.get_full_name() or user.get_username()) if user else 'system'
        line = f"{tenant_today(locked.tenant):%Y-%m-%d} {who}: reopened — {reason}"
        locked.resolution_notes = f"{locked.resolution_notes}\n{line}".strip() if locked.resolution_notes else line
        locked.current_state = 'IN_PROGRESS'
        locked.resolution_completed = False
        locked.resolution_completed_by = None
        locked.resolution_completed_at = None
        locked.save(update_fields=['current_state', 'resolution_completed', 'resolution_completed_by',
                                   'resolution_completed_at', 'resolution_notes', 'updated_at'])
    disposition.refresh_from_db()
    return disposition


def route_part_to_rework_if_needed(disposition: QuarantineDisposition, user) -> None:
    """Route a REWORK/REPAIR disposition's part to the process's in-process rework
    step at *decision* time (when the type is set) — split off the lot and moved
    there, while the disposition stays IN_PROGRESS until the rework is re-inspected
    (2e closes it then). Per AS9100, a rework/repair isn't resolved until
    re-inspection passes, so the NCR-decision record stays open until verified.

    A part already split off (its first rework did that, for good) is moved straight
    to the rework step — no split needed. It used to be skipped, so a SECOND failure
    stranded at the check and the visit cap could never send it to MRB (walk
    2026-10-22). The move honours the rework step's own visit cap: past it, the part
    escalates instead.

    The destination is nonconformance.fail_destination: the step's one Fail branch,
    else the process's one Rework step. No-op unless the type is REWORK/REPAIR, the
    part exists, and there is a destination (none → left REWORK_NEEDED for manual
    routing via the control page, 2c). Idempotent: a part already there stays put."""
    if disposition.disposition_type not in ('REWORK', 'REPAIR'):
        return
    part = disposition.part
    if part is None:
        return
    from Tracker.models import PartsStatus
    part.refresh_from_db()
    # Only a part still awaiting the rework the decision set (apply_disposition_to_part
    # makes it REWORK_NEEDED from held). Any later save of the disposition — QA taking
    # it, the edit form — used to route again: a part already reworked, even
    # COMPLETED or SHIPPED, had its visit rolled back and was split back into rework
    # (capture-recapture hunt 2026-11-05).
    if part.part_status != PartsStatus.REWORK_NEEDED:
        return
    process = part.work_order.process if part.work_order_id else None
    if process is None:
        return

    from Tracker.models import PartSplitReason
    from Tracker.services.qms.nonconformance import fail_destination

    # The step's Fail branch, else the process's Rework step (user ruling 2026-11-17:
    # "follow the step's Fail branch"); neither → routed by hand (2c).
    target = fail_destination(part, process)
    if target is None:
        return

    from Tracker.services.mes.splits import split_part_from_lot
    if part.step_id == target.id:
        return  # already there
    if part.split_from_lot:
        _move_split_part_to_rework(part, target, user, disposition)
        return
    split_part_from_lot(
        part=part,
        reason=PartSplitReason.REWORK,
        user=user,
        rework_target_step=target,
        notes=f"Routed from disposition {disposition.disposition_number}",
    )
    logger.info(
        "Routed part %s to rework step %s from disposition %s",
        part.id, target.id, disposition.pk,
    )


def _move_split_part_to_rework(part, target, user, disposition) -> None:
    """Move a part already off its lot to the rework step (services.mes.splits.
    move_split_part_to_rework — the manual split path uses the same move)."""
    from Tracker.services.mes.splits import move_split_part_to_rework
    move_split_part_to_rework(part, target, user,
                              why=f"rework from disposition {disposition.disposition_number}")


def record_scrap_verification(disposition, user, *, verified: bool) -> None:
    """Scrap verified (or un-verified): the verifier is whoever records it — this is
    their own attestation that the product was rendered unusable, so there is no
    separate "performed by"."""
    if verified and not disposition.scrap_verified_at:
        disposition.scrap_verified = True
        disposition.scrap_verified_by = user if getattr(user, "is_authenticated", False) else None
        disposition.scrap_verified_at = timezone.now()
    elif not verified:
        disposition.scrap_verified = False
        disposition.scrap_verified_by = None
        disposition.scrap_verified_at = None
    else:
        return
    disposition.save(update_fields=["scrap_verified", "scrap_verified_by", "scrap_verified_at", "updated_at"])


def decide_and_route(disposition: QuarantineDisposition, **decision) -> QuarantineDisposition:
    """Decide, then carry the part's combined decision out on the floor — the one call
    every decision path makes (the decide action, decide_ncr, correct_decision), so the
    routing can't be skipped: a correction at MRB stayed at MRB (quality hunt 1 round 5,
    1). ``decision``: decide_disposition's keywords."""
    disposition = decide_disposition(disposition, **decision)
    route_after_decision(disposition, decision.get('authorized_by'))
    return disposition


def route_after_decision(disposition: QuarantineDisposition, user) -> None:
    """Carry the part's combined decision out on the floor — the one routing path
    (part_decisions.part_decision): REWORK goes to the rework destination, from MRB too;
    RELEASE at MRB leaves it down the pass edge; anything else waits where it is. Only
    decisions live for where the part is now govern, so an old closed MRB escalation
    never does, and use as is never carries a part past an undone rework. Idempotent and
    best-effort: a routing failure must not undo the decision — the part stays
    REWORK_NEEDED for manual routing via the control page."""
    if user is None or disposition.part_id is None:
        return
    from Tracker.models import Parts
    from Tracker.services.qms import mrb, part_decisions as pd
    part = Parts.objects.get(pk=disposition.part_id)  # tenant-safe: by the disposition's FK
    state = pd.part_decision(part)
    try:
        if state.next == pd.REWORK and state.escalation is not None:
            mrb.leave(part, mrb.rework_target(part), user, rework=True)
        elif state.next == pd.REWORK:
            route_part_to_rework_if_needed(state.governing, user)
        elif state.next == pd.RELEASE and state.escalation is not None:
            mrb.leave(part, mrb.release_target(part, state.escalation), user)
        else:
            return
    except Exception:
        logger.exception("Routing failed for disposition %s", disposition.pk)
    note_moved(state.governing)   # where carrying it out left the part (its effect)
