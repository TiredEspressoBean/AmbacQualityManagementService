"""Stock on hand — the opening balance of each lot, typed up at go-live.

Current balances only, no history: each row is a lot that is on the shelf today.
By default it is already accepted, so it is created ACCEPTED directly, not routed
through receiving (`route_received_lot`), whose inspection plans would put holds on
stock that was inspected long before UQMES existed.

**Needs inspection: Yes** is stock that isn't cleared to use (held for a decision at
go-live): it is created as a fresh receipt and routed as if it had just come off the
truck — its inspection plan, and any paperwork or supplier hold the item's settings
give (user ruling 2026-11-18). A Yes row for an item with no plan is refused: it would
go straight to stock. Rejected stock waiting to go back isn't loaded.

- **Matched on lot number.** Re-uploading the sheet updates a lot it created, as
  long as nothing has been drawn from it yet. A lot already in use is left alone —
  its balance is UQMES's now, and is adjusted on the lot's page.
- **Items match as the expected-receipts import matches them** (`resolve_item`),
  so the two sheets agree about what "SHIM-0.010" is.
- **No PO reference.** An opening lot carries none: a later expected-receipts
  import of that PO line would find it and report it already received.
"""
from __future__ import annotations

from decimal import Decimal, InvalidOperation

from Tracker.services.csv_utils import ambiguous_day_month, parse_date
from Tracker.services.mes.expected_receipt_import import _resolve_supplier, _text, resolve_item

CREATED, UPDATED, UNCHANGED, IN_USE, ERROR = "CREATED", "UPDATED", "UNCHANGED", "IN_USE", "ERROR"

# Template columns, in order. `*` marks the required ones (stripped when matching).
TEMPLATE_COLUMNS = ["Lot Number*", "Item*", "Quantity*", "Unit", "Location", "Received Date",
                    "Supplier", "Supplier Lot Number", "Heat Number", "Manufacture Date",
                    "Expiration Date", "Owner", "Needs Inspection"]
COLUMN_HELP = {
    "Lot Number*": "The number on the lot's label. Unique: one row per lot.",
    "Item*": "A material's part number, or a buyable part type's ERP id (or exact name).",
    "Quantity*": "What is on the shelf now, in the item's stock unit.",
    "Unit": "Blank takes the material's unit of measure (EA otherwise).",
    "Location": "Where it is kept. A managed storage location's name, or free text.",
    "Received Date": "Blank means today.",
    "Supplier": "The company it was bought from, by exact name.",
    "Expiration Date": "Use-by date from the supplier, if any. Starts the lot's shelf-life clock.",
    "Owner": "Only for customer property (a customer's free-issue stock): the customer's name.",
    "Needs Inspection": ("Yes for stock that isn't cleared to use: it arrives as a fresh receipt "
                         "and goes through the item's inspection plan, with any CoC, heat-number "
                         "or supplier hold the item requires. Blank means on the shelf, accepted."),
}

# Normalized header -> row key.
FIELD_MAP = {
    "lot_number": "lot_number", "lot": "lot_number", "lot_#": "lot_number",
    "item": "item", "part_number": "item", "material": "item", "part": "item",
    "quantity": "quantity", "qty": "quantity", "on_hand": "quantity",
    "unit": "unit", "uom": "unit", "unit_of_measure": "unit",
    "location": "location", "storage_location": "location", "bin": "location",
    "received_date": "received_date", "received": "received_date",
    "supplier": "supplier", "vendor": "supplier",
    "supplier_lot_number": "supplier_lot_number", "supplier_lot": "supplier_lot_number",
    "heat_number": "heat_number", "heat": "heat_number",
    "manufacture_date": "manufacture_date",
    "expiration_date": "expiration_date", "expiry": "expiration_date", "use_by": "expiration_date",
    "owner": "owner",
    "needs_inspection": "needs_inspection", "inspect": "needs_inspection",
    "needs_inspection?": "needs_inspection",
}

_YES = {"yes", "y", "true", "1", "x"}
_NO = {"", "no", "n", "false", "0"}


def _date(row, key, what):
    raw = row.get(key)
    if raw in (None, ""):
        return None
    parsed = parse_date(raw)
    if parsed is None:
        raise ValueError(f"{what} '{_text(raw)}' isn't a date")
    return parsed.date() if hasattr(parsed, "date") else parsed


