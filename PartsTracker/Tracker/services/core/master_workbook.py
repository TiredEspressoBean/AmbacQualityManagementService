"""The master migration workbook — a new plant's data, one sheet per table, loaded at once.

Design: Documents/WORKBOOK_IMPORT_EXPORT_DESIGN.md. A conductor over the per-table
imports, not a second importer: each sheet runs through the import its own table
already has (the viewset's `CSVImportMixin` path, grouped imports included — a BOM's
lines, a ruleset's rules land together), or, for the few tables whose import is a
service, through that service.

- **In load order.** `SHEETS` is ordered so every sheet's rows name things an earlier
  sheet made. All of it runs in ONE transaction, so a part type created on the Part
  Types sheet is there for the BOMs sheet to name.
- **Dry run first.** The same run, rolled back at the end: every row's outcome and
  every error, before anything is kept.
- **All or nothing.** A real load keeps nothing unless every row of every sheet
  loaded. A half-loaded migration is worse than none — the next upload would be
  fixing a database rather than a spreadsheet.
- **Re-uploadable.** Every sheet upserts on its table's natural key, so the analyst
  fixes the workbook and uploads it again; versioned rows version, nothing is deleted.

Processes and steps are not on it: a routing is a flow, authored in the process
editor, before the workbook's work orders (which name their process) are loaded.
"""
from __future__ import annotations

import io
from dataclasses import dataclass, field

from django.db import transaction
from django.utils.module_loading import import_string

# The most rows one workbook may carry, all sheets together. Larger: split it.
MAX_WORKBOOK_ROWS = 20_000


@dataclass(frozen=True)
class Sheet:
    title: str          # the sheet's name in the workbook (Excel allows 31 characters)
    about: str          # one line for the Read me sheet
    viewset: str = ""   # dotted path of the viewset whose import this sheet runs
    service: str = ""   # or: a service-run sheet ('users', 'stock', 'on_order')
    perms: tuple = field(default_factory=tuple)  # a service sheet's permissions


