"""Rejecting received material, and what the decision does to the lot.

Before this, a rejected lot was a dead end: it went to REJECTED, a disposition was
opened beside it (linked only through the inspection report), and closing that
disposition did nothing to the lot — return-to-supplier, scrap and use-as-is all
left it REJECTED for ever.

Now:

- **A partial reject (the default).** The inspector says how many pieces are bad.
  Those are split into their own lot, which is rejected and dispositioned; the rest of
  the lot goes on to acceptance. The quantity is recorded in pieces.
- **A whole-lot reject (VDMR).** Takes the `reject_whole_lot` permission — granted to
  QA managers by default, and to inspectors where a tenant chooses. Without it, the
  request holds the whole lot (WHOLE_LOT_REJECT_REQUESTED) for someone with it to
  confirm, or to release so the good part can be accepted.
- **Escalating later.** Someone with the permission can reject what's left of a lot
  already accepted — the unconsumed remainder; anything used is not reversed.
- **The disposition drives the lot** (`apply_disposition_to_lot`): use-as-is accepts
  it on a concession, scrap scraps it, return-to-supplier leaves it rejected until the
  dock ships it back (`ship_back`, → RETURNED).
"""
from __future__ import annotations

from decimal import Decimal

from django.db import transaction

from Tracker.models import lot_status_meaning
from Tracker.services.mes import inventory
from Tracker.services.qms import lot_holds

WHOLE_LOT_PERMISSION = "reject_whole_lot"
HOLD_WHOLE_LOT_REJECT_REQUESTED = "WHOLE_LOT_REJECT_REQUESTED"
# What an inspector can decide at the point of rejecting. Use-as-is is a later,
# separately authorized decision (it needs a concession reference) on the disposition.
REJECT_DISPOSITIONS = ("RETURN_TO_SUPPLIER", "SCRAP")


def can_reject_whole_lot(user, tenant=None) -> bool:
    """``tenant``: the lot's — explicit, so a seed or task checks it there, not in the
    user's home tenant (tenant-perm convention, 2026-12-01)."""
    return bool(user and getattr(user, "is_authenticated", False)
                and user.has_tenant_perm(WHOLE_LOT_PERMISSION, tenant))


def _authority(user):
    return user if user and getattr(user, "is_authenticated", False) else None


def _open_disposition(lot, *, user, disposition_type, quantity, description, report=None,
                      severity="MAJOR", decided: bool = True, new_ncr: bool = False):
    """``decided``: the reject *is* the disposition decision (an inspector's partial
    reject, a whole-lot reject by someone allowed to make it), so the record carries
    who authorized it, as `decide_disposition` does (ISO 9001 8.7.2). A whole-lot
    *request* only asks for an outcome; it's decided when confirmed."""
    from django.utils import timezone
    from Tracker.models import QuarantineDisposition
    from Tracker.services.qms.ncr import raise_ncr
    authority = _authority(user) if decided else None
    reject_note = ""
    # The inspection's NCR (raised when its report failed), or a new one — a later reject
    # of what's left is a new nonconformance. The reject says what's wrong and how bad;
    # the first decision under the NCR sets its header.
    ncr = (report.ncr if not new_ncr and report is not None and report.ncr_id
           and report.ncr.state == "OPEN" else None)
    if ncr is None:
        ncr = raise_ncr(tenant=lot.tenant, step=report.step if report is not None else None,
                        description=description or f"Lot {lot.lot_number} rejected at receiving inspection",
                        severity=severity or "MAJOR", raised_by=user,
                        reports=[report] if report is not None else [])
    else:
        # What the reject says is wrong: the one header rule (ncr.write_header). Said by
        # someone who may not write this NCR's header, it stays on the decision's notes.
        from Tracker.services.qms.ncr import HeaderRefused, write_header
        try:
            write_header(ncr, {"description": (description or "").strip(), "severity": severity}, user)
        except (HeaderRefused, ValueError):
            reject_note = (description or "").strip()
    # The reject IS the containment: the lot is held at receiving, by whoever rejected it,
    # now (user ruling 2026-11-18). Recorded on the NCR unless it already has one — the
    # one containment rule then holds for shipping it back like any completion.
    if not (ncr.containment_action or "").strip():
        reason = (description or "").strip()
        ncr.containment_action = ("Lot rejected and held at receiving"
                                  + (f": {reason}" if reason and len(reason) <= 120 else "."))
        ncr.containment_completed_by = _authority(user)
        ncr.containment_completed_at = timezone.now()
        ncr.save(update_fields=["containment_action", "containment_completed_by",
                                "containment_completed_at", "updated_at"])
    disposition = QuarantineDisposition.objects.create(
        tenant=lot.tenant,
        ncr=ncr,
        material_lot=lot,
        quantity=quantity,
        disposition_type=disposition_type,
        # A request waits for whoever may decide it (it's on their home), so it's
        # unassigned — a queue QA takes from — not the requester's (decision 2026-10-20).
        assigned_to=_authority(user) if decided else None,
        decision_authorized_by=authority,
        decision_authorized_at=timezone.now() if authority else None,
        resolution_notes=reject_note,
    )
    if report is not None:
        disposition.quality_reports.add(report)
    return disposition


