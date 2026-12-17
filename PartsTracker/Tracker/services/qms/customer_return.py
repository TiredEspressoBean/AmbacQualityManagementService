"""Customer returns (RMA) of a shipped unit — new work on a known unit, never an
un-shipment (user rulings 2026-11-30).

`receive_return` takes a unit back from the customer — SHIPPED, or one already sent back
unrepaired (RMA_CLOSED) that comes back again. The row it went out as is left exactly as
it went (status, work order, shipment, CoC — so every delivery figure stays as it was),
and a new row is made for the same unit — same serial and part type, `returned_from` that
row — on a work order of its own (the RMA number), through the process the receiver
picks. It is held under an NCR naming the customer's complaint, raised or joined, and
carries the unit's life tracking on: one running total follows the live unit, so its
limit sees its whole life. The FAIL record that holds it is the return's receipt — a
field failure, kept out of first-pass yield and step defect rates.

What happens next is QA's decision on that NCR — rework (then ship anew, with a CoC if
the customer requires one), scrap, use as is, or RETURN_TO_CUSTOMER — and, for the last,
`return_unrepaired` ships it back as it came: no CoC, a returned-as-received note, the
unit ending RMA_CLOSED.

The return follows its unit (`follow`, called after every write of a returned unit's
status — the single source of truth): a unit at an end closes it with that end's outcome
(shipped again, scrapped, returned unrepaired, into stock, cancelled); a unit back at
work opens it again; a hold changes nothing. A route that ends RMA_CLOSED isn't a return
sent back — only return_unrepaired, which ships it, is.
"""
from __future__ import annotations

from django.db import transaction
from django.utils import timezone

from Tracker.models import PartsStatus
from Tracker.models import part_status_meaning as status_meaning

S = PartsStatus

# Where the unit is, and what that makes the return. RMA_CLOSED counts only when it went on
# a shipment (return_unrepaired), not as a route's terminal status.
_ENDS = {
    S.SHIPPED: 'SHIPPED_AGAIN',
    S.SCRAPPED: 'SCRAPPED',
    S.IN_STOCK: 'TO_STOCK',
    S.AWAITING_PICKUP: 'TO_STOCK',
    S.CANCELLED: 'CANCELLED',
    S.RMA_CLOSED: 'RETURNED_UNREPAIRED',
}
# Back at work: the return is open. ON_HOLD isn't here — a hold isn't a change of end.
_AT_WORK = status_meaning.RETURN_AT_WORK
OUTCOME_LABELS = {
    'SHIPPED_AGAIN': 'Shipped again',
    'SCRAPPED': 'Scrapped',
    'RETURNED_UNREPAIRED': 'Returned unrepaired',
    'TO_STOCK': 'Into stock',
    'CANCELLED': 'Cancelled',
}
# Back from the customer: what a return is received from.
_AT_THE_CUSTOMER = status_meaning.AT_THE_CUSTOMER


def outcome(customer_return) -> str | None:
    """How the return ended; None while it is open."""
    return customer_return.outcome or None


def follow(part) -> None:
    """Set `part`'s return from where the unit now is — the one rule, called after every
    write of a returned unit's status (status actions, import, ship, void, the completion
    cascade, a disposition, return_unrepaired). At an end: closed with that end's outcome
    (when it reaches the end — a re-close stamps the new time). Back at work: open. On
    hold, or anything else: unchanged. No-op for a part that isn't a returned unit. Saved
    row by row, so the audit log records each change."""
    from Tracker.models import CustomerReturn
    if not getattr(part, 'returned_from_id', None):
        return
    customer_return = (CustomerReturn.objects  # tenant-safe: keyed to an in-tenant part
                       .filter(returned_part_id=part.pk).first())
    if customer_return is None:
        return
    status = part.part_status
    ending = _ENDS.get(status)
    if status == S.RMA_CLOSED and not part.customer_shipment_id:
        ending = None   # a route's RMA_CLOSED: not sent back
    if ending:
        if customer_return.status == 'CLOSED' and customer_return.outcome == ending:
            return
        customer_return.status, customer_return.outcome = 'CLOSED', ending
        customer_return.closed_at = timezone.now()
    elif status in _AT_WORK:
        if customer_return.status == 'OPEN':
            return
        customer_return.status, customer_return.outcome, customer_return.closed_at = 'OPEN', '', None
    else:
        return
    customer_return.save(update_fields=['status', 'outcome', 'closed_at', 'updated_at'])


