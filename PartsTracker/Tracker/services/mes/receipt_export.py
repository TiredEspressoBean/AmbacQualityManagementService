"""Receipts for the ERP — what the dock received, by PO line, to post back.

ISA-95's Level 3 → Level 4 direction: the PO is the ERP's, the receipt is ours, and the
ERP needs to hear what arrived and what passed so it can post the goods receipt and
match the invoice. The ERP here takes no feed (a person carries a sheet), so this is
that sheet: one row per delivery, with the quantities a buyer keys in.

A delivery is a lot as received (`parent_lot` null). A partial reject splits the bad
pieces into child lots, so they are counted back onto their delivery: received =
accepted + rejected + still waiting for a decision. No prices — UQMES holds none.

Posting: once a person has keyed a delivery into the ERP, it is marked posted
(`mark_posted`), with the numbers that were posted. Only a delivery whose decision is
final can be — posting one still under inspection would put numbers in the ERP that
the decision may change. Each row carries its ERP status: ready to post, awaiting a
decision, posted, or changed since posted (a reject or recount after posting).
"""
from __future__ import annotations

import io
from decimal import Decimal

from Tracker.models import lot_status_meaning
from Tracker.services.core.clock import plant_datetime, plant_tz

COLUMNS = [
    "PO Number", "PO Line", "PO Release", "Received", "Item", "Item Name", "Supplier",
    "Our Lot", "Supplier Lot", "Unit", "Ordered", "Received Qty", "Accepted",
    "Rejected", "Awaiting Decision", "Short Delivery", "Decision", "ERP Status",
]

READY, NOT_READY, POSTED, CHANGED = "Ready to post", "Awaiting decision", "Posted", "Changed since posted"

# Awaiting a decision: still at the dock (MaterialLot.is_at_dock). A lot held after it
# was accepted reads as accepted — its receipt was decided.
_SHORT = {"BACKORDERED": "More coming", "CLOSED": "That's all"}


def _family(lot, by_parent):
    """The lot and every lot split off it."""
    out, todo = [], [lot]
    while todo:
        cur = todo.pop()
        out.append(cur)
        todo.extend(by_parent.get(cur.id, ()))
    return out


def _snapshot(row) -> dict:
    """What posting records: the quantities a buyer keyed in."""
    return {k: str(row[k]) for k in ("Received Qty", "Accepted", "Rejected")}