def _raise_asked_scar(lot, user, asked: bool):
    """The SCAR the inspector asked for with a reject, once the reject is decided."""
    if asked and lot.supplier_id:
        from Tracker.services.qms.scar import open_scar_for_lot
        open_scar_for_lot(lot, user=user)


def reject_lot(report, user, *, disposition_type: str = "RETURN_TO_SUPPLIER",
               rejected_quantity=None, whole_lot: bool = False, description: str = "",
               severity: str = "MAJOR", raise_scar: bool = False):
    """Reject a lot under receiving inspection. Returns ``(rejected_lot, disposition,
    outcome)`` where outcome is ``PARTIAL``, ``WHOLE_LOT`` or ``WHOLE_LOT_REQUESTED``.

    ``rejected_quantity`` (stock units) below the lot's quantity is a partial reject;
    at or above it, or ``whole_lot=True``, is a whole-lot reject.

    ``raise_scar``: the inspector asks for a SCAR on the supplier. A decided reject raises
    it now; a whole-lot REQUEST carries it (``scar_on_confirm``) and raises it only when
    confirmed — a declined request rejected nothing, so it raises none."""
    from Tracker.services.qms import receiving_inspection as ri

    lot = report.material_lot
    if lot is None:
        raise ValueError("Report is not a receiving inspection (no material_lot).")
    if disposition_type not in REJECT_DISPOSITIONS:
        raise ValueError("At rejection, the lot goes back to the supplier or is scrapped.")
    if lot.status not in ("AWAITING_INSPECTION", "QUARANTINE"):
        raise ValueError(f"Lot {lot.lot_number} is {lot.status}; it is not under inspection.")
    if ri._held_from_stock(lot):
        # Stock on hold isn't under receiving inspection: rejecting it here counted a
        # receiving outcome for switching (quality hunt 2 round 4, 7).
        raise ValueError(f"Lot {lot.lot_number} is stock on hold, not under receiving "
                         "inspection — reject what's left of it (Reject remainder).")

    total = Decimal(str(lot.quantity_remaining))
    qty = None if rejected_quantity is None else Decimal(str(rejected_quantity))
    if qty is not None and qty <= 0:
        raise ValueError("The rejected quantity must be greater than zero.")
    whole = whole_lot or qty is None or qty >= total

    with transaction.atomic():
        if not whole and is_whole_lot_request_open(lot):
            # The documented path: the request decides the whole lot, so a partial reject
            # beside it counted the same pieces twice (quality hunt 2 round 5, 3).
            raise ValueError(f"A whole-lot reject of {lot.lot_number} is waiting — decline or "
                             "confirm the open request first.")
        if not whole:
            from Tracker.services.mes.material_lot import split_material_lot
            child = split_material_lot(lot, qty, reason="Rejected at receiving inspection")
            # A held lot's pieces are split off already held.
            if child.status != "QUARANTINE":
                inventory.quarantine_lot(child)
            inventory.mark_lot_rejected(child)
            child.refresh_from_db()
            lot_holds.clear_holds(child)  # rejected now; the parent's holds aren't the child's
            disposition = _open_disposition(
                child, user=user, disposition_type=disposition_type, quantity=qty,
                description=description, report=report, severity=severity)
            # Decided on its own: it has left its delivery (inventory.follows_delivery).
            child.follows_parent = False
            child.save(update_fields=["follows_parent", "updated_at"])
            # The rest of the lot carries on: accepted on this inspection. (A held lot's
            # remainder stays held — its hold is a separate decision.)
            lot.refresh_from_db()
            # An expired remainder is held for its shelf life instead — not a failure of
            # the reject: raised here, it rolled the reject back while its message still
            # said the lot was quarantined.
            if lot.status == "AWAITING_INSPECTION" and not ri.hold_if_expired(lot):
                ri.accept(report, user, remainder=True)
            apply_disposition_to_lot(disposition)
            _raise_asked_scar(child, user, raise_scar)
            return child, disposition, "PARTIAL"

        if not can_reject_whole_lot(user, lot.tenant):
            # One request at a time: a second opened a second disposition beside the
            # first, each waiting on the same decision (round 3, 7).
            if is_whole_lot_request_open(lot):
                raise ValueError(f"A whole-lot reject of {lot.lot_number} is already "
                                 "waiting for a decision.")
            # A request, not a decision: hold the whole lot for someone who may decide.
            # Added beside any hold the lot already has (an unqualified supplier, say):
            # it used to overwrite it, and releasing the request lost the other.
            lot_holds.hold(lot, HOLD_WHOLE_LOT_REJECT_REQUESTED)
            disposition = _open_disposition(
                lot, user=user, disposition_type=disposition_type,
                # The whole delivery: pieces split off it follow its decision.
                quantity=inventory.delivery_quantity(lot),
                description=description, report=report, severity=severity, decided=False)
            if raise_scar:
                disposition.scar_on_confirm = True
                disposition.save(update_fields=["scar_on_confirm", "updated_at"])
            return lot, disposition, "WHOLE_LOT_REQUESTED"

        if is_whole_lot_request_open(lot):
            # The request is the decision waiting: a permitted reject confirms it — one
            # disposition, whoever calls (the lot page or a DWI stage) — rather than
            # opening a second beside it (quality hunt 2 round 4, 6).
            request = _open_request(lot)
            if request is not None and request.disposition_type != disposition_type:
                raise ValueError(f"A whole-lot reject of {lot.lot_number} asking for "
                                 f"{request.get_disposition_type_display().lower()} is waiting "
                                 "— confirm the open request, or decline it first.")
            if raise_scar and request is not None and not request.scar_on_confirm:
                request.scar_on_confirm = True
                request.save(update_fields=["scar_on_confirm", "updated_at"])
            lot, disposition = confirm_whole_lot_reject(lot, user)
            return lot, disposition, "WHOLE_LOT"

        # Measured before the reject moves the pieces along with the lot.
        covered = inventory.delivery_quantity(lot)
        ri.reject(report, user)
        lot.refresh_from_db()
        lot_holds.clear_holds(lot)  # rejected: the decision supersedes every hold
        disposition = _open_disposition(
            lot, user=user, disposition_type=disposition_type, quantity=covered,
            description=description, report=report, severity=severity)
        apply_disposition_to_lot(disposition)
        _raise_asked_scar(lot, user, raise_scar)
        return lot, disposition, "WHOLE_LOT"


