"""
MaterialLot aggregate services.

MaterialLot is physical inventory and is NOT versioned (metadata edits are plain
audited updates; the CoC is a separate controlled Document). This service handles
the split flow — a pure quantity operation: the new lot is a child and the
parent's quantity_remaining decrements.
"""
from __future__ import annotations

from decimal import Decimal

from django.db import transaction

from Tracker.models import lot_status_meaning
from Tracker.models.mes_standard import normalize_po_release


# What a piece split off a lot IS, copied from the lot: the item, where it came from
# (supplier, PO, melt, certificate), whose it is, where it's kept, its dates, and whether
# it's cores. One deliberate list, so a new field is carried or left out on purpose — a
# piece used to lose `holds_cores` and its shelf life (inventory hunt 2026-12-08).
# test_inventory_hunt2_1208 fails on a MaterialLot field in neither list.
SPLIT_CARRY_OVER = (
    "tenant", "material_type", "material", "material_description", "unit_of_measure",
    "supplier", "supplier_lot_number", "erp_po_number", "erp_po_line", "erp_po_release",
    "promised_date",
    "received_date", "received_by", "manufacture_date", "expiration_date",
    "certificate_of_conformance", "location", "heat_number", "source_type", "owner",
    "rma_number", "holds_cores",
)
# Not copied, and why. The shelf-life record (a LifeTracking, not a field) is copied by
# `copy_shelf_life`.
SPLIT_NOT_CARRIED = {
    "id": "the piece's own", "external_id": "the piece's own",
    "created_at": "the piece's own", "updated_at": "the piece's own",
    "archived": "a new piece is live", "deleted_at": "a new piece is live",
    "version": "not versioned (a fresh row)", "previous_version": "not versioned",
    "is_current_version": "not versioned",
    "lot_number": "numbered from the parent's", "parent_lot": "the lot it was split from",
    "follows_parent": "set by the split: a piece of a lot awaiting its decision follows it",
    "quantity": "the piece's own", "quantity_remaining": "the piece's own",
    "status": "set by the split from the parent's", "hold_reason": "set with the status",
    "hold_reasons": "set with the status", "held_at": "set with the status",
    "held_from": "set with the status",
    # The delivery's own record: a piece isn't a delivery, and copying these would count
    # it as one on its PO line, the receipts sheet and the late-deliveries list.
    "ordered_quantity": "the delivery's", "short_receipt": "the delivery's",
    "original_promised_date": "the delivery's", "chase_note": "the delivery's",
    "chased_at": "the delivery's", "received_as_quantity": "the delivery's",
    "received_as_unit": "the delivery's", "replaces": "the delivery's",
    "erp_posted_at": "the delivery's posting", "erp_posted_by": "the delivery's posting",
    "erp_posted_snapshot": "the delivery's posting",
    "customer_shipment": "set when the piece itself ships",
    # What the Stock on Hand sheet loaded: a piece split off isn't a sheet row, so a
    # re-upload never treats it as one (stock_import).
    "import_signature": "the loaded lot's, not a piece's",
    "imported_at": "the loaded lot's, not a piece's",
}


def _qty(v) -> str:
    """A quantity as people write it: 50, not 50.0000 (walk 2026-11-10)."""
    d = Decimal(str(v))
    text = f"{d:f}"
    return text.rstrip("0").rstrip(".") if "." in text else text

def split_material_lot(lot, quantity: Decimal, reason: str = ""):
    """Split ``quantity`` off ``lot`` into a new child MaterialLot.

    Uses SELECT FOR UPDATE to prevent concurrent splits from overdrawing the
    same lot. Returns the new child MaterialLot.

    Args:
        lot: The parent MaterialLot to split.
        quantity: Amount to split off. Must be positive and <= quantity_remaining.
        reason: Optional reason (retained for audit / future use).

    Raises:
        ValueError: quantity is not positive.
        ValueError: quantity exceeds lot.quantity_remaining.
        ValueError: lot status is not one that holds splittable stock.
    """
    from Tracker.models import MaterialLot
    from Tracker.services.mes import inventory

    with transaction.atomic():
        locked = MaterialLot.all_tenants.select_for_update().get(pk=lot.pk)

        if quantity <= Decimal("0"):
            raise ValueError("Quantity must be greater than zero")

        if quantity > locked.quantity_remaining:
            raise ValueError(
                f"Cannot split {quantity}, only {locked.quantity_remaining} remaining"
            )

        # AWAITING_INSPECTION: a partial reject splits the bad pieces off mid-inspection.
        # QUARANTINE: the same, for a lot under a hold. ACCEPTED: stock divided across
        # locations or boxes.
        if locked.status not in lot_status_meaning.ON_SITE:
            raise ValueError(f"Cannot split a {locked.status} lot")
        # All of it, while in receiving or held: an empty parent left waiting on a
        # decision it no longer carries. Such a lot is dispositioned whole, as
        # adjust_quantity refuses counting it to nothing (pattern search 12/17).
        if quantity == locked.quantity_remaining and locked.status not in lot_status_meaning.ON_HAND:
            raise ValueError(f"Lot {locked.lot_number} is {locked.status}; reject or scrap it "
                             f"whole rather than splitting all of it off.")
        # The pieces are what the lot is: accepted stock splits into accepted stock
        # (consumption draws ACCEPTED/IN_USE only, so a RECEIVED child of good stock
        # could never be used), a held lot's pieces stay held, and a lot still awaiting
        # its decision splits into pieces awaiting the same one — they follow the
        # parent's decision and never open an inspection of their own (inventory's
        # children-follow rule; user ruling 2026-11-19). A piece of a lot under
        # inspection used to come out RECEIVED, outside the inspection it belonged to.
        if locked.status in lot_status_meaning.ON_HAND:
            child_status, child_hold = "ACCEPTED", ""
        elif locked.status == "QUARANTINE":
            child_status, child_hold = "QUARANTINE", locked.hold_reason
        else:
            child_status, child_hold = locked.status, ""

        child_count = locked.child_lots.count()
        child_lot_number = f"{locked.lot_number}-{child_count + 1:02d}"

        child = MaterialLot.objects.create(  # tenant-safe: tenant is in SPLIT_CARRY_OVER (the parent's)
            **{f: getattr(locked, f) for f in SPLIT_CARRY_OVER},
            lot_number=child_lot_number,
            parent_lot=locked,
            # Waiting on the parent's decision: it takes it too (inventory.FOLLOW_FROM).
            follows_parent=locked.status in inventory.FOLLOW_FROM,
            quantity=quantity,
            quantity_remaining=quantity,
            status=child_status,
            hold_reason=child_hold,
            # Every hold travels with the pieces, not just the first.
            hold_reasons=(list(locked.hold_reasons or ([locked.hold_reason] if locked.hold_reason else []))
                          if child_hold else []),
            # Held since the lot was, not since the split (review 2026-12-01).
            held_at=locked.held_at if child_hold else None,
            # And where it was held from, so a piece of held stock goes back to stock.
            held_from=locked.held_from if child_hold else "",
        )
        # The same shelf life, so an expired parent's piece is expired too: the record,
        # not `expiration_date`, is what the usable gate reads.
        from Tracker.services.life_tracking.shelf_life import copy_shelf_life
        copy_shelf_life(locked, child)

        locked.quantity_remaining -= quantity
        if locked.quantity_remaining <= 0:
            locked.status = "CONSUMED"
        locked.save()

        # Sync the caller's in-memory instance.
        lot.refresh_from_db()

    return child


