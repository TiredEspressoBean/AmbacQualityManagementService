"""
Outbound shipment paperwork — the packing list and the Certificate of Conformance.

Both are built from one `CustomerShipment`: what left, grouped by order line and part
type, with every serial listed. Neither carries prices: invoicing belongs to the ERP,
whose paperwork number the shipment records as `reference`. Some customers' own
packing slips come from the ERP; the packing list here is for the ones that don't.

Defense-in-depth: build_context() filters by tenant explicitly, in addition to the
param serializer's upstream check.
"""
from __future__ import annotations

from datetime import date
from typing import Optional

from pydantic import BaseModel
from rest_framework import serializers

from Tracker.reports.adapters.base import ReportAdapter
from Tracker.services.core.clock import tenant_today


class ShipmentItem(BaseModel):
    order: Optional[str] = None
    line: Optional[int] = None
    part_type: str
    quantity: str                  # "3" for units, "40 lb" for a material lot
    serials: list[str] = []        # unit serials, or the lot number for material


class ConcessionLine(BaseModel):
    """A unit shipped under a concession: it conforms except as this decision permits
    (CoC ruling 2026-12-17)."""
    unit: str
    permitted_by: str              # "NCR-… / DISP-… (Use as is, approved by S. Chen, ref ENG-1)"


class SuppliedItem(BaseModel):
    """Our bought-in stock shipped as it came: certified as received, inspected and
    shipped as supplied, not as made by us (CoC2)."""
    item: str
    lot: str
    heat: Optional[str] = None
    quantity: str
    supplier: Optional[str] = None
    supplier_lot: Optional[str] = None
    source: Optional[str] = None   # bought from the manufacturer / a distributor
    supplier_coc: bool = False     # the supplier's CoC is on file against the lot


class CustomerPropertyItem(BaseModel):
    """The customer's own material going back to them (CoC3): on the packing list
    with its condition, never on the CoC."""
    item: str
    lot: str
    quantity: str
    condition: str


class DeclinedWork(BaseModel):
    """A repair the customer declined on one of their units: it shipped without it."""
    unit: str                      # serial (our number), as the item list shows it
    code: str
    name: Optional[str] = None


class ShipmentDocumentContext(BaseModel):
    our_org: str
    shipment_number: str
    shipped_date: date
    customer_name: str
    customer_address: Optional[str] = None
    carrier: Optional[str] = None
    tracking_number: Optional[str] = None
    reference: Optional[str] = None
    expected_delivery: Optional[date] = None
    orders: list[str] = []
    items: list[ShipmentItem] = []
    total_units: int = 0
    shipped_by: Optional[str] = None
    issued_by: Optional[str] = None
    # The CoC's signer: the issuer only when they hold quality authority; else blank,
    # for a QA signature. A shipping clerk pressing Ship isn't the quality authority.
    authorized_by: Optional[str] = None
    # What was done to the units, for the certification sentence: "manufactured",
    # "repaired", "remanufactured" — joined when a shipment mixes them.
    work_done: str = "manufactured"
    # Repairs the customer declined on units in this shipment: the units were rebuilt
    # without them, and the paperwork says so rather than reading as fully repaired.
    declined_work: list[DeclinedWork] = []
    # Units shipped under an approved concession: each conforms except as its decision
    # permits, and the statement carries "except as listed" (CoC ruling 2026-12-17).
    concessions: list[ConcessionLine] = []
    supplied: list[SuppliedItem] = []
    customer_property: list[CustomerPropertyItem] = []
    issued_date: date


class ShipmentParamsSerializer(serializers.Serializer):
    """{"shipment_id": <uuid>}"""
    shipment_id = serializers.UUIDField()

    def validate_shipment_id(self, value):
        from Tracker.models import CustomerShipment
        user = self.context.get("user") or getattr(self.context.get("request"), "user", None)
        if user is None:
            raise serializers.ValidationError("Authenticated user required.")
        tenant = getattr(user, "_current_tenant", None) or getattr(user, "tenant", None)
        if tenant is None:
            raise serializers.ValidationError("No tenant context on user.")
        # tenant-safe: explicit tenant filter
        if not CustomerShipment.unscoped.filter(id=value, tenant=tenant).exists():
            raise serializers.ValidationError(f"Shipment {value} not found.")
        return value


def _name(user) -> Optional[str]:
    if user is None:
        return None
    return (user.get_full_name() or "").strip() or getattr(user, "email", None)


def _returned_unworked(part) -> bool:
    """A customer's unit going back unrepaired — a declined reman unit, or a returned
    unit closed without repair (RMA_CLOSED, customer returns 2026-11-30). Nothing was
    done to it to certify; it gets the "returned as received" note."""
    from Tracker.reports.adapters.returned_as_received import UNREPAIRED_STATUSES
    core = getattr(part, "core_role", None)
    return (core is not None and core.status in UNREPAIRED_STATUSES) or part.part_status == "RMA_CLOSED"