def _owner(tenant, text):
    company = _resolve_supplier(tenant, text)
    if company is not None and not company.is_customer:
        raise ValueError(f"'{company.name}' isn't set up as a customer, so it can't own stock")
    return company


def _read(tenant, row) -> dict:
    """The lot's fields from one row, or ValueError naming what's wrong."""
    from Tracker.services.core.clock import tenant_today

    lot_number = _text(row.get("lot_number"))
    if not lot_number:
        raise ValueError("No lot number")
    material, part_type = resolve_item(tenant, _text(row.get("item")))
    try:
        quantity = Decimal(_text(row.get("quantity")))
    except InvalidOperation:
        raise ValueError(f"Quantity '{_text(row.get('quantity'))}' isn't a number")
    if quantity <= 0:
        raise ValueError("Quantity must be more than zero — leave a used-up lot off the sheet")
    flag = _text(row.get("needs_inspection")).lower()
    if flag not in _YES | _NO:
        raise ValueError(f"Needs inspection is Yes or blank, not '{_text(row.get('needs_inspection'))}'")
    needs_inspection = flag in _YES
    if needs_inspection:
        from Tracker.services.qms.receiving_inspection import resolve_receiving_step
        if resolve_receiving_step(material or part_type) is None:
            raise ValueError(f"{_text(row.get('item'))} has no inspection plan, so it would go "
                             "straight to stock. Give it a plan, or leave Needs inspection blank")
    return {
        "needs_inspection": needs_inspection,
        "lot_number": lot_number,
        "material": material,
        "material_type": part_type,
        "quantity": quantity,
        "unit_of_measure": (_text(row.get("unit"))
                            or getattr(material, "unit_of_measure", "") or "EA"),
        # A location the sheet names that UQMES doesn't have yet is created: the opening
        # balance is where the stock IS, and the list is set up from it.
        "location": (_resolve_location(tenant, _text(row.get("location")))
                     if _text(row.get("location")) else None),
        # Blank = not given: today for a new lot (in _apply), and left alone on an
        # existing one — a re-upload re-dated every lot (supply round 1, S16).
        "received_date": _date(row, "received_date", "Received date"),
        "supplier": _resolve_supplier(tenant, _text(row.get("supplier"))),
        "supplier_lot_number": _text(row.get("supplier_lot_number")),
        "heat_number": _text(row.get("heat_number")),
        "manufacture_date": _date(row, "manufacture_date", "Manufacture date"),
        "expiration_date": _date(row, "expiration_date", "Expiration date"),
        "owner": _owner(tenant, _text(row.get("owner"))),
    }


def _resolve_location(tenant, name: str):
    from Tracker.services.mes.locations import resolve_location
    return resolve_location(tenant, name, create=True)