def record_expected_receipt(*, tenant, quantity: Decimal, promised_date, material=None,
                            material_type=None, unit_of_measure: str = "", supplier=None,
                            erp_po_number: str = "", erp_po_line: str = "",
                            erp_po_release: str = "",
                            lot_number: str = "", original_promised_date=None, replaces=None):
    """Record stock that is **ordered but not yet delivered** as an ON_ORDER lot.

    ``erp_po_release``: the scheduled delivery on the PO line (blank is release 1); a
    back-order or a replacement is on its delivery's release.

    UQMES does not own purchasing — the PO lives in the ERP and we only reference it
    (`erp_po_number`). What planning needs is the *supply signal*: without it, netting sees
    only what has physically arrived, so the sourcing report tells you to order something
    that is already on a truck.

    ``promised_date`` is required, not optional. Both consumers of incoming supply filter
    on ``promised_date__isnull=False``, and rightly so: a receipt with no date cannot be
    time-phased into a bucket, so it would be counted as cover without ever being placed.
    An undated expectation is not planning information.

    ``lot_number`` is usually unknown at order time — the supplier assigns it. A placeholder
    is generated from the PO reference so the tenant-unique constraint holds; the real
    number replaces it at receipt.
    """
    from django.db.models import Q
    from Tracker.models import MaterialLot

    if (material is None) == (material_type is None):
        raise ValueError("An expected receipt is of a material or a part — one of the two")
    if quantity is None or Decimal(str(quantity)) <= Decimal("0"):
        raise ValueError("Expected quantity must be greater than zero")
    if promised_date is None:
        raise ValueError(
            "A promised delivery date is required — an expected receipt with no date "
            "cannot be placed in a planning bucket."
        )

    if not lot_number:
        stem = f"ONORDER-{erp_po_number}" if erp_po_number else "ONORDER"
        # tenant-safe: explicit tenant filter
        taken = set(
            MaterialLot.objects.filter(tenant=tenant)
            .filter(Q(lot_number=stem) | Q(lot_number__startswith=f"{stem}-"))
            .values_list("lot_number", flat=True)
        )
        lot_number = stem
        n = 1
        while lot_number in taken:
            n += 1
            lot_number = f"{stem}-{n:02d}"

    return MaterialLot.objects.create(
        tenant=tenant,
        lot_number=lot_number,
        material=material,
        material_type=material_type,
        supplier=supplier or getattr(material or material_type, "preferred_supplier", None),
        erp_po_number=erp_po_number,
        erp_po_line=erp_po_line,
        erp_po_release=normalize_po_release(erp_po_release),
        promised_date=promised_date,
        # A back-ordered remainder keeps the promise the order was made against.
        original_promised_date=original_promised_date or promised_date,
        # A replacement for goods sent back: the returned lot it stands in for.
        replaces=replaces,
        quantity=quantity,
        quantity_remaining=quantity,
        unit_of_measure=unit_of_measure or getattr(material, "unit_of_measure", "") or "EA",
        status="ON_ORDER",
        # received_date / received_by stay null — nothing has been received yet.
    )


def next_lot_number(tenant) -> str:
    """Our own lot number for a receipt: LOT-<year>-00001, per tenant.

    The standard practice (SAP's internal batch numbers, the traceability guides): the
    system numbers each receipt itself, and the supplier's batch number is kept beside
    it in `supplier_lot_number`. A supplier's number can't be ours — two vendors both
    print "240915", a back-order repeats the same lot — and ours is unique.
    """
    from Tracker.models import MaterialLot
    from Tracker.services.core.clock import tenant_today
    from Tracker.utils.sequences import generate_next_sequence
    return generate_next_sequence(
        queryset=MaterialLot.objects, number_field='lot_number',
        prefix=f"LOT-{tenant_today(tenant).year}-", padding=5, tenant=tenant)


def next_lot_numbers(tenant, count: int) -> list[str]:
    """`count` consecutive lot numbers from `next_lot_number` — for a batch numbered
    before any of it is saved."""
    if count <= 0:
        return []
    first = next_lot_number(tenant)
    stem, n = first.rsplit("-", 1)
    return [f"{stem}-{int(n) + i:0{len(n)}d}" for i in range(count)]


