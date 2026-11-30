"""Customer returns (RMA) of a shipped unit — new work on a known unit, never an
un-shipment (user rulings 2026-11-30).

`receive_return` takes a SHIPPED unit back: the shipped row is left exactly as it went
(its status, work order, shipment, CoC — so every delivery figure stays as it was), and
a new row is made for the same unit — same serial and part type, `returned_from` the
shipped row — on a work order of its own (the RMA number), through the process the
receiver picks. That row is held under an NCR naming the customer's complaint, raised or
adopted, and carries the unit's life tracking on: one running total follows the live
unit, so a returned unit's limit sees its whole life.

What happens next is QA's decision on that NCR — rework (then ship anew, with a CoC if
the customer requires one), scrap, use as is, or RETURN_TO_CUSTOMER — and, for the last,
`return_unrepaired` ships it back as it came: no CoC, a returned-as-received note, the
unit ending RMA_CLOSED. How the return ended is read from where its unit ended
(`outcome`), never set by hand.
"""
from __future__ import annotations

from django.db import transaction

from Tracker.models import PartsStatus

S = PartsStatus

# Where the returned unit ends, and what that says the return came to.
_OUTCOMES = {
    S.SHIPPED: 'SHIPPED_AGAIN',
    S.SCRAPPED: 'SCRAPPED',
    S.RMA_CLOSED: 'RETURNED_UNREPAIRED',
    S.IN_STOCK: 'TO_STOCK',
    S.AWAITING_PICKUP: 'TO_STOCK',
    S.CANCELLED: 'CANCELLED',
}
OUTCOME_LABELS = {
    'SHIPPED_AGAIN': 'Shipped again',
    'SCRAPPED': 'Scrapped',
    'RETURNED_UNREPAIRED': 'Returned unrepaired',
    'TO_STOCK': 'Into stock',
    'CANCELLED': 'Cancelled',
}


def outcome(customer_return) -> str | None:
    """How the return ended, from where its unit ended; None while it's still open."""
    return _OUTCOMES.get(customer_return.returned_part.part_status)


def receive_refusal(part) -> str | None:
    """Why `part` can't be received back as a customer return, or None."""
    from Tracker.services.reman.core_steps import core_of
    if part.part_status != S.SHIPPED:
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
    """Receive `part` (SHIPPED) back from its customer. Returns the CustomerReturn.

    Raises:
        ValueError: the part can't come back (not shipped, a core, already returned), no
            complaint, a process for another part type or not approved, or an NCR that
            isn't open.
    """
    from Tracker.models import CustomerReturn, Parts
    from Tracker.services.mes.work_order import plan_work_order
    from Tracker.services.qms.ncr import add_parts, raise_ncr_for_parts

    complaint = (complaint or '').strip()
    if not complaint:
        raise ValueError("Say what the customer says is wrong.")
    refusal = receive_refusal(part)
    if refusal:
        raise ValueError(refusal)
    if process is None or process.part_type_id != part.part_type_id:
        raise ValueError(f"Choose a process for {part.part_type.name if part.part_type_id else 'this part type'}.")
    if ncr is not None and ncr.state != 'OPEN':
        raise ValueError(f"{ncr.ncr_number} is closed — raise a new NCR for this return.")
    customer = _customer_for(part)
    if customer is None:
        raise ValueError(f"{part.ERP_id} has no customer on record to return it from.")

    with transaction.atomic():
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

        customer_return = CustomerReturn.objects.create(
            tenant=part.tenant, return_number=number, customer=customer,
            customer_reference=(customer_reference or '').strip(), complaint=complaint,
            original_part=part, original_shipment=part.customer_shipment,
            returned_part=returned, work_order=work_order, ncr=ncr,
            received_by=user if getattr(user, 'is_authenticated', False) else None)
    return customer_return


def _decided_to_return(customer_return):
    from Tracker.models import QuarantineDisposition
    return (QuarantineDisposition.objects  # tenant-safe: keyed to an in-tenant part
            .filter(part=customer_return.returned_part, archived=False,
                    disposition_type='RETURN_TO_CUSTOMER')
            .order_by('-created_at').first())


def return_unrepaired(customer_return, *, user, carrier: str = '', tracking_number: str = '',
                      reference: str = '', notes: str = ''):
    """Ship a returned unit back as it came, on QA's Return to customer unrepaired
    decision: a shipment with no CoC (the returned-as-received note says what happened),
    the unit ending RMA_CLOSED — not SHIPPED, so no delivery figure counts it. Returns
    the CustomerShipment.
    """
    from django.contrib.contenttypes.models import ContentType
    from Tracker.models import CustomerShipment, Parts, RecordEdit
    from Tracker.services.mes.parts import (
        TERMINAL_PART_STATUSES, _cascade_work_order_completion, end_open_executions,
    )

    with transaction.atomic():
        part = Parts.objects.select_for_update().get(pk=customer_return.returned_part_id)  # tenant-safe: by FK
        if part.part_status in TERMINAL_PART_STATUSES:
            raise ValueError(f"{part.ERP_id} is {part.get_part_status_display()}; this return has ended.")
        decision = _decided_to_return(customer_return)
        if decision is None:
            raise ValueError(f"QA decides it first: Return to customer unrepaired on "
                             f"{customer_return.ncr.ncr_number}.")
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
        _cascade_work_order_completion(part)
    return shipment