_VS = "Tracker.viewsets."
SHEETS: tuple[Sheet, ...] = (
    Sheet("Users", "Everyone who will sign in. Loaded without invitations: at go-live, "
          "'Invite everyone not yet invited' on User Management sends them all.",
          service="users", perms=("add_user", "change_user")),
    Sheet("Companies", "Customers and suppliers.", _VS + "core.CompanyViewSet"),
    Sheet("External Contacts", "People at those companies who get notifications.",
          _VS + "notifications.ExternalContactViewSet"),
    Sheet("Storage Locations", "Where stock is kept, if you keep a managed list.",
          _VS + "mes_standard.StorageLocationViewSet"),
    Sheet("Part Types", "Every part number you make, buy or repair.",
          _VS + "mes_lite.PartTypeViewSet"),
    Sheet("Materials", "Bulk materials and consumables bought by quantity.",
          _VS + "mes_standard.MaterialViewSet"),
    Sheet("BOMs", "Bill-of-material lines, one row per line. Each BOM loads as a draft.",
          _VS + "mes_standard.BOMLineViewSet"),
    Sheet("Equipment Types", "Kinds of machine and gauge.", _VS + "mes_lite.EquipmentTypeViewSet"),
    Sheet("Equipment", "Each machine and gauge.", _VS + "mes_lite.EquipmentViewSet"),
    Sheet("Tooling", "Fixtures and tools.", _VS + "scheduling.FixtureViewSet"),
    Sheet("Work Centers", "Groups of machines or people that work is scheduled on.",
          _VS + "mes_standard.WorkCenterViewSet"),
    Sheet("Shifts", "Shift patterns.", _VS + "mes_standard.ShiftViewSet"),
    Sheet("Plant Closures", "Holidays and shutdowns.",
          _VS + "scheduling.PlantCalendarExceptionViewSet"),
    Sheet("Changeovers", "Changeover times between part types on a work center.",
          _VS + "scheduling_setup.WorkCenterChangeoverViewSet"),
    Sheet("Step Timings", "Standard times per step (the steps must already exist).",
          _VS + "scheduling_setup.StepTimingViewSet"),
    Sheet("Machine Eligibility", "Which machines can run which step.",
          _VS + "scheduling_setup.StepEquipmentAffinityViewSet"),
    Sheet("Measurements", "What is measured at each step, with limits.",
          _VS + "qms.MeasurementsDefinitionViewSet"),
    Sheet("Sampling Rules", "Sampling rule sets and their rules.", _VS + "qms.SamplingRuleViewSet"),
    Sheet("Error Types", "The defect catalogue.", _VS + "qms.ErrorTypeViewSet"),
    Sheet("Repair Codes", "Reman repair codes.", _VS + "reman.RepairCodeViewSet"),
    Sheet("Life Limits", "Life-limit definitions (hours, cycles, calendar).",
          _VS + "life_tracking.LifeLimitDefinitionViewSet"),
    Sheet("Part Type Life Limits", "Which life limits apply to which part type.",
          _VS + "life_tracking.PartTypeLifeLimitViewSet"),
    Sheet("Order Milestones", "Milestone templates and their milestones.",
          _VS + "mes_lite.MilestoneViewSet"),
    Sheet("Job Roles", "Roles people hold.", _VS + "training.JobRoleViewSet"),
    Sheet("Training Types", "Trainings and qualifications.", _VS + "training.TrainingTypeViewSet"),
    Sheet("Training Requirements", "Which training each step, process, machine or role needs.",
          _VS + "training.TrainingRequirementViewSet"),
    Sheet("Training Records", "Who is trained in what, as of today.",
          _VS + "training.TrainingRecordViewSet"),
    Sheet("Calibration Records", "Each gauge's most recent calibration.",
          _VS + "calibration.CalibrationRecordViewSet"),
    Sheet("Orders", "Open customer orders.", _VS + "mes_lite.OrdersViewSet"),
    Sheet("Order Lines", "What each order asks for: part type, quantity, due date and "
          "fulfilment (New build, Repair & return or Exchange), one row per line, matched "
          "on order + line number. A line left off is not cancelled.",
          _VS + "mes_lite.OrderLineViewSet"),
    Sheet("Work Orders", "Open work orders (their process must already exist). Name the "
          "order line a job is for with Related Order + Order Line Number.",
          _VS + "mes_lite.WorkOrderViewSet"),
    Sheet("Parts", "Parts in work, with the step each is at now.", _VS + "mes_lite.PartsViewSet"),
    Sheet("Cores", "Reman cores in the building today, each with its customer. They load "
          "as Received.", _VS + "reman.CoreViewSet"),
    Sheet("Stock on Hand", "Lots on the shelf today: accepted, or (Needs inspection: Yes) "
          "held for their inspection plan as a fresh receipt.",
          service="stock", perms=("add_materiallot", "change_materiallot")),
    Sheet("On Order", "Open purchase-order lines, expected in.",
          service="on_order", perms=("add_materiallot", "change_materiallot")),
)
SHEET_BY_TITLE = {s.title: s for s in SHEETS}


# ---------------------------------------------------------------------------
# Viewsets, as the per-table import uses them
# ---------------------------------------------------------------------------

def _viewset(sheet: Sheet, request):
    """The sheet's viewset, set up as for a request to its import action."""
    vs = import_string(sheet.viewset)()
    vs.request, vs.args, vs.kwargs = request, (), {}
    vs.format_kwarg, vs.action = None, "import_data"
    return vs


def _perms(sheet: Sheet, request) -> tuple[str, ...]:
    """What loading this sheet needs: add for new rows and change for upserts, as the
    per-table import requires."""
    if sheet.service:
        return sheet.perms
    name = _viewset(sheet, request)._get_model()._meta.model_name
    return (f"add_{name}", f"change_{name}")


def _missing_perms(sheet: Sheet, request) -> list[str]:
    return [p for p in _perms(sheet, request) if not request.user.has_tenant_perm(p)]


