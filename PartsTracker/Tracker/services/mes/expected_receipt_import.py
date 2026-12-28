"""Expected-receipts import — open purchase-order lines, typed up from the ERP.

The ERP can't send anything to UQMES; a person copies the open PO lines into a sheet
and uploads it. So the import is shaped for that:

- **Matched on (PO number, line).** Re-uploading the same sheet — or next week's,
  which repeats most of this week's lines — updates rather than duplicates.
- **Mirrors the ERP's open lines.** The PO line is the ERP's; the sheet is its word.
  A line missing from it means nothing (a typed sheet is never complete), and a line
  received before but shown open again is expected again, flagged. See
  `material_lot.upsert_expected_receipt`.
- **Row by row.** A bad row is reported and skipped; the rest still land. One typo
  should not throw away the other ninety lines someone just keyed in.
- **Items by the number a buyer types:** a material's part number or a part type's
  ERP id, falling back to the exact name.
"""
from __future__ import annotations

import csv
import io
from decimal import Decimal, InvalidOperation

from Tracker.services.core.clock import plant_datetime
from Tracker.services.csv_utils import ambiguous_day_month, parse_date, parse_file
from Tracker.services.mes import material_lot as lot_svc

# Template columns, in order. `*` marks the required ones (stripped when matching).
# "Open Quantity": what is still to come on the line, as the ERP's open-PO report shows
# it — a line partly received carries only the rest. (Its ordered total would reset a
# back-ordered remainder to the full order on re-import.)
# "Release": the scheduled delivery on the line (blank is release 1) — PO + line + release
# is one expected delivery.
TEMPLATE_COLUMNS = ["PO Number*", "PO Line*", "Release", "Item*", "Open Quantity*",
                    "Promised Date*", "Supplier", "Unit"]

# Normalized header -> row key. Common spellings of the same column are accepted.
FIELD_MAP = {
    "po_number": "po", "po": "po", "po_#": "po", "erp_po_number": "po",
    "po_line": "line", "line": "line", "line_#": "line", "erp_po_line": "line",
    "release": "release", "po_release": "release", "release_#": "release",
    "erp_po_release": "release", "schedule_line": "release",
    "item": "item", "part_number": "item", "material": "item", "part": "item",
    "quantity": "quantity", "qty": "quantity", "open_quantity": "quantity",
    "promised_date": "promised", "promised": "promised", "due_date": "promised",
    "supplier": "supplier", "vendor": "supplier",
    "unit": "unit", "uom": "unit", "unit_of_measure": "unit",
}


def template_csv() -> str:
    buf = io.StringIO()
    w = csv.writer(buf)
    # The header only: a sample row left in loads as a real PO line. `*` marks a
    # required column.
    w.writerow(TEMPLATE_COLUMNS)
    return "﻿" + buf.getvalue()  # BOM so Excel opens it as UTF-8


def _text(value) -> str:
    """A cell as text. Excel hands a PO line of 10 back as 10.0."""
    if value is None:
        return ""
    if isinstance(value, float) and value.is_integer():
        return str(int(value))
    return str(value).strip()


# What stock (a lot) can be OF: an active material, or a part type we buy. A shop's own
# made parts are units (Parts), not lots; returned cores are a lot of their own kind. The
# one rule resolve_item reads, and the master workbook's export of lots.
STOCK_MATERIAL = {"is_active": True, "archived": False}
# A live, current part type we buy (resolve_item's active_current, spelled as fields so
# the lot export filters the same way): a deleted part type's lots exported, then failed
# to load back.
STOCK_PART_TYPE = {"can_buy": True, "archived": False, "is_current_version": True}


def stock_item_lots(lots):
    """`lots` (MaterialLots) of a stock item (STOCK_MATERIAL / STOCK_PART_TYPE) — the
    ones an import can name again."""
    from django.db.models import Q
    return lots.filter(Q(**{f"material__{k}": v for k, v in STOCK_MATERIAL.items()})
                       | Q(**{f"material_type__{k}": v for k, v in STOCK_PART_TYPE.items()}))


def resolve_item(tenant, text: str):
    """(material, part_type) for what a buyer typed — exactly one set — or ValueError."""
    from Tracker.models import Material, PartTypes

    text = (text or "").strip()
    if not text:
        raise ValueError("No item given")
    mats = Material.objects.filter(tenant=tenant, **STOCK_MATERIAL)  # tenant-safe: explicit tenant filter
    pts = PartTypes.objects.active_current().filter(  # tenant-safe: explicit tenant filter
        tenant=tenant, **STOCK_PART_TYPE)
    mat = list(mats.filter(part_number__iexact=text)[:2]) or list(mats.filter(name__iexact=text)[:2])
    pt = list(pts.filter(ERP_id__iexact=text)[:2]) or list(pts.filter(name__iexact=text)[:2])
    if len(mat) + len(pt) == 0:
        raise ValueError(f"No material or buyable part '{text}'")
    if len(mat) + len(pt) > 1:
        raise ValueError(f"'{text}' matches more than one item — use its part number")
    return (mat[0], None) if mat else (None, pt[0])


def _resolve_supplier(tenant, text: str):
    from Tracker.services.core.companies import company_by_name
    return company_by_name(tenant, text)