def _open_report(lot):
    from Tracker.services.qms.receiving_inspection import current_report
    return current_report(lot)


def is_whole_lot_request_open(lot) -> bool:
    """A whole-lot reject is waiting on someone who may decide it."""
    return lot.status == "QUARANTINE" and HOLD_WHOLE_LOT_REJECT_REQUESTED in lot_holds.holds(lot)


def _open_request(lot):
    """The open whole-lot request's disposition on ``lot`` (its decision not made yet),
    or None — the one confirm_whole_lot_reject decides."""
    from Tracker.models import QuarantineDisposition
    return (QuarantineDisposition.objects.open()  # tenant-safe: .objects auto-scopes
            .filter(material_lot=lot, decision_authorized_by__isnull=True)
            .order_by("-created_at").first())


def _reject_requested_lot(lot, user) -> None:
    """Reject a lot held on a whole-lot request — the one way, for confirming the request
    and for deciding its disposition to reject (quality hunt 2 round 3, 5): the holds
    clear, and the inspection closes as the direct path closes it (report FAIL,
    receiving execution completed, the lot counted for switching). Moving the lot alone
    left the report PENDING and the execution IN_PROGRESS (hunt 2026-11-10, N13)."""
    from Tracker.services.qms import receiving_inspection as ri
    report = _open_report(lot)
    lot_holds.clear_holds(lot)  # rejected: the decision supersedes every hold
    if report is not None:
        ri.reject(report, user)
    else:
        inventory.mark_lot_rejected(lot)