def receive_refusal(part) -> str | None:
    """Why `part` can't be received back as a customer return, or None."""
    from Tracker.services.reman.core_steps import core_of
    # SHIPPED with or without a shipment record (a Ship step completed by hand, a unit
    # from before shipments); a return sent back unrepaired went on one.
    if (part.part_status not in _AT_THE_CUSTOMER
            or (part.part_status == S.RMA_CLOSED and part.customer_shipment_id is None)):
        return f"{part.ERP_id} hasn't shipped ({part.get_part_status_display()}); a return is of a shipped unit."
    if core_of(part) is not None:
        return f"{part.ERP_id} is a reman core; it comes back through core receiving."
    later = part.returned_as.order_by('-created_at').first()
    if later is not None:
        return (f"{part.ERP_id} already came back as a return ({later.customer_return.return_number}); "
                f"receive this one on that unit's latest row.")
    return None


def _customer_for(part):
    from Tracker.services.mes.shipping import _customer_of
    shipment = part.customer_shipment
    if shipment is not None and not shipment.is_voided:
        return shipment.customer
    return _customer_of(part)


def _carry_life_tracking(original, returned) -> int:
    """Re-point the unit's life trackings to its returned row: one record and one running
    total, which follows the live unit (user ruling 2026-11-30). Saved one by one so the
    audit log records the move. Returns how many moved."""
    from django.contrib.contenttypes.models import ContentType
    from Tracker.models import LifeTracking
    ct = ContentType.objects.get_for_model(type(original))
    moved = 0
    for tracking in LifeTracking.objects.filter(  # tenant-safe: generic FK to an in-tenant part
            content_type=ct, object_id=original.pk):
        tracking.object_id = returned.pk
        tracking.save(update_fields=['object_id', 'updated_at'])
        moved += 1
    return moved


def receive_return(part, *, user, process, complaint: str, customer_reference: str = '',
                   ncr=None):
    """Receive `part` back from its customer. Returns the CustomerReturn.

    Raises:
        ValueError: the part can't come back (not at the customer, a core, already
            returned), no complaint, a process for another part type or not approved,
            or an NCR that isn't open.
    """
    from Tracker.models import CustomerReturn, Parts, QualityReports
    from Tracker.services.mes.work_order import plan_work_order
    from Tracker.services.qms.ncr import add_parts, raise_ncr_for_parts

    complaint = (complaint or '').strip()
    if not complaint:
        raise ValueError("Say what the customer says is wrong.")
    if process is None or process.part_type_id != part.part_type_id:
        raise ValueError(f"Choose a process for {part.part_type.name if part.part_type_id else 'this part type'}.")
    if ncr is not None and ncr.state != 'OPEN':
        raise ValueError(f"{ncr.ncr_number} is closed — raise a new NCR for this return.")

    with transaction.atomic():
        # Locked, and checked under the lock: two receipts of one unit (a double submit)
        # can't both make a new row.
        part = (Parts.objects.select_for_update(of=('self',))  # tenant-safe: by pk of an in-tenant part
                .select_related('part_type', 'customer_shipment__customer').get(pk=part.pk))
        refusal = receive_refusal(part)
        if refusal:
            raise ValueError(refusal)
        customer = _customer_for(part)
        if customer is None:
            raise ValueError(f"{part.ERP_id} has no customer on record to return it from.")

        number = CustomerReturn.generate_return_number(part.tenant)
        # Its own work order, named for the return, through the process picked. Planned
        # like any (approved routing only), with no BOM explosion: a returned unit's parts
        # are drawn as its NCR decides, not planned up front.
        work_order = plan_work_order(tenant=part.tenant, process=process, quantity=1,
                                     user=user, erp_id=number, auto_explode=False)
        returned = Parts.objects.get(work_order=work_order)  # tenant-safe: the WO just made
        returned.ERP_id = part.ERP_id
        returned.returned_from = part
        returned.save(update_fields=['ERP_id', 'returned_from', 'updated_at'])
        _carry_life_tracking(part, returned)

        what = f"Customer return {number}: {complaint}"
        if ncr is None:
            ncr = raise_ncr_for_parts([returned], user=user, description=what)
        else:
            add_parts(ncr, [returned], user=user, reason=what)
        # The FAIL record that holds it: the return's receipt.
        receipt = (QualityReports.objects  # tenant-safe: keyed to the in-tenant part just made
                   .filter(part=returned, ncr=ncr).order_by('-created_at').first())

        customer_return = CustomerReturn.objects.create(
            tenant=part.tenant, return_number=number, customer=customer,
            customer_reference=(customer_reference or '').strip(), complaint=complaint,
            original_part=part, original_shipment=part.customer_shipment,
            returned_part=returned, work_order=work_order, ncr=ncr, receipt_report=receipt,
            received_by=user if getattr(user, 'is_authenticated', False) else None)
    return customer_return


