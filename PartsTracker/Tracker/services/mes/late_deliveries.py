"""Late deliveries — expected receipts past, or close to, their promised date.

The buyer's daily question is "what's late, and who do I chase?". An ON_ORDER lot
already carries the supplier's promised date (required when it is recorded), so late
is simply that date against the plant's day. What makes a late order *urgent* is the
work it holds up, so each one lists the open work orders whose production BOM calls
for the item.

"Holding up" is read from the BOM, not from netting: it says which work needs the
item, not that this particular lot is the one that would have covered it. That is
the question a buyer chasing a supplier is actually asking.
"""
from __future__ import annotations

from datetime import timedelta

from Tracker.services.mes.material_lot import DUE_SOON_DAYS, delivery_state

# Enough to see what's at stake; the full list is on the work-order pages.
HOLDING_UP_LIMIT = 10


def company_contact(company_ids, preferred_roles) -> dict:
    """{company_id: (name, email)} — each company's first active contact in the first
    role that has one ("EXPEDITING", then "GENERAL", say)."""
    from Tracker.models import User
    found: dict = {}
    if not company_ids:
        return found
    rank = {r: i for i, r in enumerate(preferred_roles)}
    for u in (User.objects.filter(  # tenant-safe: scoped by the companies' ids, which are tenant-scoped
            parent_company_id__in=company_ids, contact_role__in=preferred_roles, is_active=True)
            .order_by("last_name", "first_name", "email")):
        best = found.get(u.parent_company_id)
        if best is None or rank[u.contact_role] < best[0]:
            name = " ".join(p for p in (u.first_name, u.last_name) if p) or u.email or u.username
            found[u.parent_company_id] = (rank[u.contact_role], name, u.email or "")
    return {cid: (name, email) for cid, (_, name, email) in found.items()}


def late_deliveries(tenant, today=None) -> list[dict]:
    """Every ON_ORDER lot overdue or due within DUE_SOON_DAYS, most overdue first."""
    from django.db.models import Q
    from Tracker.models import BOM, BOMLine, MaterialLot, WorkOrder, WorkOrderHold
    from Tracker.services.core.clock import tenant_today

    today = today or tenant_today(tenant)
    lots = list(
        MaterialLot.objects.filter(  # tenant-safe: explicit tenant filter
            tenant=tenant, archived=False).awaited()
        .filter(promised_date__lte=today + timedelta(days=DUE_SOON_DAYS))
        .select_related("material", "material_type", "supplier")
        .order_by("promised_date", "lot_number"))
    if not lots:
        return []

    mat_ids = {lot.material_id for lot in lots if lot.material_id}
    pt_ids = {lot.material_type_id for lot in lots if lot.material_type_id}

    # Latest RELEASED production BOM per part type — the in-force one, as the
    # requirements report reads it (an open draft revision must not hide it).
    latest_bom: dict = {}
    for bom_id, pt_id in (BOM.objects.in_force().filter(tenant=tenant)  # tenant-safe: explicit tenant filter
            .order_by("part_type_id", "-version", "-created_at").values_list("id", "part_type_id")):
        latest_bom.setdefault(pt_id, bom_id)

    needed_by: dict = {}   # item key -> set of assembly part-type ids that call for it
    for bom_id, pt_id, m_id, c_id in (
            BOMLine.objects.filter(  # tenant-safe: `bom` is tenant-scoped; its lines share its tenant
                archived=False, source="BUY", is_optional=False, bom_id__in=latest_bom.values())
            .filter(Q(material_id__in=mat_ids) | Q(component_type_id__in=pt_ids))
            .values_list("bom_id", "bom__part_type_id", "material_id", "component_type_id")):
        if latest_bom.get(pt_id) != bom_id:
            continue
        key = ("MATERIAL", m_id) if m_id else ("PART_TYPE", c_id)
        needed_by.setdefault(key, set()).add(pt_id)

    assemblies = set().union(*needed_by.values()) if needed_by else set()
    wos_by_pt: dict = {}
    if assemblies:
        # Open, held ones included: a held order is still owed and still waits on the lot
        # (user ruling 12/29) — marked held, with why.
        for wo in (WorkOrder.objects.open().filter(  # tenant-safe: explicit tenant filter
                tenant=tenant, process__part_type_id__in=assemblies)
                .select_related("process")
                .order_by("expected_start", "ERP_id")):
            wos_by_pt.setdefault(wo.process.part_type_id, []).append(wo)
    held_why = {h.work_order_id: h.get_reason_display() + (f": {h.notes}" if h.notes else "")
                for h in WorkOrderHold.objects.open().filter(  # tenant-safe: explicit tenant filter
                    tenant=tenant, work_order_id__in={w.id for ws in wos_by_pt.values() for w in ws})}

    # Who to chase: the supplier's deliveries contact, or failing that a general one.
    contacts = company_contact({lot.supplier_id for lot in lots if lot.supplier_id},
                               ("EXPEDITING", "GENERAL"))
    rows = []
    for lot in lots:
        key = ("MATERIAL", lot.material_id) if lot.material_id else ("PART_TYPE", lot.material_type_id)
        wos = sorted({wo.id: wo for pt in needed_by.get(key, ()) for wo in wos_by_pt.get(pt, [])}
                     .values(), key=lambda w: (w.expected_start is None, w.expected_start, w.ERP_id))
        rows.append({
            "lot_id": str(lot.id),
            "lot_number": lot.lot_number,
            "item_name": lot.item_name,
            "supplier_name": lot.supplier.name if lot.supplier_id else None,
            "supplier_contact": contacts.get(lot.supplier_id, (None, None))[0],
            "supplier_contact_email": contacts.get(lot.supplier_id, (None, None))[1] or None,
            "erp_po_number": lot.erp_po_number,
            "erp_po_line": lot.erp_po_line,
            "erp_po_release": lot.erp_po_release,
            "promised_date": lot.promised_date,
            # Set when the supplier has re-promised: what they first said.
            "original_promised_date": (lot.original_promised_date
                                       if lot.original_promised_date not in (None, lot.promised_date) else None),
            "chase_note": lot.chase_note or None,
            "chased_at": lot.chased_at,
            # Positive = days late; zero or negative = due today or in that many days.
            "days_late": (today - lot.promised_date).days,
            "quantity": float(lot.quantity),
            "unit_of_measure": lot.unit_of_measure,
            "state": delivery_state(lot, today),
            "holding_up_count": len(wos),
            "holding_up": [
                {"work_order_id": str(wo.id), "erp_id": wo.ERP_id,
                 "expected_start": wo.expected_start,
                 "held": wo.workorder_status == "ON_HOLD",
                 "held_reason": (held_why.get(wo.id) or "On hold") if wo.workorder_status == "ON_HOLD" else None}
                for wo in wos[:HOLDING_UP_LIMIT]
            ],
        })
    rows.sort(key=lambda r: (-r["days_late"], r["lot_number"]))
    return rows