def _accept_requested_lot(lot, user) -> None:
    """Use a lot held on a whole-lot request as is: its holds clear (the decision covers
    them), it is accepted on the concession, and its inspection closes."""
    from Tracker.services.qms import receiving_inspection as ri
    lot_holds.clear_holds(lot)
    inventory.accept_on_concession(lot)
    ri._finalize_execution(lot, user)


def confirm_whole_lot_reject(lot, user):
    """Someone with `reject_whole_lot` confirms an inspector's whole-lot request."""
    if not can_reject_whole_lot(user, lot.tenant):
        raise ValueError("Rejecting a whole lot needs the reject-whole-lot permission.")
    if not is_whole_lot_request_open(lot):
        raise ValueError(f"Lot {lot.lot_number} has no whole-lot reject waiting.")
    disposition = _open_request(lot)
    if disposition is None:
        # Nothing to confirm: rejecting anyway left a REJECTED lot with no decision on it
        # (quality hunt 2 round 5, 4).
        raise ValueError(f"Lot {lot.lot_number}'s whole-lot request has no open decision to "
                         "confirm; release the hold and raise the reject again.")
    with transaction.atomic():
        _reject_requested_lot(lot, user)
        # Confirming the request is the decision: who confirmed authorized it.
        from django.utils import timezone
        disposition.decision_authorized_by = _authority(user)
        disposition.decision_authorized_at = timezone.now()
        disposition.save(update_fields=["decision_authorized_by", "decision_authorized_at",
                                        "updated_at"])
        apply_disposition_to_lot(disposition)
        lot.refresh_from_db()
        _confirmed_request_scar(disposition, lot, user)
    lot.refresh_from_db()
    return lot, disposition


def _confirmed_request_scar(disposition, lot, user):
    """A confirmed whole-lot request raises the SCAR its inspector asked for (once)."""
    if disposition.scar_on_confirm:
        _raise_asked_scar(lot, user, True)
        disposition.scar_on_confirm = False
        disposition.save(update_fields=["scar_on_confirm", "updated_at"])


# How a declined whole-lot request's disposition is marked: closed with no decision
# taken, so it is no reject (dock metrics leave it out of PPM).
DECLINED_NOTE = "Whole-lot reject declined"