def receive_expected_lot(lot, *, received_by, lot_number: str = "",
                         supplier_lot_number: str | None = None, received_date=None,
                         quantity: Decimal | None = None, storage_location=None,
                         remainder: str | None = None, received_as_quantity=None,
                         received_as_unit: str = "", heat_number: str | None = None,
                         source_type: str | None = None, accept_overage: bool = False):
    """ON_ORDER → RECEIVED: the truck arrived. Numbers the lot (ours, `next_lot_number`,
    unless ``lot_number`` gives one), records the supplier's lot number as printed,
    who took it in, and when.

    ``quantity`` is accepted because deliveries differ from orders — short shipments and
    overages are normal, and the received amount is the one that is true. Passing None
    keeps the ordered quantity.

    A delivery short of the order needs ``remainder`` — the clerk's call from the packing
    slip, never inferred (the ERP can't tell us): ``BACKORDERED`` keeps the rest on order
    as a new expected lot (same item, supplier, PO and promised date); ``CLOSED`` means
    nothing more is expected — UQMES's copy stops expecting the rest. It does not close the
    PO line, which is the ERP's (ISA-95 Level 4); if the ERP still shows it open, the next
    expected-receipts sheet expects it again. Either way the lot records what was ordered.

    ``storage_location`` is where it was put away — anything `locations.resolve_location`
    takes (id, code, name). Omitted, the lot keeps the location the expected receipt
    named, or goes to the tenant's receiving dock.

    ``received_as_quantity`` / ``received_as_unit`` take what the clerk counted in the
    item's buying unit ("3 boxes"); it converts to the stock quantity (`to_stock_quantity`)
    and both are kept. Given, it replaces ``quantity``.

    Leaves the lot at RECEIVED rather than ACCEPTED: routing to incoming inspection (or
    dock-to-stock) is `receiving_inspection.route_received_lot`'s decision, and this must
    not smuggle stock into usable status behind it.
    """
    from django.utils import timezone
    from Tracker.models import MaterialLot
    from Tracker.services.mes import inventory

    from django.db import IntegrityError

    with transaction.atomic():
        locked = MaterialLot.all_tenants.select_for_update().get(pk=lot.pk)
        if locked.status != "ON_ORDER":
            raise ValueError(
                f"Lot {locked.lot_number} is {locked.status}; only an ON_ORDER lot can "
                f"be received this way."
            )
        ordered = Decimal(str(locked.quantity))
        short_by = Decimal("0")
        update_extra = []
        if received_as_quantity is not None and received_as_unit not in ("", "STOCK"):
            quantity = to_stock_quantity(locked.item, received_as_quantity, received_as_unit)
            locked.received_as_quantity = Decimal(str(received_as_quantity))
            locked.received_as_unit = received_as_unit
            update_extra += ["received_as_quantity", "received_as_unit"]
        if heat_number is not None:
            locked.heat_number = heat_number.strip()
            update_extra.append("heat_number")
        if source_type is not None:
            locked.source_type = source_type
            update_extra.append("source_type")
        if quantity is not None:
            if Decimal(str(quantity)) <= Decimal("0"):
                raise ValueError("Received quantity must be greater than zero")
            short_by = ordered - Decimal(str(quantity))
            locked.quantity = quantity
            locked.quantity_remaining = quantity
        # What this delivery's expectation ordered — on every receipt, an exact one too.
        # Recorded only when short or over, an exact delivery left it unknown, and what a
        # PO line still owed was guessed from the largest recorded order on it: four bugs
        # across the inventory hunts (Fable final check 2026-12-08). A back-ordered
        # remainder or a replacement records its own expectation (what was left of the
        # order, what it replaces).
        locked.ordered_quantity = ordered
        update = ["lot_number", "received_by", "received_date",
                  "quantity", "quantity_remaining", "location", "updated_at",
                  "ordered_quantity", *update_extra]
        if short_by > 0:
            if remainder not in ("BACKORDERED", "CLOSED"):
                raise ValueError(
                    f"{_qty(quantity)} of {_qty(ordered)} arrived — say whether more is coming "
                    f"(back-ordered) or that's all (nothing more expected).")
            locked.short_receipt = remainder
            update += ["short_receipt"]
        elif short_by < 0:
            # More came than was ordered. Normal enough to accept, worth recording: the
            # lot keeps what was ordered so the overage shows. A tenant can set a tolerance
            # (settings["over_receipt_tolerance_pct"]); beyond it, someone has to say so.
            tolerance = (locked.tenant.settings or {}).get("over_receipt_tolerance_pct")
            if tolerance not in (None, "") and not accept_overage:
                allowed = ordered * Decimal(str(tolerance)) / Decimal(100)
                if -short_by > allowed:
                    raise ValueError(
                        f"{_qty(-short_by)} more than the {_qty(ordered)} ordered — over the {tolerance}% "
                        f"allowed. Count again, or accept the overage to keep it.")

        if supplier_lot_number is not None:
            locked.supplier_lot_number = supplier_lot_number.strip()
            update.append("supplier_lot_number")
        locked.lot_number = (lot_number or "").strip() or next_lot_number(locked.tenant)
        locked.received_by = received_by
        from Tracker.services.mes.locations import default_receiving_location, resolve_location
        if storage_location not in (None, ""):
            locked.location = resolve_location(locked.tenant, storage_location)
        elif locked.location_id is None:
            locked.location = default_receiving_location(locked.tenant)
        # The shop floor's day (Tenant.default_timezone), not UTC's: a receipt at 8 pm
        # in a UTC-5 plant was dated tomorrow.
        from Tracker.services.core.clock import tenant_today
        locked.received_date = received_date or tenant_today(locked.tenant)
        try:
            with transaction.atomic():
                locked.save(update_fields=update)
        except IntegrityError:
            raise ValueError(f"Lot number {locked.lot_number} is already in use — leave it "
                             f"blank to have one assigned.")
        if short_by > 0 and remainder == "BACKORDERED":
            # The rest stays on order as its own expected lot, so planning still sees it.
            record_expected_receipt(
                tenant=locked.tenant, quantity=short_by, promised_date=locked.promised_date,
                original_promised_date=locked.original_promised_date,
                material=locked.material, material_type=locked.material_type,
                unit_of_measure=locked.unit_of_measure, supplier=locked.supplier,
                erp_po_number=locked.erp_po_number, erp_po_line=locked.erp_po_line,
                erp_po_release=locked.erp_po_release,
            )
        # Status flip goes through the stock-state seam so the ledger swap stays contained.
        inventory.mark_expected_lot_received(locked)
        lot.refresh_from_db()

    return lot