def receipt_rows(tenant, start, end, *, with_po_only: bool = False,
                 unposted_only: bool = False) -> list[dict]:
    """One row per delivery received from `start` to `end` (inclusive), oldest first.
    `unposted_only` leaves out deliveries posted with the numbers they still have."""
    from Tracker.models import MaterialLot

    tz = plant_tz(tenant)   # a posting's date is the plant's day
    deliveries = list(
        MaterialLot.objects.filter(  # tenant-safe: explicit tenant filter
            tenant=tenant, archived=False, parent_lot__isnull=True, holds_cores=False,
            received_date__gte=start, received_date__lte=end)
        .received_here()   # opening balances aren't receipts (the ERP holds them)
        .exclude(status__in=lot_status_meaning.NEVER_HERE)
        .select_related("material", "material_type", "supplier", "erp_posted_by")
        .order_by("received_date", "erp_po_number", "erp_po_line", "erp_po_release", "lot_number"))
    if with_po_only:
        deliveries = [d for d in deliveries if d.erp_po_number]

    # Every descendant of these deliveries, in one pass per level.
    by_parent: dict = {}
    frontier = [d.id for d in deliveries]
    while frontier:
        kids = list(MaterialLot.objects.filter(  # tenant-safe: explicit tenant filter
            tenant=tenant, parent_lot_id__in=frontier).only(
            "id", "parent_lot_id", "status", "quantity"))
        for k in kids:
            by_parent.setdefault(k.parent_lot_id, []).append(k)
        frontier = [k.id for k in kids]

    # Rejected is the receiving outcome (supplier_scorecard.piece_rejected), not where a
    # piece is now: accepted stock scrapped later, not the supplier's doing, was accepted.
    # The sheet records what was TAKEN INTO STOCK, so a use-as-is concession is accepted
    # here (the scorecard still counts it against the supplier).
    from Tracker.services.qms.supplier_scorecard import piece_rejected
    family_ids = [d.id for d in deliveries] + [k.id for kids in by_parent.values() for k in kids]
    rejected_ids = set(MaterialLot.objects.filter(  # tenant-safe: explicit tenant filter
        tenant=tenant, pk__in=family_ids).filter(
            piece_rejected(concession_is_reject=False)).values_list("pk", flat=True))

    rows = []
    for d in deliveries:
        # Each lot in the family owns what it was received or split with, less what was
        # split off it in turn (a split lowers what's left, not the quantity), and that
        # share counts as its receiving outcome says. Used-up stock was accepted stock.
        accepted = rejected = pending = Decimal("0")
        for piece in _family(d, by_parent):
            share = piece.quantity - sum((k.quantity for k in by_parent.get(piece.id, ())),
                                         Decimal("0"))
            if piece.id in rejected_ids:
                rejected += share
            elif piece.is_at_dock:
                pending += share
            else:
                accepted += share
        decision = ("Awaiting decision" if pending == d.quantity
                    else "Rejected" if rejected == d.quantity
                    else "Partly rejected" if rejected > 0
                    else "Part awaiting decision" if pending > 0
                    else "Accepted")
        item = d.material or d.material_type
        row = {
            "PO Number": d.erp_po_number, "PO Line": d.erp_po_line,
            "PO Release": d.erp_po_release,
            "Received": d.received_date,
            "Item": (getattr(d.material, "part_number", "") if d.material_id
                     else getattr(d.material_type, "ERP_id", "") if d.material_type_id else "") or "",
            "Item Name": item.name if item is not None else d.material_description,
            "Supplier": d.supplier.name if d.supplier_id else "",
            "Our Lot": d.lot_number, "Supplier Lot": d.supplier_lot_number,
            "Unit": d.unit_of_measure,
            "Ordered": d.ordered_quantity if d.ordered_quantity is not None else d.quantity,
            "Received Qty": d.quantity, "Accepted": accepted, "Rejected": rejected,
            "Awaiting Decision": pending,
            "Short Delivery": _SHORT.get(d.short_receipt, ""),
            "Decision": decision,
            "lot_id": str(d.id),
        }
        if d.erp_posted_at is None:
            status = NOT_READY if pending > 0 else READY
        else:
            status = POSTED if d.erp_posted_snapshot == _snapshot(row) else CHANGED
        row["ERP Status"] = (f"{POSTED} {plant_datetime(d.erp_posted_at, tz=tz):%Y-%m-%d}"
                             if status == POSTED else status)
        row["erp_status"] = status
        if unposted_only and status == POSTED:
            continue
        rows.append(row)
    return rows


def mark_posted(tenant, lot_ids, *, user) -> int:
    """Record that these deliveries were keyed into the ERP, with the numbers posted.
    Deliveries still awaiting a decision are skipped (their numbers aren't final); a
    delivery changed since it was posted is re-marked with its new numbers. Returns how
    many were marked."""
    from django.utils import timezone
    from Tracker.models import MaterialLot

    lots = {str(l.id): l for l in MaterialLot.objects.filter(  # tenant-safe: explicit tenant filter
        tenant=tenant, id__in=list(lot_ids), parent_lot__isnull=True)}
    if not lots:
        return 0
    dates = [l.received_date for l in lots.values() if l.received_date]
    if not dates:
        return 0
    now, marked = timezone.now(), 0
    for row in receipt_rows(tenant, min(dates), max(dates)):
        lot = lots.get(row["lot_id"])
        if lot is None or row["erp_status"] not in (READY, CHANGED):
            continue
        lot.erp_posted_at, lot.erp_posted_by = now, user
        lot.erp_posted_snapshot = _snapshot(row)
        lot.save(update_fields=["erp_posted_at", "erp_posted_by", "erp_posted_snapshot",
                                "updated_at"])
        marked += 1
    return marked