def _service_columns(sheet: Sheet) -> tuple[list[str], dict, dict]:
    """A service sheet's (columns, help per column, header→key map)."""
    if sheet.service == "stock":
        from Tracker.services.mes import stock_import as m
        return m.TEMPLATE_COLUMNS, m.COLUMN_HELP, m.FIELD_MAP
    if sheet.service == "on_order":
        from Tracker.services.mes import expected_receipt_import as m
        return m.TEMPLATE_COLUMNS, {}, m.FIELD_MAP
    # users: the bulk-users workbook's columns (services.core.user_reconcile)
    return (["Email*", "First Name", "Last Name", "Group", "Status"],
            {"Email*": "How they sign in. One row per person.",
             "Group": "The group(s) they belong to, e.g. Operator. Several: separate with ;",
             "Status": "Active or Inactive. Blank means Active for someone new."},
            {})


# ---------------------------------------------------------------------------
# The blank workbook
# ---------------------------------------------------------------------------

def _blank(value) -> bool:
    """None, NaN or NaT — what an export's empty cell arrives as."""
    import pandas as pd
    if value is None:
        return True
    try:
        return bool(pd.isna(value))
    except (TypeError, ValueError):
        return False


def _round_trip_fields(vs) -> list[str]:
    """The export's columns a re-upload can take back: the id, what the import may write,
    and an FK's name only where the importer resolves that FK by name.

    The full export also carries read-only columns (archived, version, counts), each of
    which an upload reported as "not imported" on every row, and names of FKs the
    importer doesn't resolve (a part's sampling ruleset), which it refused — so an
    untouched filled workbook failed its own check.
    """
    importer = vs.get_csv_import_serializer()
    meta = getattr(importer, "Meta", None)
    by_name = set(getattr(meta, "fk_fields", {}) or {}) | set(getattr(meta, "m2m_fields", {}) or {})
    writable = vs._importable_columns() or set()
    # Columns the viewset itself declares its sheet reads back — a grouped importer's
    # parent columns (BOM part type, revision, type) and computed ones (usage % with its
    # sign). Dropped, an untouched workbook's BOMs re-uploaded with no usage % and
    # replaced the draft's / made a new revision.
    declared = set(getattr(vs, "export_extra_paths", None) or ()) | set(
        getattr(vs, "export_virtual_columns", None) or {})
    keep = []
    for path in vs.get_export_fields():
        base, _, attr = path.partition("__")
        if path == "id" or (not attr and path.lower() in writable) or path in declared:
            keep.append(path)
        elif attr and base in by_name and base.lower() in writable:
            keep.append(path)
    return keep


def _existing_rows(sheet: Sheet, vs, request):
    """What a filled workbook's sheet holds: (columns, rows) of what's in UQMES now, as
    the table's own export writes it — so it imports back (an export's FK-by-name and
    id columns are what the per-table import reads). None when the user can't see the
    table, the viewset has no export, or there is nothing yet."""
    from Tracker.viewsets.mixins.data_export import MAX_EXPORT_ROWS
    if sheet.viewset:
        if not hasattr(vs, "prepare_export_data"):
            return None
        if not request.user.has_tenant_perm(f"view_{vs._get_model()._meta.model_name}"):
            return None
        qs = vs.get_export_queryset()
        if not qs.exists() or qs.count() > MAX_EXPORT_ROWS:
            return None
        df = vs.prepare_export_data(qs, _round_trip_fields(vs))
        return list(df.columns), [list(r) for r in df.itertuples(index=False, name=None)]
    return _service_rows(sheet, request)