# What a delivery is and where it came from — corrected only through
# `correct_lot_source`, never a plain edit (Corrections #25).
SOURCE_FIELDS = ("supplier", "material", "material_type", "erp_po_number", "erp_po_line",
                 "erp_po_release")


def correct_lot_source(lot, *, user, reason: str, changes: dict):
    """A lot's supplier, item or PO line recorded wrong at receipt: correct it, with a
    reason, while nothing has been taken from it (user decision 2026-10-26, Corrections
    #25) — once used, split or adjusted, the trace already names it. Each change and
    the reason are kept as an edit of its field. A back-ordered remainder still on order
    for the same line is corrected with it.

    ``changes`` maps names in SOURCE_FIELDS to the new value (a model instance for the
    FKs). Raises ValueError naming why it can't."""
    from django.contrib.contenttypes.models import ContentType
    from Tracker.models import MaterialLot, MaterialUsage, RecordEdit

    reason = (reason or "").strip()
    if not reason:
        raise ValueError("Say why the receipt details are being corrected")
    unknown = set(changes) - set(SOURCE_FIELDS)
    if unknown:
        raise ValueError(f"Not a receipt detail: {', '.join(sorted(unknown))}")
    if "erp_po_release" in changes:
        changes = {**changes, "erp_po_release": normalize_po_release(changes["erp_po_release"])}
    with transaction.atomic():
        locked = MaterialLot.all_tenants.select_for_update().get(pk=lot.pk)
        used = (locked.quantity_remaining != locked.quantity
                or MaterialLot.all_tenants.filter(parent_lot=locked).exists()  # tenant-safe: by the lot's own FK
                or MaterialUsage.objects.filter(lot=locked).exists())  # tenant-safe: FK to a scoped lot
        if used:
            raise ValueError(f"Some of lot {locked.lot_number} has already been used, split or adjusted, "
                             f"so its receipt details can't be corrected any more.")
        if "material" in changes or "material_type" in changes:
            material = changes.get("material", locked.material)
            material_type = changes.get("material_type", locked.material_type)
            if (material is None) == (material_type is None):
                raise ValueError("A lot is one item: a material or a bought part, not both or neither.")
        ct = ContentType.objects.get_for_model(MaterialLot)
        # The rest of a short delivery, still on order, shares its item, supplier and PO
        # line: if those were keyed wrong, so was the remainder's (walk 2026-10-26).
        remainder = []
        # Only with a PO to tie them: with a blank PO, "same item, supplier and line"
        # matched unrelated expected receipts (supply round 1, S20).
        if locked.short_receipt == "BACKORDERED" and locked.erp_po_number:
            remainder = list(MaterialLot.objects.on_delivery_line_of(locked)  # tenant-safe: explicit tenant filter
                             .select_for_update().filter(
                tenant=locked.tenant, status="ON_ORDER", archived=False,
                material_id=locked.material_id, material_type_id=locked.material_type_id,
                supplier_id=locked.supplier_id))
        for target in [locked, *remainder]:
            for field, value in changes.items():
                old = getattr(target, field)
                if old == value:
                    continue
                RecordEdit.objects.create(
                    tenant=target.tenant, content_type=ct, object_id=target.id, field_name=field,
                    old_value=str(old or ""), new_value=str(value or ""),
                    reason=reason if target is locked else f"Follows {locked.lot_number}: {reason}",
                    edited_by=user)
                setattr(target, field, value)
            target.save()
    lot.refresh_from_db()
    return lot


def _kept(delivery) -> Decimal:
    """What a delivery brought and kept: what it received, less any piece of it sent back
    to the supplier that nothing replaces (a replacement owes that piece itself). A
    delivery sent back whole kept nothing."""
    from Tracker.models import MaterialLot
    if delivery.status == "RETURNED":
        return Decimal("0")
    returned, frontier = Decimal("0"), [delivery.pk]
    while frontier:
        pieces = list(MaterialLot.all_tenants.filter(  # tenant-safe: by the delivery's own FK
            parent_lot_id__in=frontier, archived=False).only("id", "status", "quantity"))
        for p in pieces:
            if p.status == "RETURNED" and not p.replacements.exclude(status="CANCELLED").exists():
                returned += Decimal(str(p.quantity))
        frontier = [p.pk for p in pieces]
    return Decimal(str(delivery.quantity)) - returned


def _still_owed_on_line(lot) -> Decimal:
    """What `lot`'s order still owes (negative: more is coming than it owes), from facts
    every receipt records: its own order (`ordered_quantity`) less what it kept, less what
    later lots on its PO line have brought or are bringing to fill that gap.

    - A later lot on the line continues this delivery's gap: its back-ordered remainder,
      or the ERP's sheet re-expecting the rest after it closed short (#4). Received, it
      counts what it kept; on order, what it expects.
    - An earlier one never does: a line released again (a blanket line) owes each
      release its own gap (round 3, 5a).
    - A replacement continues the piece it replaces, not this delivery's gap: reopening
      a replacement closed short owes its own shortfall, and the delivery's "that's all"
      stays its own (Fable final check: 2, not 22 and not "nothing").

    It read the line's order as the largest recorded one, guessing at deliveries that
    came exact (which recorded none): four bugs across the inventory hunts. With no PO
    line, only this delivery's own gap is known."""
    from Tracker.models import MaterialLot
    ordered = Decimal(str(lot.ordered_quantity if lot.ordered_quantity is not None else lot.quantity))
    gap = ordered - _kept(lot)
    if not lot.erp_po_number:
        return gap
    later = (MaterialLot.all_tenants.on_delivery_line_of(lot).filter(  # tenant-safe: explicit tenant filter
        tenant_id=lot.tenant_id, archived=False, parent_lot__isnull=True, replaces__isnull=True,
        material_id=lot.material_id, material_type_id=lot.material_type_id,
        supplier_id=lot.supplier_id, created_at__gt=lot.created_at)
        .exclude(status="CANCELLED").exclude(pk=lot.pk))
    for other in later:
        gap -= Decimal(str(other.quantity)) if other.status == "ON_ORDER" else _kept(other)
    return gap