def _apply(tenant, fields: dict, user=None) -> str:
    from django.db import IntegrityError, transaction
    from Tracker.models import MaterialLot
    from Tracker.services.life_tracking.shelf_life import attach_shelf_life

    needs_inspection = fields.pop("needs_inspection", False)
    # The live lot (a deleted one isn't stock); a deleted lot keeps its number, so it's
    # named rather than silently "updated" out of sight.
    same_number = MaterialLot.objects.filter(  # tenant-safe: explicit tenant filter
        tenant=tenant, lot_number__iexact=fields["lot_number"])
    existing = same_number.filter(archived=False).first()
    if existing is None and same_number.filter(archived=True).exists():
        raise ValueError(f"Lot number '{fields['lot_number']}' belongs to a deleted lot — "
                         "restore it on its page, or give this lot another number")
    if fields.get("received_date") is None:
        if existing is None:
            from Tracker.services.core.clock import tenant_today
            fields = {**fields, "received_date": tenant_today(tenant)}
        else:
            fields = {k: v for k, v in fields.items() if k != "received_date"}
    if existing is not None:
        # A blank date on a re-upload is "not given", as a blank received date is (S16):
        # an expiry the system filled in (shelf life) read as changed to blank, and the
        # row was refused (inventory hunt 2026-12-08 #13).
        fields = {k: v for k, v in fields.items()
                  if not (k in ("manufacture_date", "expiration_date") and v is None)}
    if existing is None:
        try:
            with transaction.atomic():
                if needs_inspection:
                    # A fresh receipt, routed as one off the truck: its inspection plan,
                    # and any hold the item's settings give (shelf life attached there).
                    from Tracker.services.qms.receiving_inspection import route_received_lot
                    lot = MaterialLot.objects.create(
                        tenant=tenant, status="RECEIVED",
                        quantity_remaining=fields["quantity"], **fields)
                    route_received_lot(lot, user)
                else:
                    lot = MaterialLot.objects.create(
                        tenant=tenant, status="ACCEPTED",
                        quantity_remaining=fields["quantity"], **fields)
                    attach_shelf_life(lot)
        except IntegrityError:
            raise ValueError(f"Lot number '{fields['lot_number']}' is already taken")
        return CREATED

    # An opening lot this sheet made, still untouched, follows the sheet. Anything
    # else — drawn from, received (a Needs inspection lot is), on order — is UQMES's
    # record now.
    untouched = (existing.status == "ACCEPTED" and not existing.erp_po_number
                 and existing.quantity_remaining == existing.quantity)
    changes = {k: v for k, v in fields.items()
               if k != "lot_number" and getattr(existing, k) != v}
    if not changes:
        # The row says what was loaded: unchanged, wherever the lot has gone since —
        # inspected, used (user ruling 2026-12-21).
        return UNCHANGED
    if needs_inspection and existing.status == "ACCEPTED":
        # Inspection is decided when the lot is first loaded, not by a re-upload.
        raise ValueError("Already loaded as accepted stock; to stop it being used, "
                         "place a hold on the lot's page")
    if not untouched:
        return IN_USE
    if "expiration_date" in changes or "manufacture_date" in changes:
        raise ValueError("Its shelf life is already running; change the dates on the lot's page")
    for k, v in changes.items():
        setattr(existing, k, v)
    if "quantity" in changes:
        existing.quantity_remaining = changes["quantity"]
    existing.save()
    return UPDATED


def import_stock_rows(*, tenant, rows: list[dict], user=None) -> dict:
    """Apply parsed rows (keys as `FIELD_MAP` maps them) as opening-balance lots. A bad
    row is reported and skipped. Returns counts plus a per-row report."""
    counts = {CREATED: 0, UPDATED: 0, UNCHANGED: 0, IN_USE: 0, ERROR: 0}
    report = []
    # One lot number twice in a sheet: refused, every row of it, naming them (user ruling
    # 2026-12-08) — the last row silently won before.
    seen: dict = {}
    for n, row in enumerate(rows, start=1):
        number = _text(row.get("lot_number")).upper()
        if number:
            seen.setdefault(number, []).append(n)
    repeated = {k: v for k, v in seen.items() if len(v) > 1}
    for n, row in enumerate(rows, start=1):
        if not any(_text(v) for v in row.values()):
            continue  # a blank line in the sheet
        entry = {"row": n, "lot_number": _text(row.get("lot_number")), "detail": ""}
        dupes = repeated.get(entry["lot_number"].upper())
        if dupes:
            entry["outcome"] = ERROR
            entry["detail"] = (f"Lot number {entry['lot_number']} is on rows "
                               f"{', '.join(map(str, dupes[:-1]))} and {dupes[-1]} — one row per lot")
            counts[ERROR] += 1
            report.append(entry)
            continue
        try:
            entry["outcome"] = _apply(tenant, _read(tenant, row), user)
            if entry["outcome"] == IN_USE:
                entry["detail"] = "Already in use in UQMES — left alone"
            else:
                odd = [k.replace("_", " ") for k in ("received_date", "manufacture_date", "expiration_date")
                       if ambiguous_day_month(row.get(k))]
                if odd:
                    entry["detail"] = (f"Read the {', '.join(odd)} month first (03/04 is 4 March). "
                                       f"If that's wrong, write dates as YYYY-MM-DD.")
        except ValueError as e:
            entry["outcome"], entry["detail"] = ERROR, str(e)
        counts[entry["outcome"]] += 1
        report.append(entry)
    return {
        "created": counts[CREATED], "updated": counts[UPDATED],
        "unchanged": counts[UNCHANGED], "in_use": counts[IN_USE],
        "errors": counts[ERROR], "rows": report,
    }