def unmark_posted(tenant, lot_id, *, user, reason: str):
    """A delivery marked posted to the ERP by mistake: take the mark off, so it returns
    to the next receipts sheet (user decision 2026-10-26, Corrections #30). The mark it
    had and the reason are kept as an edit of `erp_posted_at`.

    Raises ValueError for a delivery that isn't marked posted, or no reason."""
    from django.contrib.contenttypes.models import ContentType
    from django.db import transaction
    from Tracker.models import MaterialLot, RecordEdit

    reason = (reason or "").strip()
    if not reason:
        raise ValueError("Say why the delivery is being unmarked")
    with transaction.atomic():
        lot = (MaterialLot.objects.select_for_update()  # tenant-safe: explicit tenant filter
               .filter(tenant=tenant, id=lot_id).first())
        if lot is None or lot.erp_posted_at is None:
            raise ValueError("That delivery isn't marked posted.")
        who = lot.erp_posted_by.get_full_name() if lot.erp_posted_by_id else ""
        RecordEdit.objects.create(
            tenant=tenant, content_type=ContentType.objects.get_for_model(MaterialLot),
            object_id=lot.id, field_name="erp_posted_at",
            old_value=f"{plant_datetime(lot.erp_posted_at, tenant):%Y-%m-%d %H:%M}{f' by {who}' if who else ''}",
            new_value="", reason=reason, edited_by=user)
        lot.erp_posted_at, lot.erp_posted_by, lot.erp_posted_snapshot = None, None, None
        lot.save(update_fields=["erp_posted_at", "erp_posted_by", "erp_posted_snapshot",
                                "updated_at"])
    return lot


def receipts_workbook(tenant, start, end, *, with_po_only: bool = False,
                      unposted_only: bool = False) -> bytes:
    """The rows as an .xlsx: a sheet of receipts, and a note on what it is."""
    from openpyxl import Workbook
    from openpyxl.styles import Font
    from Tracker.services.spreadsheet_safety import write_cell
    from Tracker.services.template_generator import HEADER_FILL, HEADER_FONT

    rows = receipt_rows(tenant, start, end, with_po_only=with_po_only,
                        unposted_only=unposted_only)
    wb = Workbook()
    ws = wb.active
    ws.title = "Receipts"
    for c, name in enumerate(COLUMNS, start=1):
        cell = ws.cell(row=1, column=c, value=name)
        cell.fill, cell.font = HEADER_FILL, HEADER_FONT
        ws.column_dimensions[cell.column_letter].width = max(len(name), 12) + 2
    for r, row in enumerate(rows, start=2):
        for c, name in enumerate(COLUMNS, start=1):
            value = row[name]
            write_cell(ws, r, c, float(value) if isinstance(value, Decimal) else value)
    ws.freeze_panes = "A2"

    about = wb.create_sheet("About")
    lines = [
        (f"Receipts {start:%d %b %Y} – {end:%d %b %Y}", Font(size=13, bold=True)),
        ("What the dock received, one row per delivery, for posting the goods receipts in "
         "the ERP. Received Qty = Accepted + Rejected + Awaiting Decision.", None),
        ("Awaiting Decision is still under inspection or held: post it once decided, or as "
         "your ERP posts quality-inspection stock.", None),
        ("Short Delivery is the clerk's reading of the packing slip. 'That's all' means "
         "UQMES expects nothing more on the line; closing the PO line is done in the ERP.", None),
        ("Rows with no PO Number were received without one (a walk-in).", None),
        ("ERP Status: 'Ready to post' — key it in, then mark it posted in UQMES. 'Awaiting "
         "decision' — not final yet. 'Changed since posted' — its numbers moved after it "
         "was posted (a later reject, a recount): correct it in the ERP.", None),
    ]
    for i, (text, font) in enumerate(lines, start=1):
        cell = about.cell(row=i, column=1, value=text)
        if font:
            cell.font = font
    about.column_dimensions["A"].width = 110
    out = io.BytesIO()
    wb.save(out)
    return out.getvalue()