def _service_rows(sheet: Sheet, request):
    """A service sheet's current rows, in its template's columns."""
    from Tracker.models import MaterialLot
    tenant = request.tenant
    columns = _service_columns(sheet)[0]
    if sheet.service == "users":
        if not request.user.has_tenant_perm("view_user"):
            return None
        # The one roster (user_reconcile.roster_rows): members, their access HERE.
        from Tracker.services.core.user_reconcile import roster_rows
        rows = [[r["email"], r["first_name"], r["last_name"], "; ".join(r["groups"]), r["status"]]
                for r in roster_rows(tenant)]
        return (columns, rows) if rows else None
    if not request.user.has_tenant_perm("view_materiallot"):
        return None
    # Only lots of what an import can name again (the stock-item rule), so the filled
    # workbook loads back untouched.
    from Tracker.services.mes.expected_receipt_import import stock_item_lots
    lots = stock_item_lots(MaterialLot.objects.filter(tenant=tenant, archived=False))  # tenant-safe: explicit tenant filter
    item = lambda l: (l.material.part_number or l.material.name) if l.material_id else (
        (l.material_type.ERP_id or l.material_type.name) if l.material_type_id else "")
    company = lambda c: c.name if c is not None else ""
    if sheet.service == "stock":
        on_hand = (lots.filter(quantity_remaining__gt=0, holds_cores=False).on_hand()
                   .select_related("material", "material_type", "supplier", "owner", "location")
                   .order_by("lot_number"))
        rows = [[l.lot_number, item(l), l.quantity_remaining, l.unit_of_measure,
                 l.storage_location, l.received_date, company(l.supplier), l.supplier_lot_number,
                 l.heat_number, l.manufacture_date, l.expiration_date, company(l.owner)]
                for l in on_hand]
    else:
        # The On order import keys a delivery by PO + line + release and needs the PO and
        # line; a receipt with no line (expected from shortages without one) can't be named
        # by a sheet, so it isn't written. Columns as expected_receipt_import.TEMPLATE_COLUMNS.
        on_order = (lots.filter(status="ON_ORDER").exclude(erp_po_number="").exclude(erp_po_line="")
                    .select_related("material", "material_type", "supplier")
                    .order_by("erp_po_number", "erp_po_line", "erp_po_release", "created_at"))
        # One row per DELIVERY (PO + line + release), as the import keys it: a back-order
        # and an RTV replacement are two open lots of one delivery, and two rows of it
        # were refused as a duplicate. Its open quantity is their total, its promised
        # date the earliest (material_lot.upsert_expected_receipt reads it back so).
        from Tracker.models.mes_standard import delivery_key
        deliveries: dict = {}
        for l in on_order:
            key = delivery_key(l.erp_po_number, l.erp_po_line, l.erp_po_release)
            if key not in deliveries:
                deliveries[key] = [l.erp_po_number, l.erp_po_line, l.erp_po_release, item(l),
                                   l.quantity, l.promised_date, company(l.supplier), l.unit_of_measure]
                continue
            row = deliveries[key]
            row[4] += l.quantity
            if l.promised_date and (row[5] is None or l.promised_date < row[5]):
                row[5] = l.promised_date
        rows = list(deliveries.values())
    return (columns, rows) if rows else None


