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


def build_shipment_document_context(shipment, tenant, user=None, *,
                                    certifiable_only=False) -> ShipmentDocumentContext:
    """Caller is responsible for tenant filtering on the shipment query.

    `certifiable_only` (the CoC): leave out a customer's unit going back unrepaired —
    nothing was done to it to certify; it gets the "returned as received" note."""
    from Tracker.reports.adapters.returned_as_received import UNREPAIRED_STATUSES
    groups: dict = {}
    orders: list[str] = []
    kinds: list[str] = []
    declined: list[tuple[str, str]] = []   # (unit label, code)
    for p in (shipment.parts.select_related(  # tenant-safe: reverse FK from a scoped shipment
            "part_type", "order", "work_order__related_order", "work_order__order_line",
            "core_role")
            .order_by("ERP_id")):
        core = getattr(p, "core_role", None)
        if certifiable_only and core is not None and core.status in UNREPAIRED_STATUSES:
            continue
        # A customer's returned unit going back unrepaired (RMA_CLOSED): nothing done to
        # certify, as for a declined reman unit (customer returns, 2026-11-30).
        if certifiable_only and p.part_status == "RMA_CLOSED":
            continue
        wo = p.work_order
        order = p.order or (wo.related_order if wo is not None else None)
        order_no = (order.order_number or order.name) if order is not None else None
        line = wo.order_line.line_number if wo is not None and wo.order_line_id else None
        key = (order_no or "", line or 0, p.part_type.name if p.part_type_id else "—")
        if core is not None and core.fulfilment_mode == "REPAIR_RETURN":
            # Their own unit coming back: they know it by its serial, not our number.
            label = (f"{core.serial_number} ({core.core_number})"
                     if core.serial_number else core.core_number)
            kind = "repaired"
            declined.extend((label, code) for code in (core.declined_repair_codes or []))
        elif core is not None:
            label, kind = p.ERP_id, "remanufactured"
        else:
            label, kind = p.ERP_id, "manufactured"
        if kind not in kinds:
            kinds.append(kind)
        groups.setdefault(key, []).append(label)
        if order_no and order_no not in orders:
            orders.append(order_no)
    items = [ShipmentItem(order=k[0] or None, line=k[1] or None, part_type=k[2],
                          quantity=str(len(v)), serials=v)
             for k, v in sorted(groups.items())]
    units = sum(len(v) for v in groups.values())
    from Tracker.services.mes.shipping import shipment_lots, shipped_quantity, shipped_date
    for lot in shipment_lots(shipment):
        # What went on this shipment, not the lot's received quantity (supply round 1, S4).
        went = shipped_quantity(lot, shipment)
        qty = f"{went:f}".rstrip("0").rstrip(".") if "." in f"{went:f}" else f"{went:f}"
        items.append(ShipmentItem(part_type=lot.item_name or "Material",
                                  quantity=f"{qty} {lot.unit_of_measure}".strip(),
                                  serials=[f"Lot {lot.lot_number}"]))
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
        ctx = build_shipment_document_context(shipment, tenant, user, certifiable_only=True)
        if not ctx.items:
            raise serializers.ValidationError(
                "Nothing on this shipment can be certified: its units are going back "
                "unrepaired at the customer's request. Issue the \"returned as received\" "
                "note instead.")
        return ctx

    def get_filename(self, validated_params) -> str:
        return f"coc_{validated_params.get('shipment_id', 'unknown')}.pdf"