def decline_whole_lot_request(lot, user, reason: str) -> None:
    """Close the pending disposition of a whole-lot request that QA has declined — the
    request's own (undecided) one, the lookup confirming reads (_open_request). Every open
    disposition on the lot used to close, a decided one beside it included (round 5, 4)."""
    from django.utils import timezone
    d = _open_request(lot)
    if d is not None:
        # The request carried the outcome asked for (return to supplier, scrap). Declined,
        # nothing was decided: closed with that type it read as a return that never
        # happened, and returns are counted (supplier scorecard, NCR by type, SCARs).
        # The type goes; what was asked stays in the note.
        asked = d.get_disposition_type_display() if d.disposition_type else ""
        d.disposition_type = ""
        from Tracker.services.qms.disposition import clear_customer_approval
        clear_customer_approval(d)
        note = f"{DECLINED_NOTE}" + (f" (asked: {asked})" if asked else "") + f": {reason}"
        d.resolution_notes = f"{d.resolution_notes}\n{note}".strip() if d.resolution_notes else note
        d.scar_on_confirm = False   # nothing was rejected: no SCAR
        d.resolution_completed = True
        d.resolution_completed_by = user
        d.resolution_completed_at = timezone.now()
        d.current_state = "CLOSED"
        d.save()


def reject_remainder(lot, user, *, disposition_type: str = "RETURN_TO_SUPPLIER",
                     description: str = "", supplier_caused: bool | None = None):
    """Escalate to the whole lot after the fact: reject what's left of a lot already
    accepted (what's been used stays used). Needs `reject_whole_lot`.

    `supplier_caused`: for a lot with a supplier, a required yes/no — it passed
    receiving, so the reject counts against the supplier only when they caused it
    (user ruling 2026-12-21; supplier_scorecard)."""
    if not can_reject_whole_lot(user, lot.tenant):
        raise ValueError("Rejecting a whole lot needs the reject-whole-lot permission.")
    if disposition_type not in REJECT_DISPOSITIONS:
        raise ValueError("The remainder goes back to the supplier or is scrapped.")
    if lot.supplier_id is None:
        supplier_caused = None
    elif supplier_caused is None:
        raise ValueError(f"Say whether {lot.supplier.name} caused this: the lot passed "
                         "receiving, so it counts against them only if they did.")
    from Tracker.services.qms import receiving_inspection as ri
    remaining = Decimal(str(lot.quantity_remaining))
    # Stock on hold (held from ACCEPTED / IN_USE) is stock too: its reject comes here, not
    # through the receiving reject (quality hunt 2 round 4, 7).
    held = ri._held_from_stock(lot) is not None
    if (lot.status not in lot_status_meaning.ON_HAND and not held) or remaining <= 0:
        raise ValueError(f"Lot {lot.lot_number} has no accepted stock left to reject.")
    with transaction.atomic():
        if held:
            lot_holds.clear_holds(lot)   # rejected: the decision supersedes every hold
            lot.held_from = ""
            lot.save(update_fields=["held_from", "updated_at"])
            inventory.mark_lot_rejected(lot)
        else:
            inventory.reject_from_stock(lot)
        lot.refresh_from_db()
        report = _open_report(lot)
        # Escalated after the fact: a new nonconformance, whatever the lot's earlier
        # reject still has open.
        disposition = _open_disposition(
            lot, user=user, disposition_type=disposition_type, quantity=remaining,
            description=description, report=report, new_ncr=True)
        if supplier_caused is not None:
            disposition.supplier_caused = supplier_caused
            disposition.save(update_fields=["supplier_caused", "updated_at"])
        apply_disposition_to_lot(disposition)
    lot.refresh_from_db()
    return lot, disposition