def certifiable_items(shipment) -> int:
    """How many things on `shipment` a CoC certifies: units we built or worked on (CoC1)
    and our own lots shipped as supplied (CoC2). Customer property going back (CoC3)
    and units returned unworked aren't certified. The shipment page offers the CoC on
    this count and the CoC refuses on it, so the button and the document agree
    (reports hunt 2026-12-09)."""
    from Tracker.services.mes.shipping import shipment_lots
    units = sum(1 for p in shipment.parts.select_related("core_role")  # tenant-safe: reverse FK from a scoped shipment
                if not _returned_unworked(p))
    return units + sum(1 for lot in shipment_lots(shipment) if not lot.owner_id)


def _return_work(part) -> str:
    """What was done to a returned unit before it went back: "reworked" when a rework
    was decided on it, else "repaired"."""
    from Tracker.models import QuarantineDisposition
    reworked = QuarantineDisposition.objects.filter(  # tenant-safe: keyed to a scoped part
        part=part, archived=False, disposition_type="REWORK").exists()
    return "reworked" if reworked else "repaired"


def _property_condition(lot) -> str:
    """How the customer's material goes back, from what's known — no condition is
    recorded on a lot. Its status, always Shipped by now, was printed (reports hunt r1
    round 2, R6). What their kit had drawn from it, across the lot they sent and every
    piece split off it (lot_trace's family), against what goes back."""
    from Tracker.reports.adapters.base import quantity_text
    from Tracker.services.mes.lot_trace import trace_lot
    root = lot
    while root.parent_lot_id:
        root = root.parent_lot
    used = sum((u["quantity"] for u in trace_lot(root)["forward"]), 0)
    if not used:
        return "Unused — returned as received"
    unit = f" {lot.unit_of_measure}" if lot.unit_of_measure else ""
    return f"{quantity_text(used)}{unit} used on their work; the rest returned"


def build_shipment_document_context(shipment, tenant, user=None, *,
                                    certifiable_only=False) -> ShipmentDocumentContext:
    """Caller is responsible for tenant filtering on the shipment query.

    `certifiable_only` (the CoC): leave out what it doesn't certify — a customer's unit
    going back unworked, and every lot (ours are certified as supplied, in `supplied`;
    the customer's own go back as `customer_property`)."""
    groups: dict = {}
    orders: list[str] = []
    kinds: list[str] = []
    declined: list[tuple[str, str]] = []   # (unit label, code)
    concession_lines: list[ConcessionLine] = []
    from Tracker.services.qms.part_decisions import concessions
    for p in (shipment.parts.select_related(  # tenant-safe: reverse FK from a scoped shipment
            "part_type", "order", "work_order__related_order", "work_order__order_line",
            "core_role")
            .order_by("ERP_id")):
        core = getattr(p, "core_role", None)
        # Going back unrepaired (_returned_unworked, the one test): the CoC leaves it out;
        # the packing list names it as it is — never "repaired without B" (reports hunt r1
        # round 3, 5).
        unworked = _returned_unworked(p)
        if certifiable_only and unworked:
            continue
        wo = p.work_order
        order = p.order or (wo.related_order if wo is not None else None)
        order_no = (order.order_number or order.name) if order is not None else None
        line = wo.order_line.line_number if wo is not None and wo.order_line_id else None
        key = (order_no or "", line or 0, p.part_type.name if p.part_type_id else "—")
        if unworked:
            label = (f"{core.serial_number} ({core.core_number})"
                     if core is not None and core.serial_number
                     else (core.core_number if core is not None else p.ERP_id))
            kind = "returned unrepaired"
        elif core is not None and core.returns_to_customer:
            # Their own unit coming back: they know it by its serial, not our number.
            label = (f"{core.serial_number} ({core.core_number})"
                     if core.serial_number else core.core_number)
            kind = "repaired"
            declined.extend((label, code) for code in (core.declined_repair_codes or []))
        elif core is not None:
            label, kind = p.ERP_id, "remanufactured"
        elif p.returned_from_id:
            # A customer's return, worked and going back: the work done THIS time, not
            # "manufactured" (CoC ruling 2026-12-09, "name the work actually done";
            # reports hunt r1 round 2). Returned unworked it was left out above.
            label, kind = p.ERP_id, _return_work(p)
        else:
            label, kind = p.ERP_id, "manufactured"
        if kind not in kinds:
            kinds.append(kind)
        # Shipped under a concession: certified "conforms except as permitted by" it (CoC
        # ruling 2026-12-17), read off the unit's own decisions (part_decisions).
        if not unworked:
            for c in concessions(p):
                approver = _name(c.decision_authorized_by)
                ref = (c.customer_approval_reference or "").strip()
                approval = ", ".join(x for x in (f"approved by {approver}" if approver else "",
                                                 f"ref {ref}" if ref else "") if x)
                number = f"{c.ncr.ncr_number} / {c.disposition_number}" if c.ncr_id else c.disposition_number
                concession_lines.append(ConcessionLine(
                    unit=label, permitted_by=f"{number} ({c.get_disposition_type_display()}"
                                             + (f", {approval}" if approval else "") + ")"))
        groups.setdefault(key, []).append(label)
        if order_no and order_no not in orders:
            orders.append(order_no)
    items = [ShipmentItem(order=k[0] or None, line=k[1] or None, part_type=k[2],
                          quantity=str(len(v)), serials=v)
             for k, v in sorted(groups.items())]
    units = sum(len(v) for v in groups.values())
    from Tracker.reports.adapters.base import quantity_text
    from Tracker.services.mes.shipping import shipment_lots, shipped_quantity, shipped_date
    supplied, customer_property = [], []
    for lot in shipment_lots(shipment):
        # What went on this shipment, not the lot's received quantity (supply round 1, S4).
        qty = f"{quantity_text(shipped_quantity(lot, shipment))} {lot.unit_of_measure}".strip()
        name = lot.item_name or "Material"
        if lot.owner_id:
            # Theirs, going back: not certified by us (CoC3).
            customer_property.append(CustomerPropertyItem(
                item=name, lot=lot.lot_number, quantity=qty, condition=_property_condition(lot)))
            continue
        # Ours, as it came: certified as supplied, not as manufactured (CoC2).
        supplied.append(SuppliedItem(
            item=name, lot=lot.lot_number, heat=lot.heat_number or None, quantity=qty,
            supplier=lot.supplier.name if lot.supplier_id else None,
            supplier_lot=lot.supplier_lot_number or None,
            source=lot.get_source_type_display() if lot.source_type else None,
            supplier_coc=bool(lot.certificate_of_conformance)))
        if not certifiable_only:
            items.append(ShipmentItem(part_type=name, quantity=qty, serials=[f"Lot {lot.lot_number}"]))
    names = {}
    if declined:
        from Tracker.models import RepairCode
        names = dict(RepairCode.objects  # tenant-safe: .objects auto-scopes
                     .filter(code__in={c for _, c in declined}, archived=False,
                             is_current_version=True).values_list('code', 'name'))
    customer = shipment.customer
    return ShipmentDocumentContext(
        our_org=tenant.name,
        shipment_number=shipment.shipment_number,
        shipped_date=shipped_date(shipment),  # the plant's day, not UTC's (S9)
        customer_name=customer.name,
        customer_address=customer.address or None,
        carrier=shipment.carrier or None,
        tracking_number=shipment.tracking_number or None,
        reference=shipment.reference or None,
        expected_delivery=shipment.expected_delivery,
        orders=orders,
        items=items,
        total_units=units,
        shipped_by=_name(shipment.shipped_by),
        issued_by=_name(user),
        authorized_by=(_name(user) if user is not None
                       and user.has_tenant_perm('approve_disposition', tenant) else None),
        work_done=" or ".join(kinds) if kinds else "manufactured",
        declined_work=[DeclinedWork(unit=u, code=c, name=names.get(c)) for u, c in declined],
        concessions=concession_lines,
        supplied=supplied,
        customer_property=customer_property,
        issued_date=tenant_today(tenant),
    )