def build_template(request, *, filled: bool = False) -> bytes:
    """A workbook: a Read me sheet, then one sheet per table in load order, each with
    the columns its import accepts (hints on the header cells, dropdowns for fixed
    choices). ``filled`` writes what's in UQMES now onto each sheet the user may see —
    to edit and upload back, which updates rather than duplicates."""
    from openpyxl import Workbook
    from openpyxl.comments import Comment
    from openpyxl.styles import Font
    from Tracker.services.template_generator import HEADER_FILL, HEADER_FONT, THIN_BORDER

    wb = Workbook()
    readme = wb.active
    readme.title = "Read me"

    viewsets = {s.title: _viewset(s, request) for s in SHEETS if s.viewset}
    sheet_for_model = {vs._get_model(): title for title, vs in viewsets.items()}

    from Tracker.services.spreadsheet_safety import write_cell
    filled_rows = 0
    for sheet in SHEETS:
        ws = wb.create_sheet(sheet.title)
        existing = _existing_rows(sheet, viewsets.get(sheet.title), request) if filled else None
        if existing:
            columns, rows = existing
            for col, name in enumerate(columns, start=1):
                cell = ws.cell(row=1, column=col, value=str(name))
                cell.fill, cell.font, cell.border = HEADER_FILL, HEADER_FONT, THIN_BORDER
                ws.column_dimensions[cell.column_letter].width = max(len(str(name)), 14) + 2
            for r, row in enumerate(rows, start=2):
                for c, value in enumerate(row, start=1):
                    if _blank(value):
                        continue
                    write_cell(ws, r, c, float(value) if hasattr(value, "as_tuple") else value)
            ws.freeze_panes = "A2"
            filled_rows += len(rows)
            continue
        if sheet.viewset:
            generator = viewsets[sheet.title]._importable_generator()
            generator.write_data_sheet(ws, sheet_for_model)
            continue
        columns, help_text, _ = _service_columns(sheet)
        for col, name in enumerate(columns, start=1):
            cell = ws.cell(row=1, column=col, value=name)
            cell.fill, cell.font, cell.border = HEADER_FILL, HEADER_FONT, THIN_BORDER
            if name in help_text:
                cell.comment = Comment(help_text[name], "Import template")
            ws.column_dimensions[cell.column_letter].width = max(len(name), 14) + 2
        ws.freeze_panes = "A2"

    lines = [
        ("Master migration workbook", Font(size=14, bold=True)),
        (("Filled in with what's in UQMES now. Edit it and upload it back: matched rows "
          "update, new rows are added, nothing is deleted. Sheets you can't see, or with "
          "nothing yet, are blank templates.") if filled else
         ("Fill in the sheets you need and leave the rest empty. Upload it on the Data "
          "Management page: a dry run shows what every row would do, and nothing is kept "
          "until you load it."), None),
        ("", None),
        ("How it loads", Font(bold=True)),
        ("• The sheets load in the order below, so a row may name anything made on an "
         "earlier sheet — a part type from Part Types, a company from Companies.", None),
        ("• Nothing is loaded unless every row loads. Fix what the dry run reports and "
         "upload the workbook again.", None),
        ("• Uploading it again updates what it loaded before (matched by name, number or "
         "email); nothing is ever deleted.", None),
        ("• Columns marked * are required for a new row. Hover a column's header for what "
         "goes in it.", None),
        ("• Processes and steps aren't on this workbook: build them in the process editor "
         "first, then load step timings, measurements and work orders against them.", None),
        ("", None),
        ("Sheets, in load order", Font(bold=True)),
    ]
    for r, (text, font) in enumerate(lines, start=1):
        cell = readme.cell(row=r, column=1, value=text)
        if font:
            cell.font = font
    r = len(lines) + 1
    for i, sheet in enumerate(SHEETS, start=1):
        readme.cell(row=r, column=1, value=f"{i}. {sheet.title}").font = Font(bold=True)
        readme.cell(row=r, column=2, value=sheet.about)
        r += 1
    readme.column_dimensions["A"].width = 28
    readme.column_dimensions["B"].width = 90

    out = io.BytesIO()
    wb.save(out)
    return out.getvalue()


# ---------------------------------------------------------------------------
# Reading an uploaded workbook
# ---------------------------------------------------------------------------