def still_owed(lot) -> Decimal:
    """What reopening a delivery closed short would put back on order (never below
    nothing) — the figure the reopen dialog shows, from the same rule the reopen uses."""
    return max(Decimal("0"), _still_owed_on_line(lot))


def reopen_remainder(lot, *, user, reason: str):
    """A short delivery marked "that's all" by mistake: the rest goes back on order
    (user decision 2026-10-26, Corrections #27) — an expected lot for what's still owed,
    on the delivery's own PO, line and promised date — and the delivery reads "rest
    back-ordered". The change and its reason are kept as an edit of `short_receipt`.

    Raises ValueError for a lot whose remainder isn't closed."""
    from django.contrib.contenttypes.models import ContentType
    from Tracker.models import MaterialLot, RecordEdit

    reason = (reason or "").strip()
    if not reason:
        raise ValueError("Say why the rest is going back on order")
    with transaction.atomic():
        locked = MaterialLot.all_tenants.select_for_update().get(pk=lot.pk)
        if locked.short_receipt != "CLOSED":
            raise ValueError(f"Lot {locked.lot_number} wasn't closed short — there's no remainder to reopen.")
        owed = _still_owed_on_line(locked)
        if owed <= 0:
            raise ValueError(f"Lot {locked.lot_number} has nothing left owed on its order.")
        RecordEdit.objects.create(
            tenant=locked.tenant, content_type=ContentType.objects.get_for_model(MaterialLot),
            object_id=locked.id, field_name="short_receipt", old_value="CLOSED",
            new_value="BACKORDERED", reason=reason, edited_by=user)
        locked.short_receipt = "BACKORDERED"
        locked.save(update_fields=["short_receipt", "updated_at"])
        expected = record_expected_receipt(
            tenant=locked.tenant, quantity=owed, promised_date=locked.promised_date,
            original_promised_date=locked.original_promised_date,
            material=locked.material, material_type=locked.material_type,
            unit_of_measure=locked.unit_of_measure, supplier=locked.supplier,
            erp_po_number=locked.erp_po_number, erp_po_line=locked.erp_po_line,
            erp_po_release=locked.erp_po_release,
        )
    lot.refresh_from_db()
    return expected


def record_expected_receipts(*, tenant, rows: list[dict]) -> list:
    """Several expected receipts at once — a buyer raising what they just ordered from a
    list of shortages. All or nothing: a half-recorded batch leaves the buyer unsure which
    rows made it, and re-submitting would double the ones that did.

    Each row takes `record_expected_receipt`'s keyword arguments (tenant excluded)."""
    with transaction.atomic():
        return [record_expected_receipt(tenant=tenant, **row) for row in rows]


def po_reference(lot) -> str:
    """A lot's PO as printed: "4500123 / 10", and " / release 2" for a release after the
    first. Empty with no PO. The one form the trace, the receiving record and the RTV
    sheet print."""
    if not lot.erp_po_number:
        return ""
    out = lot.erp_po_number + (f" / {lot.erp_po_line}" if lot.erp_po_line else "")
    release = normalize_po_release(lot.erp_po_release)
    return out + (f" / release {release}" if release else "")


def delivery_label(po, line, release="") -> str:
    """"PO 4500123 line 10" — with " release 2" for a release after the first."""
    release = normalize_po_release(release)
    return f"PO {po} line {line}" + (f" release {release}" if release else "")


# Outcomes of one row of an expected-receipts import.
IMPORT_CREATED = "CREATED"
IMPORT_UPDATED = "UPDATED"
IMPORT_UNCHANGED = "UNCHANGED"
# A line that had been received, expected again because the sheet shows it open: a
# replacement after a return, a blanket line released again — or a sheet the ERP hasn't
# caught up with, which is why it is flagged rather than refused.
IMPORT_REOPENED = "REOPENED"