class _ShipmentAdapter(ReportAdapter):
    context_model_class = ShipmentDocumentContext
    param_serializer_class = ShipmentParamsSerializer

    def build_context(self, validated_params, user, tenant) -> ShipmentDocumentContext:
        from Tracker.models import CustomerShipment
        # tenant-safe: explicit tenant filter (defense-in-depth)
        shipment = (CustomerShipment.unscoped.filter(tenant=tenant)
                    .select_related("customer", "shipped_by")
                    .get(id=validated_params["shipment_id"]))
        return build_shipment_document_context(shipment, tenant, user)


class PackingListAdapter(_ShipmentAdapter):
    """What is in the box, for the customer's receiving. No prices."""

    name = "packing_list"
    title = "Packing List"
    template_path = "packing_list.typ"

    def get_filename(self, validated_params) -> str:
        return f"packing_list_{validated_params.get('shipment_id', 'unknown')}.pdf"


class ShipmentCocAdapter(_ShipmentAdapter):
    """Certificate of Conformance for everything on one shipment."""

    name = "shipment_coc"
    title = "Certificate of Conformance"
    template_path = "shipment_coc.typ"

    def build_context(self, validated_params, user, tenant) -> ShipmentDocumentContext:
        from Tracker.models import CustomerShipment
        # tenant-safe: explicit tenant filter (defense-in-depth)
        shipment = (CustomerShipment.unscoped.filter(tenant=tenant)
                    .select_related("customer", "shipped_by")
                    .get(id=validated_params["shipment_id"]))
        if not certifiable_items(shipment):
            raise serializers.ValidationError(
                "Nothing on this shipment can be certified: its units are going back "
                "unrepaired at the customer's request, or it carries only the customer's "
                "own material. The packing list and the \"returned as received\" note "
                "cover those.")
        return build_shipment_document_context(shipment, tenant, user, certifiable_only=True)

    def get_filename(self, validated_params) -> str:
        return f"coc_{validated_params.get('shipment_id', 'unknown')}.pdf"
