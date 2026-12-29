"""Two-way traceability for a material lot — the recall question, answered from one page.

Backward: where the lot came from — supplier and their lot, heat, PO, the parent lot it
was split from — and the lots split off it.

Forward: where it went — every part a step drew it, or a lot split off it, into
(`MaterialUsage`), each part
up through the assemblies it was built into (`AssemblyUsage`, to the top), and each top
assembly's work order, order and customer — and every lot of it shipped to a customer
as a lot (`MaterialLot.customer_shipment`).

Forward trace is only as complete as consumption recording: a lot used on the floor
without a step drawing from it leaves no trail here.
"""
from __future__ import annotations

# Deep enough for any real build; a cycle in bad data must not hang the page.
MAX_ASSEMBLY_DEPTH = 20


def _part_row(part) -> dict:
    wo = part.work_order
    order = (part.order or (wo.related_order if wo is not None else None))
    company = getattr(order, "company", None) if order is not None else None
    return {
        "part_id": str(part.id),
        "erp_id": part.ERP_id,
        "part_type": part.part_type.name if part.part_type_id else None,
        "status": part.get_part_status_display(),
        "work_order_id": str(wo.id) if wo is not None else None,
        "work_order": wo.ERP_id if wo is not None else None,
        "order_id": str(order.id) if order is not None else None,
        "order": (order.order_number or order.name) if order is not None else None,
        "customer": company.name if company is not None else None,
        # Whether it actually left: the recall question is "still on our shelf, or at
        # the customer?" — a customer on the order alone doesn't say.
        "shipment_id": str(part.customer_shipment_id) if part.customer_shipment_id else None,
        "shipment": part.customer_shipment.shipment_number if part.customer_shipment_id else None,
        "shipped_at": part.customer_shipment.shipped_at if part.customer_shipment_id else None,
    }


def _climb(part) -> list:
    """The chain of assemblies `part` went into, innermost first."""
    from Tracker.models import AssemblyUsage
    chain, seen, current = [], {part.id}, part
    for _ in range(MAX_ASSEMBLY_DEPTH):
        # A fitting still in place: a removed component isn't in the unit (R2).
        use = (AssemblyUsage.objects.installed()  # tenant-safe: .objects auto-scopes; FK to a scoped part
               .filter(component=current, assembly__isnull=False)
               .select_related("assembly__part_type", "assembly__work_order__related_order__company",
                               "assembly__order__company", "assembly__customer_shipment")
               .order_by("-created_at").first())
        if use is None or use.assembly_id in seen:
            break
        seen.add(use.assembly_id)
        current = use.assembly
        chain.append(_part_row(current))
    return chain


def trace_lot(lot) -> dict:
    """The lot's backward and forward trace, shaped for `LotTraceSerializer`."""
    from Tracker.models import MaterialLot, MaterialUsage
    from Tracker.services.mes.material_lot import po_reference

    parent = lot.parent_lot
    children = list(MaterialLot.objects.filter(parent_lot=lot)  # tenant-safe: FK to a scoped lot
                    .order_by("lot_number").values("id", "lot_number", "status", "quantity"))
    backward = {
        "supplier": lot.supplier.name if lot.supplier_id else None,
        "supplier_lot_number": lot.supplier_lot_number or None,
        "heat_number": lot.heat_number or None,
        "source_type": lot.get_source_type_display() if lot.source_type else None,
        "erp_po": po_reference(lot) or None,
        "received_date": lot.received_date,
        "parent_lot_id": str(parent.id) if parent is not None else None,
        "parent_lot_number": parent.lot_number if parent is not None else None,
        "split_lots": [{"lot_id": str(c["id"]), "lot_number": c["lot_number"],
                        "status": c["status"], "quantity": float(c["quantity"])} for c in children],
    }

    # Forward from the lot AND every lot split off it, at any depth: a recall of this
    # lot is a recall of its pieces, and reading only its own usages under-reported.
    family, frontier = [lot.id], [lot.id]
    for _ in range(MAX_ASSEMBLY_DEPTH):
        frontier = list(MaterialLot.objects.filter(parent_lot_id__in=frontier)  # tenant-safe: FK to a scoped lot
                        .exclude(id__in=family).values_list("id", flat=True))
        if not frontier:
            break
        family += frontier

    uses = []
    for u in (MaterialUsage.objects.filter(lot_id__in=family)  # tenant-safe: FK to scoped lots
              .select_related("lot", "part__part_type", "part__work_order__related_order__company",
                              "part__order__company", "part__customer_shipment", "work_order", "step",
                              "consumed_by")
              .order_by("consumed_at")):
        part = u.part
        uses.append({
            "usage_id": str(u.id),
            "lot_number": u.lot.lot_number,
            "quantity": float(u.qty_consumed),
            "consumed_at": u.consumed_at,
            "step": u.step.name if u.step_id else None,
            "work_order": u.work_order.ERP_id if u.work_order_id else None,
            "part": _part_row(part) if part is not None else None,
            "built_into": _climb(part) if part is not None else [],
        })
    # Units given their identity from the lot (a core lot's cores, identified one by one
    # — the lot then reads consumed): they came out of it as surely as a draw, and a lot
    # whose every unit went somewhere read "nothing drawn".
    from Tracker.models import Parts
    for part in (Parts.objects.filter(received_in_lot_id__in=family)  # tenant-safe: FK to scoped lots
                 .select_related("received_in_lot", "part_type", "work_order__related_order__company",
                                 "order__company", "customer_shipment").order_by("created_at")):
        uses.append({
            "usage_id": None,
            "lot_number": part.received_in_lot.lot_number,
            "quantity": 1.0,
            "consumed_at": part.created_at,
            "step": "Given an identity",
            "work_order": part.work_order.ERP_id if part.work_order_id else None,
            "part": _part_row(part),
            "built_into": _climb(part),
        })
    # Lots of the family that left as lots — shipped straight to a customer, not drawn
    # into a part. A recall of the lot reaches them too; the trace used to read only
    # usages and showed such a lot as never having left (reports hunt 2026-12-09, L1).
    shipped = [_shipped_row(x) for x in
               MaterialLot.objects.filter(id__in=family, customer_shipment__isnull=False)  # tenant-safe: scoped lots
               .select_related("customer_shipment__customer").order_by("customer_shipment__shipped_at")]
    customers = sorted({row["customer"] for u in uses
                        for row in ([u["part"]] if u["part"] else []) + u["built_into"]
                        if row and row.get("customer")}
                       | {row["customer"] for row in shipped})
    return {"backward": backward, "forward": uses, "shipped": shipped, "customers": customers}


def _shipped_row(lot) -> dict:
    """A lot that shipped: what went, on which shipment, to whom."""
    from Tracker.services.mes.shipping import shipped_quantity
    shipment = lot.customer_shipment
    return {
        "lot_id": str(lot.id),
        "lot_number": lot.lot_number,
        "quantity": float(shipped_quantity(lot, shipment)),
        "shipment_id": str(shipment.id),
        "shipment": shipment.shipment_number,
        "shipped_at": shipment.shipped_at,
        "customer": shipment.customer.name,
    }