def returning_decision_q(part_id, ncr_id):
    """The Return-to-customer decisions a return can carry out — the one rule (user
    ruling 2026-12-09, P2): open, or already closed by QA under this return's NCR (QA may
    close it before the dock ships). Another return's closed one doesn't count. Takes
    values or OuterRefs, so the list annotation, the serializer and return_unrepaired
    read the same thing (pattern search 12/17, 5: the button needed an open one)."""
    from django.db.models import Q
    return (Q(part_id=part_id, archived=False, disposition_type='RETURN_TO_CUSTOMER')
            & (~Q(current_state='CLOSED') | Q(ncr_id=ncr_id)))


def can_return_unrepaired(customer_return) -> bool:
    """The return is open and QA has decided to send the unit back (returning_decision_q)."""
    from Tracker.models import QuarantineDisposition
    return (customer_return.status == 'OPEN' and QuarantineDisposition.objects.filter(  # tenant-safe: keyed to an in-tenant part
        returning_decision_q(customer_return.returned_part_id, customer_return.ncr_id)).exists())


def _decided_to_return(customer_return):
    from Tracker.models import QuarantineDisposition
    return (QuarantineDisposition.objects  # tenant-safe: keyed to an in-tenant part
            .filter(part_id=customer_return.returned_part_id, archived=False,
                    disposition_type='RETURN_TO_CUSTOMER')
            .order_by('-created_at').first())


def return_unrepaired(customer_return, *, user, carrier: str = '', tracking_number: str = '',
                      reference: str = '', notes: str = ''):
    """Ship a returned unit back as it came, on QA's Return to customer unrepaired
    decision: a shipment with no CoC (the returned-as-received note says what happened),
    the unit ending RMA_CLOSED — not SHIPPED, so no delivery figure counts it — and the
    decision closed with it, so the NCR can close. Returns the CustomerShipment.
    """
    from django.contrib.contenttypes.models import ContentType
    from Tracker.models import CustomerShipment, Parts, QuarantineDisposition, RecordEdit
    from Tracker.services.mes.parts import (
        TERMINAL_PART_STATUSES, end_open_executions, is_held_by_hand, on_hold_refusal,
    )
    from Tracker.services.qms.disposition import complete_disposition_resolution

    with transaction.atomic():
        part = Parts.objects.select_for_update().get(pk=customer_return.returned_part_id)  # tenant-safe: by FK
        if part.part_status in TERMINAL_PART_STATUSES:
            raise ValueError(f"{part.ERP_id} is {part.get_part_status_display()}; this return has ended.")
        # A person's hold stops every mover until Release (ruling 2026-11-30).
        if is_held_by_hand(part):
            raise ValueError(on_hold_refusal(part))
        open_decisions = list(QuarantineDisposition.objects  # tenant-safe: keyed to an in-tenant part
                              .filter(part=part, archived=False).exclude(current_state='CLOSED')
                              .order_by('created_at'))
        # This return's Return-to-customer decision, open or already closed: QA may close
        # it before the dock ships (user ruling 2026-12-09, P2) — refused then, the unit
        # sat quarantined under a closed NCR. Another return's closed one doesn't count.
        candidates = list(QuarantineDisposition.objects  # tenant-safe: keyed to an in-tenant part
                          .filter(returning_decision_q(part.pk, customer_return.ncr_id))
                          .order_by('created_at'))
        returning = ([d for d in candidates if d.current_state != 'CLOSED']
                     or [d for d in candidates if d.current_state == 'CLOSED'])
        if not returning:
            raise ValueError(f"QA decides it first: Return to customer unrepaired on "
                             f"{customer_return.ncr.ncr_number}.")
        decision = returning[-1]
        # Anything else still open on it — undecided, or decided otherwise and not carried
        # out — goes first. One carried out (a rework begun, its re-inspection failed)
        # doesn't block: the return ends the part and it closes as moot (quality hunt 1
        # round 8, 2b).
        from Tracker.services.qms.part_decisions import carried_out
        other = next((d for d in open_decisions if d.disposition_type != 'RETURN_TO_CUSTOMER'
                      and not (d.disposition_type and carried_out(d, fresh=False))), None)
        if other is not None:
            raise ValueError(f"{part.ERP_id} has another decision still open "
                             f"({other.disposition_number}); settle it first.")
        from Tracker.services.qms.disposition import ENDED, _close_moot, _effect, _keep, _landed
        ending = _effect(part, ENDED)   # what the return did, from where the part stood
        shipment = CustomerShipment.objects.create(
            tenant=part.tenant, customer=customer_return.customer,
            shipped_by=user if getattr(user, 'is_authenticated', False) else None,
            carrier=carrier.strip(), tracking_number=tracking_number.strip(),
            reference=reference.strip(),
            notes=notes or f"Returned unrepaired — {customer_return.return_number}")
        old = part.part_status
        part.part_status = S.RMA_CLOSED
        part.customer_shipment = shipment
        part.save(update_fields=['part_status', 'customer_shipment', 'updated_at'])
        RecordEdit.objects.create(
            tenant=part.tenant, content_type=ContentType.objects.get_for_model(Parts),
            object_id=part.id, field_name='part_status', old_value=old, new_value=S.RMA_CLOSED,
            reason=f"Returned unrepaired on {shipment.shipment_number} "
                   f"({customer_return.return_number}, {decision.disposition_number})",
            edited_by=user)
        end_open_executions(part)
        # An ending once carried out (round 8, 2a): the decision records what it did, and
        # the part's other open decisions close as moot, as a scrap's do.
        _keep(decision, _landed(ending, part))
        _close_moot(part, decision, user)
        # The decision is carried out: closed, so the NCR can close. When something it
        # needs first isn't done (an NCR's containment on a Major finding), it stays for QA
        # to close as any decision is — the dock isn't held up on QA's paperwork, and a unit
        # back at the customer can't be re-decided either way (the off-site guard).
        for d in returning:   # every Return to customer this carries out
            if d.current_state == 'CLOSED':
                continue   # closed by QA before it shipped
            try:
                with transaction.atomic():
                    complete_disposition_resolution(d, user)
            except ValueError:
                pass
        follow(part)
        from Tracker.services.mes.part_status import after_status_change
        after_status_change(part, old, S.RMA_CLOSED, user)
    return shipment