def upsert_expected_receipt(*, tenant, erp_po_number: str, erp_po_line: str,
                            quantity: Decimal, promised_date, material=None,
                            material_type=None, supplier=None, unit_of_measure: str = "",
                            erp_po_release: str = ""):
    """One row of an expected-receipts import, matched on (PO, line, release) — one
    scheduled delivery; a new release is a new delivery (user decision 2026-12-21).
    Returns ``(lot | None, outcome)``.

    The PO line is the ERP's (ISA-95 Level 4): whether it is open, done, released again
    or replaced after a return is its call, and the sheet is its word. UQMES holds a copy
    to plan against, so the import **mirrors** — it never rules a line finished. It is
    typed up by a person, never a complete snapshot, so it only adds and updates: a line
    missing from the file says nothing.

    - An open (ON_ORDER) lot on that PO line → quantity, promised date, supplier and unit
      are brought up to date. For a back-ordered remainder that is the open quantity.
    - None open, but the line was received before → expected again (``REOPENED``), and
      the caller says so: the sheet shows it open, which a replacement or a re-release
      means — or a sheet typed before the ERP caught up, which only its typist can tell.
    - Otherwise → a new expected receipt.
    """
    from Tracker.models import MaterialLot

    erp_po_number = (erp_po_number or "").strip()
    erp_po_line = (erp_po_line or "").strip()
    if not erp_po_number or not erp_po_line:
        raise ValueError("An imported expected receipt needs its PO number and line")

    erp_po_release = normalize_po_release(erp_po_release)
    on_line = MaterialLot.objects.on_delivery_line(  # tenant-safe: explicit tenant filter
        erp_po_number, erp_po_line, erp_po_release).filter(tenant=tenant, archived=False)
    # The delivery as a whole: a back-order and an RTV replacement are two open lots on
    # one PO + line + release, and the sheet's row is their total. Changes land on the
    # NEWEST open lot (the remainder); older ones keep what they say.
    open_lots = list(on_line.filter(status="ON_ORDER").order_by("created_at"))
    open_lot = open_lots[-1] if open_lots else None
    if open_lot is None:
        received_before = on_line.exists()
        lot = record_expected_receipt(
            tenant=tenant, quantity=quantity, promised_date=promised_date,
            material=material, material_type=material_type, supplier=supplier,
            unit_of_measure=unit_of_measure, erp_po_number=erp_po_number,
            erp_po_line=erp_po_line, erp_po_release=erp_po_release)
        return lot, IMPORT_REOPENED if received_before else IMPORT_CREATED

    if (material is not None and open_lot.material_id != material.id) or (
            material_type is not None and open_lot.material_type_id != material_type.id):
        raise ValueError(
            f"{delivery_label(erp_po_number, erp_po_line, erp_po_release)} is on order for "
            f"{open_lot.item_name}, not {(material or material_type).name}")
    if quantity is None or Decimal(str(quantity)) <= Decimal("0"):
        raise ValueError("Expected quantity must be greater than zero")
    if promised_date is None:
        raise ValueError("A promised delivery date is required")

    wanted_total = Decimal(str(quantity))
    others = sum((l.quantity for l in open_lots[:-1]), Decimal("0"))
    if wanted_total <= others:
        raise ValueError(
            f"{delivery_label(erp_po_number, erp_po_line, erp_po_release)} already has "
            f"{others:g} on order in earlier lots; cancel one of them to lower it to {wanted_total:g}")
    earliest = min(l.promised_date for l in open_lots if l.promised_date) if any(
        l.promised_date for l in open_lots) else None

    # The newest lot takes the rest of the total; the delivery's promised date (the
    # earliest, as the sheet shows it) moves every open lot when it changes.
    changes = {"quantity": wanted_total - others}
    if supplier is not None:
        changes["supplier"] = supplier
    if unit_of_measure:
        changes["unit_of_measure"] = unit_of_measure
    changed = [f for f, v in changes.items() if getattr(open_lot, f) != v]
    date_moves = promised_date != earliest
    if not changed and not date_moves:
        return open_lot, IMPORT_UNCHANGED
    with transaction.atomic():
        if date_moves:
            for lot in open_lots:
                if lot.promised_date == promised_date:
                    continue
                fields = ["promised_date"]
                if lot.original_promised_date is None:
                    # Recorded before the first promise was kept: the date replaced is it.
                    lot.original_promised_date = lot.promised_date
                    fields.append("original_promised_date")
                lot.promised_date = promised_date
                if lot is open_lot:
                    changed += fields
                else:
                    lot.save(update_fields=fields + ["updated_at"])
        for f in changes:
            setattr(open_lot, f, changes[f])
        if "quantity" in changed:
            # Nothing has been drawn from a lot that hasn't arrived.
            open_lot.quantity_remaining = open_lot.quantity
            changed.append("quantity_remaining")
        if changed:
            open_lot.save(update_fields=list(dict.fromkeys(changed)) + ["updated_at"])
    return open_lot, IMPORT_UPDATED


def cancel_expected_receipt(lot, *, user, reason: str):
    """An expected receipt that won't come -> CANCELLED, with why on record.

    The ERP cancelled the line, or an expected-receipts sheet typed before the ERP caught
    up expected a line already received (``REOPENED``). Until now an ON_ORDER lot could
    leave only by being received, so either sat as phantom supply: netted against
    shortages, and on Late deliveries once its date passed.

    Not a delete (the expectation and its cancelling stay on the record) and not a void
    (void means "captured wrong, capture again"). If it was a back-ordered remainder,
    the delivery it came from now reads "That's all": nothing more is expected on the
    line. Raises ValueError for a lot not on order, or no reason.
    """
    from django.contrib.contenttypes.models import ContentType
    from Tracker.models import MaterialLot, RecordEdit
    from Tracker.services.mes import inventory

    reason = (reason or "").strip()
    if not reason:
        raise ValueError("Say why the expected receipt is being cancelled")
    with transaction.atomic():
        locked = MaterialLot.all_tenants.select_for_update().get(pk=lot.pk)
        if locked.status != "ON_ORDER":
            raise ValueError(f"Lot {locked.lot_number} is {locked.status}; only an expected "
                             f"receipt (on order) can be cancelled.")
        RecordEdit.objects.create(
            tenant=locked.tenant, content_type=ContentType.objects.get_for_model(MaterialLot),
            object_id=locked.id, field_name="status", old_value="ON_ORDER",
            new_value="CANCELLED", reason=reason, edited_by=user)
        inventory.cancel_expected(locked)
        locked.refresh_from_db()
        # Not supply any more, by any measure that reads what's left.
        locked.quantity_remaining = Decimal("0")
        locked.save(update_fields=["quantity_remaining", "updated_at"])
        line = MaterialLot.objects.on_delivery_line_of(locked).filter(  # tenant-safe: explicit tenant filter
            tenant=locked.tenant)
        if locked.erp_po_number and not line.filter(status="ON_ORDER").exists():
            line.filter(short_receipt="BACKORDERED").update(short_receipt="CLOSED")
    lot.refresh_from_db()
    return lot


# How far ahead an expected receipt counts as "due soon" on the late-deliveries list.
DUE_SOON_DAYS = 3
DELIVERY_OVERDUE = "OVERDUE"
DELIVERY_DUE_SOON = "DUE_SOON"