def apply_disposition_to_lot(disposition) -> None:
    """What a disposition's decision does to its lot. Idempotent.

    - USE_AS_IS → ACCEPTED (on the concession recorded on the disposition)
    - SCRAP → SCRAPPED, nothing left in stock
    - RETURN_TO_SUPPLIER → stays REJECTED until shipped back (`ship_back`)
    """
    lot = disposition.material_lot
    if lot is None or not disposition.disposition_type:
        return
    lot.refresh_from_db()
    if disposition.is_decided and disposition.effect is None:
        # The effect record (quality hunt 1 round 6, E1): every piece of the delivery the
        # decision carries, as it stands — what a correction puts back, piece by piece.
        from Tracker.services.qms.disposition import _keep_over
        _keep_over(disposition, {'kind': 'LOT', 'pieces': inventory.delivery_record(lot)})
    if is_whole_lot_request_open(lot):
        # Deciding a whole-lot request's disposition IS deciding the request: what
        # confirming it does, not a lot left held with its inspection open (round 3, 5).
        decider = disposition.decision_authorized_by
        if disposition.disposition_type == "USE_AS_IS":
            _accept_requested_lot(lot, decider)
            return
        if disposition.disposition_type in REJECT_DISPOSITIONS:
            _reject_requested_lot(lot, decider)
            lot.refresh_from_db()
            _confirmed_request_scar(disposition, lot, decider)
    if disposition.disposition_type == "USE_AS_IS" and lot.status in ("REJECTED", "QUARANTINE"):
        lot_holds.clear_holds(lot)  # accepted on concession: the decision covers its holds
        inventory.accept_on_concession(lot)
    elif disposition.disposition_type == "SCRAP" and lot.status in ("REJECTED", "QUARANTINE"):
        inventory.empty_delivery(lot, inventory.scrap_lot)   # its following pieces too


def ship_back(lot, user, *, note: str = "", rma_number: str = "", replacement_promised_date=None):
    """The dock ships a return-to-supplier lot back: REJECTED → RETURNED, and the
    disposition is complete. Raises ValueError for a lot not awaiting return.

    ``rma_number`` is the supplier's return authorisation. With
    ``replacement_promised_date`` the supplier is sending replacement goods: an expected
    receipt for the returned quantity is recorded (same item, supplier and PO line),
    pointing back at this lot, so planning sees it coming and the buyer can chase it."""
    from django.utils import timezone
    from Tracker.models import QuarantineDisposition
    disposition = (QuarantineDisposition.objects.open()  # tenant-safe: .objects auto-scopes
                   .filter(material_lot=lot, disposition_type="RETURN_TO_SUPPLIER")
                   .order_by("-created_at").first())
    if lot.status != "REJECTED" or disposition is None:
        raise ValueError(f"Lot {lot.lot_number} is not waiting to go back to the supplier.")
    # Shipping it back completes the decision, so it meets what any completion does
    # (containment on a Major/Critical NCR, annotations).
    blockers = disposition.get_completion_blockers()
    if blockers:
        raise ValueError(f"Lot {lot.lot_number} can't go back yet: {'; '.join(blockers)}.")
    with transaction.atomic():
        # The whole delivery goes back, following pieces included, and a replacement is
        # expected for all of it (inventory.empty_delivery).
        returned_qty = inventory.empty_delivery(lot, inventory.mark_lot_returned)
        lot.rma_number = (rma_number or "").strip() or lot.rma_number
        lot.save(update_fields=["rma_number", "updated_at"])
        if replacement_promised_date is not None and returned_qty > 0:
            from Tracker.services.mes.material_lot import record_expected_receipt
            record_expected_receipt(
                tenant=lot.tenant, quantity=returned_qty, promised_date=replacement_promised_date,
                material=lot.material, material_type=lot.material_type,
                unit_of_measure=lot.unit_of_measure, supplier=lot.supplier,
                erp_po_number=lot.erp_po_number, erp_po_line=lot.erp_po_line,
                erp_po_release=lot.erp_po_release, replaces=lot)
        stamp = f"Shipped back to the supplier{': ' + note.strip() if note and note.strip() else ''}."
        disposition.resolution_notes = (f"{disposition.resolution_notes}\n{stamp}".strip()
                                        if disposition.resolution_notes else stamp)
        disposition.resolution_completed = True
        disposition.resolution_completed_by = user
        disposition.resolution_completed_at = timezone.now()
        disposition.current_state = "CLOSED"
        disposition.save()
    return lot, disposition