def read_workbook(file, request) -> tuple[dict[str, list[dict]], list[str]]:
    """Each known sheet's rows, parsed as its import parses them, plus the names of
    sheets that aren't the workbook's (reported, not loaded). Raises ValueError for a
    file that can't be read or is too big."""
    import pandas as pd
    from Tracker.services.csv_utils import MAX_UPLOAD_BYTES, parse_excel_file

    name = getattr(file, "name", "") or ""
    if not name.lower().endswith(".xlsx"):
        raise ValueError("Upload the workbook as .xlsx.")
    size = getattr(file, "size", None)
    if size and size > MAX_UPLOAD_BYTES:
        raise ValueError(f"The file is {size // (1024 * 1024)} MB; the limit is "
                         f"{MAX_UPLOAD_BYTES // (1024 * 1024)} MB.")
    data = file.read()
    try:
        names = pd.ExcelFile(io.BytesIO(data)).sheet_names
    except Exception:
        raise ValueError("That file can't be read as an Excel workbook.")

    rows_by_sheet, total = {}, 0
    for title in names:
        sheet = SHEET_BY_TITLE.get(title)
        if sheet is None:
            continue
        if sheet.viewset:
            field_map = getattr(_viewset(sheet, request), "csv_field_mapping", {}) or {}
        else:
            field_map = _service_columns(sheet)[2]
        rows, _ = parse_excel_file(io.BytesIO(data), field_map, sheet_name=title)
        # Blank lines stay (each sheet skips them) so a row's index is still its place in
        # the sheet and an error names the right row; only trailing blanks go.
        while rows and not _filled(rows[-1]):
            rows.pop()
        if rows:
            rows_by_sheet[title] = rows
            total += len(rows)
    if total > MAX_WORKBOOK_ROWS:
        raise ValueError(f"{total} rows is more than one workbook takes ({MAX_WORKBOOK_ROWS}). "
                         "Load it in two workbooks: setup first, then the open work.")
    ignored = [n for n in names if n not in SHEET_BY_TITLE and n != "Read me"]
    return rows_by_sheet, ignored


# ---------------------------------------------------------------------------
# Running it
# ---------------------------------------------------------------------------

def _text(errors) -> str:
    """A row's errors — a DRF detail of any shape — as one readable line."""
    if isinstance(errors, dict):
        return "; ".join(f"{k}: {_text(v)}" if k not in ("non_field_errors", "detail") else _text(v)
                         for k, v in errors.items())
    if isinstance(errors, (list, tuple)):
        return "; ".join(_text(e) for e in errors)
    return str(errors)


def _sheet_result(title, created=0, updated=0, unchanged=0, errors=0, rows=None, detail=""):
    return {"sheet": title, "created": created, "updated": updated, "unchanged": unchanged,
            "errors": errors, "rows": rows or [], "detail": detail}


# A data row's spreadsheet row number: the header is row 1.
def _excel_row(n: int) -> int:
    return n + 1


def _filled(row: dict) -> bool:
    """The row has something in it (a blank line in a sheet is skipped, not an error)."""
    return any(v not in (None, "") for v in row.values())


def _run_viewset_sheet(sheet, rows, request):
    from Tracker.serializers.csv_import import ImportMode
    vs = _viewset(sheet, request)
    # The setup workbook may load machine eligibility onto approved processes' steps
    # while the tenant has started no work (routing_lock; 10b) — only from here.
    from Tracker.services.change_control.routing_lock import setup_load
    with setup_load():
        body = vs._process_import_inline(rows, ImportMode.UPSERT, vs.get_csv_import_serializer(),
                                         request.tenant, request.user).data
    summary = body.get("summary", {})
    problems = []
    for r in body.get("results", []):
        if r.get("status") == "error":
            problems.append({"row": _excel_row(r["row"]), "outcome": "error",
                             "detail": _text(r.get("errors"))})
        elif r.get("warnings") and r.get("status") != "unchanged":
            problems.append({"row": _excel_row(r["row"]), "outcome": "warning",
                             "detail": _text(r["warnings"])})
    return _sheet_result(sheet.title, summary.get("created", 0), summary.get("updated", 0),
                         summary.get("unchanged", 0), summary.get("errors", 0), problems)


# What the Users sheet reads (services/core/user_reconcile.reconcile_user_row).
_USER_ROW_KEYS = frozenset({"email", "first_name", "last_name", "group", "groups", "status", "message"})


def _unknown_service_columns(sheet, rows) -> list[str]:
    """Columns a service sheet doesn't read. Kept, they did nothing and said nothing — a
    Status column on Stock on Hand loaded every lot as accepted (user ruling 2026-11-18)."""
    known = _USER_ROW_KEYS if sheet.service == "users" else set(_service_columns(sheet)[2].values())
    seen = {k for r in rows for k in r}
    return sorted(k for k in seen if k not in known)