def delivery_state(lot, today) -> str | None:
    """OVERDUE (promised date passed), DUE_SOON (due within DUE_SOON_DAYS, today
    included), or None — for an ON_ORDER lot. Anything received has no delivery state.

    ``today`` is the plant's day (`services.core.clock.tenant_today`), passed in so a
    list can resolve it once rather than per row."""
    from datetime import timedelta
    if lot.status != "ON_ORDER" or lot.promised_date is None:
        return None
    if lot.promised_date < today:
        return DELIVERY_OVERDUE
    if lot.promised_date <= today + timedelta(days=DUE_SOON_DAYS):
        return DELIVERY_DUE_SOON
    return None


def to_stock_quantity(item, amount, unit: str) -> Decimal:
    """What a clerk counted, in the unit they counted it in, as a stock quantity.

    ``unit`` is a `PURCHASE_UNIT_CHOICES` code. STOCK (or blank) is already the stock
    unit. BOX / LB convert through the item's `units_per_purchase_unit` — and only
    when that is the unit the item is bought in, so "3 boxes" of something bought by
    the pound is refused rather than guessed at."""
    amount = Decimal(str(amount))
    if amount <= 0:
        raise ValueError("The received amount must be greater than zero")
    if unit in ("", "STOCK"):
        return amount
    bought_in = getattr(item, "purchase_unit", "STOCK")
    factor = getattr(item, "units_per_purchase_unit", None)
    if unit != bought_in:
        raise ValueError(
            f"{getattr(item, 'name', 'This item')} is bought by "
            f"{dict(_purchase_units()).get(bought_in, bought_in).lower()}, not "
            f"{dict(_purchase_units()).get(unit, unit).lower()}")
    if not factor:
        raise ValueError(
            f"{getattr(item, 'name', 'This item')} has no stock units per "
            f"{dict(_purchase_units()).get(unit, unit).lower()} set — enter the count instead")
    return amount * Decimal(str(factor))


def _purchase_units():
    from Tracker.models.mes_standard import PURCHASE_UNIT_CHOICES
    return PURCHASE_UNIT_CHOICES


def adjust_quantity(lot, *, new_quantity: Decimal, reason: str, user):
    """Correct what's left of a lot to what's physically there — counted 1,940, not
    2,000; a box crushed in the rack. UQMES isn't the stock register (the ERP is), but
    the floor's figure is what planning nets against, so a known-wrong number has to be
    fixable, and fixable only with a reason on record.

    Sets `quantity_remaining` (what the lot has left), writing a RecordEdit with the
    reason. Raises ValueError for a negative quantity, no reason, or a lot not yet in
    stock (an ON_ORDER lot's quantity is the order, changed by re-expecting it)."""
    from django.contrib.contenttypes.models import ContentType
    from Tracker.models import MaterialLot, RecordEdit

    reason = (reason or "").strip()
    if not reason:
        raise ValueError("Say why the quantity is being adjusted")
    new_quantity = Decimal(str(new_quantity))
    if new_quantity < 0:
        raise ValueError("A lot can't hold less than nothing")
    with transaction.atomic():
        locked = MaterialLot.all_tenants.select_for_update().get(pk=lot.pk)
        # Only stock on our shelf. A rejected lot's quantity is the disposition's, a
        # returned one is at the vendor.
        if locked.status not in lot_status_meaning.ON_SITE:
            raise ValueError(f"Lot {locked.lot_number} is {locked.status}; there is no "
                             f"stock on hand to adjust.")
        old = locked.quantity_remaining
        if old == new_quantity:
            return locked
        # Counted down to nothing: the lot is used up, as consumption would leave it —
        # left ACCEPTED it was offered for picking at zero. Only stock is used up; a lot
        # still in receiving or held is dispositioned, not zeroed.
        update = ["quantity_remaining", "updated_at"]
        if new_quantity == 0:
            if locked.status not in lot_status_meaning.ON_HAND:
                raise ValueError(f"Lot {locked.lot_number} is {locked.status}; reject or "
                                 f"scrap it rather than counting it to zero.")
            locked.status = "CONSUMED"
            update.append("status")
        RecordEdit.objects.create(
            tenant=locked.tenant,
            content_type=ContentType.objects.get_for_model(MaterialLot),
            object_id=locked.id, field_name="quantity_remaining",
            old_value=str(old), new_value=str(new_quantity), reason=reason, edited_by=user)
        locked.quantity_remaining = new_quantity
        locked.save(update_fields=update)
    lot.refresh_from_db()
    return lot


def correct_receipt(lot, *, new_quantity: Decimal, reason: str, user):
    """Correct what was RECEIVED — keyed 120, really 12 — as distinct from adjusting
    what's left (shrinkage). Changes the delivery's `quantity` and what's left with it,
    so the receipts sheet carries the true figure (user decision 2026-10-22: Adjust
    quantity read as 108 used, and the ERP would have been keyed with the typo).

    Allowed while nothing has been taken from the lot: no split, nothing used or
    adjusted (what's left still equals what was received). A delivery already posted
    reads "Changed since posted" on the sheet, so the ERP gets corrected too."""
    from django.contrib.contenttypes.models import ContentType
    from Tracker.models import MaterialLot, RecordEdit

    reason = (reason or "").strip()
    if not reason:
        raise ValueError("Say why the received quantity is being corrected")
    new_quantity = Decimal(str(new_quantity))
    if new_quantity <= 0:
        raise ValueError("A received quantity must be more than nothing; cancel or "
                         "reject a delivery that didn't arrive")
    with transaction.atomic():
        locked = MaterialLot.all_tenants.select_for_update().get(pk=lot.pk)
        if locked.status in lot_status_meaning.NEVER_HERE:
            raise ValueError(f"Lot {locked.lot_number} hasn't been received; change the "
                             f"expected quantity instead.")
        if locked.parent_lot_id is not None:
            raise ValueError(f"Lot {locked.lot_number} was split from another lot; correct "
                             f"the delivery it came from.")
        split = MaterialLot.all_tenants.filter(parent_lot=locked).exists()  # tenant-safe: by the lot's own FK
        if split or locked.quantity_remaining != locked.quantity:
            raise ValueError(f"Some of lot {locked.lot_number} has already been used, split "
                             f"or adjusted, so its receipt can't be corrected any more. "
                             f"Adjust what's left instead.")
        old = locked.quantity
        if old == new_quantity:
            return locked
        RecordEdit.objects.create(
            tenant=locked.tenant,
            content_type=ContentType.objects.get_for_model(MaterialLot),
            object_id=locked.id, field_name="quantity",
            old_value=str(old), new_value=str(new_quantity), reason=reason, edited_by=user)
        locked.quantity = new_quantity
        locked.quantity_remaining = new_quantity
        locked.save(update_fields=["quantity", "quantity_remaining", "updated_at"])
        if locked.short_receipt == "BACKORDERED":
            _resize_back_order(locked, user=user, reason=reason)
    lot.refresh_from_db()
    return lot