def _reopened_note(tenant, po, line, quantity, release="") -> str:
    """Why a received delivery is on order again — so whoever typed the sheet can tell a
    replacement or a re-release from an ERP that hadn't caught up."""
    from django.contrib.contenttypes.models import ContentType
    from Tracker.models import MaterialLot, RecordEdit
    on_line = MaterialLot.objects.on_delivery_line(po, line, release).filter(  # tenant-safe: explicit tenant filter
        tenant=tenant, archived=False)
    from Tracker.models.mes_standard import normalize_po_release
    release = normalize_po_release(release)
    line = f"{line} release {release}" if release else line   # as the messages say it
    cancelled = on_line.filter(status="CANCELLED").order_by("-updated_at").first()
    if cancelled is not None:
        edit = (RecordEdit.objects.filter(  # tenant-safe: explicit tenant filter
            tenant=tenant, content_type=ContentType.objects.get_for_model(MaterialLot),
            object_id=cancelled.id, field_name="status", new_value="CANCELLED")
            .select_related("edited_by").order_by("-edited_at").first())
        who = ""
        if edit is not None:
            name = edit.edited_by.display_name if edit.edited_by_id else "someone"
            who = f" on {plant_datetime(edit.edited_at, tenant):%d %b %Y} by {name}"
        return (f"Line {line} was cancelled{who}; expected again because the sheet still "
                f"shows {quantity:g} open. If the ERP has cancelled it, cancel this one too.")
    last = on_line.filter(received_date__isnull=False).order_by("-received_date").first()
    when = f" on {last.received_date:%d %b %Y} (lot {last.lot_number})" if last else ""
    return (f"Line {line} was received{when}; expecting {quantity:g} more because the sheet "
            f"shows it open. If the ERP hasn't caught up, cancel this expected receipt.")


def import_expected_receipts(*, tenant, file, filename: str) -> dict:
    """Parse and apply a sheet of open PO lines. Returns the per-row report the
    `ExpectedReceiptImportResultSerializer` describes. Raises ValueError only for a file
    that can't be read at all."""
    rows, _headers = parse_file(file, filename, field_map=FIELD_MAP)
    return import_expected_rows(tenant=tenant, rows=rows)


def import_expected_rows(*, tenant, rows: list[dict]) -> dict:
    """Apply already-parsed rows (keys as `FIELD_MAP` maps them). The master migration
    workbook's "On order" sheet comes in this way, its sheet parsed with the rest."""
    from Tracker.models.mes_standard import normalize_po_release
    report = []
    counts = {lot_svc.IMPORT_CREATED: 0, lot_svc.IMPORT_UPDATED: 0,
              lot_svc.IMPORT_UNCHANGED: 0, lot_svc.IMPORT_REOPENED: 0, "ERROR": 0}

    def key(row):
        # The one delivery key (PO, line and release in any case), as matching reads it.
        from Tracker.models.mes_standard import delivery_key
        return delivery_key(_text(row.get("po")), _text(row.get("line")), _text(row.get("release")))

    # One delivery twice in one file: every row of it refused, naming them — never the
    # last row winning (user decision 2026-12-21).
    seen: dict = {}
    for n, row in enumerate(rows, start=1):
        if any(_text(v) for v in row.values()) and _text(row.get("po")) and _text(row.get("line")):
            seen.setdefault(key(row), []).append(n)
    repeated = {k: v for k, v in seen.items() if len(v) > 1}

    for n, row in enumerate(rows, start=1):
        po, line = _text(row.get("po")), _text(row.get("line"))
        release = normalize_po_release(_text(row.get("release")))
        if not any(_text(v) for v in row.values()):
            continue  # a blank line in the sheet
        entry = {"row": n, "erp_po_number": po, "erp_po_line": line, "erp_po_release": release,
                 "lot_number": None, "lot_id": None, "detail": ""}
        try:
            others = repeated.get(key(row))
            if others:
                raise ValueError(
                    f"{lot_svc.delivery_label(po, line, release)} is on rows "
                    f"{', '.join(str(r) for r in others)} — one delivery, one row. Give each "
                    "scheduled delivery its own Release.")
            material, part_type = resolve_item(tenant, _text(row.get("item")))
            from Tracker.services.csv_utils import parse_finite_decimal
            quantity = parse_finite_decimal(_text(row.get("quantity")), "Quantity")
            promised = parse_date(row.get("promised"))
            if promised is None:
                raise ValueError("No promised date, or not a date")
            entry_date = promised.date() if hasattr(promised, "date") else promised
            lot, outcome = lot_svc.upsert_expected_receipt(
                tenant=tenant, erp_po_number=po, erp_po_line=line, quantity=quantity,
                promised_date=promised.date() if hasattr(promised, "date") else promised,
                material=material, material_type=part_type,
                supplier=_resolve_supplier(tenant, _text(row.get("supplier"))),
                unit_of_measure=_text(row.get("unit")), erp_po_release=release)
            entry["outcome"] = outcome
            entry["lot_number"] = lot.lot_number if lot else None
            entry["lot_id"] = str(lot.id) if lot else None
            if outcome == lot_svc.IMPORT_REOPENED:
                entry["detail"] = _reopened_note(tenant, po, line, quantity, release)
            elif ambiguous_day_month(row.get("promised")):
                # 03/04 reads as March 4th (month first); said, so a day-first sheet
                # isn't swapped silently.
                entry["detail"] = (f"Promised date read as {entry_date:%d %b %Y} (month first). "
                                   f"If that's wrong, write dates as YYYY-MM-DD.")
        except ValueError as e:
            entry["outcome"] = "ERROR"
            entry["detail"] = str(e)
        counts[entry["outcome"]] += 1
        report.append(entry)
    return {
        "created": counts[lot_svc.IMPORT_CREATED],
        "updated": counts[lot_svc.IMPORT_UPDATED],
        "unchanged": counts[lot_svc.IMPORT_UNCHANGED],
        "reopened": counts[lot_svc.IMPORT_REOPENED],
        "errors": counts["ERROR"],
        "rows": report,
    }