def _run_service_sheet(sheet, rows, request):
    tenant, user = request.tenant, request.user
    unknown = _unknown_service_columns(sheet, rows)
    if unknown:
        # Refused before any row is read: the check names each one.
        return _sheet_result(sheet.title, errors=len(unknown), rows=[
            {"row": 1, "outcome": "error",
             "detail": (f"{sheet.title}: column '{k.replace('_', ' ').capitalize()}' isn't one this "
                        "sheet reads. Remove it, or see the sheet's columns.")}
            for k in unknown])
    if sheet.service == "users":
        from Tracker.services.core.user_reconcile import reconcile_user_row
        counts = {"created": 0, "updated": 0, "unchanged": 0, "error": 0}
        problems = []
        for n, row in enumerate(rows, start=1):
            if not _filled(row):
                continue   # a blank line in the sheet
            # No invitations: staff are loaded ahead of go-live and invited then.
            out = reconcile_user_row(row=row, tenant=tenant, acting_user=user, invite=False)
            counts[out["outcome"]] = counts.get(out["outcome"], 0) + 1
            if out["outcome"] == "error":
                problems.append({"row": _excel_row(n), "outcome": "error", "detail": out["error"]})
            elif out.get("warnings"):
                problems.append({"row": _excel_row(n), "outcome": "warning",
                                 "detail": _text(out["warnings"])})
        return _sheet_result(sheet.title, counts["created"], counts["updated"],
                             counts["unchanged"], counts["error"], problems)

    if sheet.service == "stock":
        from Tracker.services.mes.stock_import import import_stock_rows
        # The user routes a Needs inspection lot (its inspection is theirs to open).
        body = import_stock_rows(tenant=tenant, rows=rows, user=user)
    else:
        from Tracker.services.mes.expected_receipt_import import import_expected_rows
        body = import_expected_rows(tenant=tenant, rows=rows)
    problems = []
    for r in body["rows"]:
        if r["outcome"] == "ERROR":
            problems.append({"row": _excel_row(r["row"]), "outcome": "error", "detail": r["detail"]})
        elif r.get("detail"):
            problems.append({"row": _excel_row(r["row"]), "outcome": "note", "detail": r["detail"]})
    return _sheet_result(sheet.title, body["created"] + body.get("reopened", 0), body["updated"],
                         body["unchanged"] + body.get("in_use", 0), body["errors"], problems)


def run_workbook(rows_by_sheet: dict[str, list[dict]], request, *, dry_run: bool,
                 on_sheet=None) -> dict:
    """Load the sheets in order, in one transaction. Rolled back for a dry run, and for
    a real load that hit any error. `request` needs `.user` and `.tenant` (a worker
    passes a stand-in); `on_sheet(i, n, title)` reports progress."""
    todo = [s for s in SHEETS if rows_by_sheet.get(s.title)]
    results = []
    with transaction.atomic():
        for i, sheet in enumerate(todo, start=1):
            if on_sheet:
                on_sheet(i, len(todo), sheet.title)
            rows = rows_by_sheet[sheet.title]
            missing = _missing_perms(sheet, request)
            if missing:
                results.append(_sheet_result(sheet.title, errors=len(rows), detail=(
                    f"You don't have permission to load this sheet ({', '.join(missing)}).")))
                continue
            # A savepoint per sheet: an error the sheet's own import didn't catch must
            # not leave the transaction aborted for every sheet after it.
            sid = transaction.savepoint()
            try:
                run = _run_service_sheet if sheet.service else _run_viewset_sheet
                results.append(run(sheet, rows, request))
                transaction.savepoint_commit(sid)
            except Exception as e:  # noqa: BLE001 — reported against the sheet
                transaction.savepoint_rollback(sid)
                results.append(_sheet_result(sheet.title, errors=len(rows),
                                             detail=f"The sheet couldn't be loaded: {e}"))
        errors = sum(r["errors"] for r in results)
        loaded = not dry_run and errors == 0
        if not loaded:
            transaction.set_rollback(True)
    return {
        "dry_run": dry_run,
        "loaded": loaded,
        "totals": {k: sum(r[k] for r in results)
                   for k in ("created", "updated", "unchanged", "errors")},
        "sheets": results,
    }