def _resize_back_order(delivery, *, user, reason: str):
    """A back-ordered delivery's received quantity was corrected: what's still on order
    on its PO line is resized to what the line still owes. Keyed 100 of 120 and
    corrected to 120, the 20 still expected stayed as phantom supply (inventory hunt
    2026-12-08, M). Each change is a recorded edit; a remainder no longer owed is
    cancelled, and once nothing more is owed the delivery isn't short any more.

    Only on a PO line: without one, nothing ties the remainder to this delivery."""
    from django.contrib.contenttypes.models import ContentType
    from Tracker.models import MaterialLot, RecordEdit

    if not delivery.erp_po_number:
        return
    owed = _still_owed_on_line(delivery)
    open_lots = list(MaterialLot.all_tenants.on_delivery_line_of(delivery)  # tenant-safe: explicit tenant filter
        .select_for_update().filter(
        tenant_id=delivery.tenant_id, archived=False, status="ON_ORDER")
        .order_by("-created_at"))
    why = f"Receipt of {delivery.lot_number} corrected: {reason}"
    ct = ContentType.objects.get_for_model(MaterialLot)
    for lot in open_lots:
        if owed >= 0:
            break
        new = max(Decimal("0"), lot.quantity + owed)
        owed += lot.quantity - new
        if new == 0:
            cancel_expected_receipt(lot, user=user, reason=why)
            continue
        RecordEdit.objects.create(tenant=lot.tenant, content_type=ct, object_id=lot.id,
                                  field_name="quantity", old_value=str(lot.quantity),
                                  new_value=str(new), reason=why, edited_by=user)
        lot.quantity = lot.quantity_remaining = new
        lot.save(update_fields=["quantity", "quantity_remaining", "updated_at"])
    if owed > 0 and open_lots and open_lots[0].status == "ON_ORDER":
        # Corrected down: more is owed than is on order.
        first = open_lots[0]
        RecordEdit.objects.create(tenant=first.tenant, content_type=ct, object_id=first.id,
                                  field_name="quantity", old_value=str(first.quantity),
                                  new_value=str(first.quantity + owed), reason=why, edited_by=user)
        first.quantity = first.quantity_remaining = first.quantity + owed
        first.save(update_fields=["quantity", "quantity_remaining", "updated_at"])
    elif owed > 0:
        # Corrected down after the remainder had already arrived: nothing left on order
        # to grow, so the rest goes back on order as its own expected receipt — dropped,
        # it went unrecorded (Fable final check, plausible 2).
        record_expected_receipt(
            tenant=delivery.tenant, quantity=owed, promised_date=delivery.promised_date,
            original_promised_date=delivery.original_promised_date,
            material=delivery.material, material_type=delivery.material_type,
            unit_of_measure=delivery.unit_of_measure, supplier=delivery.supplier,
            erp_po_number=delivery.erp_po_number, erp_po_line=delivery.erp_po_line,
            erp_po_release=delivery.erp_po_release)
    delivery.refresh_from_db()
    if delivery.quantity >= (delivery.ordered_quantity or 0) and delivery.short_receipt:
        RecordEdit.objects.create(tenant=delivery.tenant, content_type=ct, object_id=delivery.id,
                                  field_name="short_receipt", old_value=delivery.short_receipt,
                                  new_value="", reason=why, edited_by=user)
        delivery.short_receipt = ""
        delivery.save(update_fields=["short_receipt", "updated_at"])


def chase_expected_receipt(lot, *, user, note: str, promised_date=None):
    """The buyer chased a late (or soon due) delivery: record what they were told, and a
    new promise if one was given. The first promise stays as it was — on-time delivery
    is judged against it."""
    from django.contrib.contenttypes.models import ContentType
    from django.utils import timezone
    from Tracker.models import MaterialLot, RecordEdit

    note = (note or "").strip()
    if not note:
        raise ValueError("Say what the supplier told you.")
    with transaction.atomic():
        locked = MaterialLot.objects.select_for_update().get(pk=lot.pk)  # tenant-safe: pk of a scoped lot
        if locked.status != "ON_ORDER":
            raise ValueError(f"Lot {locked.lot_number} has arrived — there's nothing left to chase.")
        ct = ContentType.objects.get_for_model(MaterialLot)
        update = ["chase_note", "chased_at", "updated_at"]
        if promised_date is not None and promised_date != locked.promised_date:
            RecordEdit.objects.create(
                tenant=locked.tenant, content_type=ct, object_id=locked.id, field_name="promised_date",
                old_value=str(locked.promised_date or ""), new_value=str(promised_date),
                reason=note, edited_by=user)
            if locked.original_promised_date is None:
                locked.original_promised_date = locked.promised_date
                update.append("original_promised_date")
            locked.promised_date = promised_date
            update.append("promised_date")
        RecordEdit.objects.create(
            tenant=locked.tenant, content_type=ct, object_id=locked.id, field_name="chase_note",
            old_value=locked.chase_note, new_value=note, reason="Chased", edited_by=user)
        locked.chase_note = note
        locked.chased_at = timezone.now()
        locked.save(update_fields=update)
    lot.refresh_from_db()
    return lot