def status_before_return_unrepaired(part) -> str:
    """What `part` was before it was returned unrepaired — for a void of that shipment."""
    from django.contrib.contenttypes.models import ContentType
    from Tracker.models import Parts, RecordEdit
    edit = (RecordEdit.objects  # tenant-safe: keyed to an in-tenant part
            .filter(content_type=ContentType.objects.get_for_model(Parts), object_id=part.pk,
                    field_name='part_status', new_value=S.RMA_CLOSED)
            .order_by('-edited_at').first())
    prior = edit.old_value if edit is not None else ''
    return prior if prior in S.values else S.QUARANTINED


def undo_return_unrepaired(part, *, user, reason: str) -> str:
    """A void of the shipment that sent `part` back unrepaired: it didn't go. The unit is
    back as it was (held, from the record of the return) with a fresh visit at its step,
    its Return to customer decision open again so it can be sent back for real — each
    saved, so the audit log has it. Returns the status it goes back to; the caller saves
    the part, and `follow` reopens the return from it."""
    from django.contrib.contenttypes.models import ContentType
    from Tracker.models import Parts, QuarantineDisposition, RecordEdit, StepExecution
    from Tracker.services.qms.ncr import sync_state
    prior = status_before_return_unrepaired(part)
    RecordEdit.objects.create(
        tenant=part.tenant, content_type=ContentType.objects.get_for_model(Parts),
        object_id=part.pk, field_name='part_status', old_value=part.part_status, new_value=prior,
        reason=f"Shipment voided — not returned unrepaired after all: {reason}", edited_by=user)
    # Back to work at its step (parts.put_back_to_work, the one way). The return ended
    # the unit's order with it, if anything closed it — reopened with it.
    from Tracker.services.mes.parts import put_back_to_work
    put_back_to_work(part, user, f"Shipment voided — not returned unrepaired after all: {reason}")
    ncr_ids = set()
    # The return didn't happen: its decisions aren't carried out any more (their effect
    # clears), and what the return closed as moot reopens (round 8, 2a's counterpart).
    from Tracker.services.qms.disposition import _keep_over, _reopen_moot
    who = (user.get_full_name() or user.get_username()) if user else 'system'
    for decision in (QuarantineDisposition.objects  # tenant-safe: keyed to an in-tenant part
                     .filter(part=part, archived=False, disposition_type='RETURN_TO_CUSTOMER',
                             effect__isnull=False)):
        _keep_over(decision, None)
        _reopen_moot(decision, who)
        ncr_ids.add(decision.ncr_id)
    for decision in (QuarantineDisposition.objects  # tenant-safe: keyed to an in-tenant part
                     .filter(part=part, archived=False, disposition_type='RETURN_TO_CUSTOMER',
                             current_state='CLOSED')):
        decision.current_state = 'IN_PROGRESS'
        decision.resolution_completed = False
        decision.resolution_completed_at = None
        decision.resolution_completed_by = None
        decision.save(update_fields=['current_state', 'resolution_completed',
                                     'resolution_completed_at', 'resolution_completed_by'])
        ncr_ids.add(decision.ncr_id)
    for ncr_id in ncr_ids:
        sync_state(ncr_id)   # reopening a decision reopens its NCR
    return prior
