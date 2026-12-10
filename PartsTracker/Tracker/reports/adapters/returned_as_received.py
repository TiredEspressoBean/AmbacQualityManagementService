"""
"Returned as received" — the paperwork for a customer's own unit going back unrepaired.

Two units go back as they came, with no Certificate of Conformance — nothing was made or
repaired to certify (user decisions 2026-10-22, 2026-11-30):

- a repair-and-return reman unit whose over-and-above scope the customer declined: its
  own serial and our core number, the findings behind the declined scope, and the
  customer's answer (who, how, their reference) from `record_authorisation`;
- a customer's returned unit (RMA) that QA decided to return unrepaired: its serial and
  our return number, what the customer reported and what we found, and QA's decision.

Offered beside the packing list for a shipment carrying such a unit; the CoC lists only
the units it can certify.
"""
from __future__ import annotations

from datetime import date
from typing import Optional

from pydantic import BaseModel

from Tracker.reports.adapters.base import ReportAdapter
from Tracker.reports.adapters.shipment_documents import ShipmentParamsSerializer, _name
from Tracker.services.core.clock import plant_date, tenant_today

# A customer's own unit going back without the repair (shipped, or ready to ship).
UNREPAIRED_STATUSES = ('DECLINED', 'RETURNED_UNREPAIRED')


class ReturnedUnit(BaseModel):
    serial: Optional[str] = None
    our_reference: str                # the core number, or the return (RMA) number
    part_type: str
    order: Optional[str] = None
    findings: list[str] = []          # "<repair name>: <why>" for each declined repair
    answered_on: Optional[date] = None
    answered_by: Optional[str] = None
    method: Optional[str] = None
    reference: Optional[str] = None


class ReturnedAsReceivedContext(BaseModel):
    our_org: str
    shipment_number: str
    shipped_date: Optional[date] = None
    customer_name: str
    units: list[ReturnedUnit] = []
    issued_by: Optional[str] = None
    issued_date: date


def unrepaired_cores(shipment):
    """The declined repair-and-return units on a shipment."""
    from Tracker.models import Core
    return list(Core.objects.filter(  # tenant-safe: scoped by the shipment's parts
        part__customer_shipment=shipment, status__in=UNREPAIRED_STATUSES)
        .select_related('part__part_type', 'part__work_order__related_order', 'part__order')
        .order_by('core_number'))


def _declined_findings(core) -> list[str]:
    """What the customer was asked about and said no to: each raised code not approved,
    named, with the finding behind it."""
    from Tracker.models import RepairCode
    from Tracker.services.reman.repair_routing import codes_needing_approval, raised_codes

    # Only what needed their approval: routine operations (a flow test, the base rebuild)
    # were never in the question.
    asked = set(codes_needing_approval(core))
    why = {c: w for c, w in raised_codes(core).items() if c in asked}
    names = dict(RepairCode.objects  # tenant-safe: .objects auto-scopes
                 # The code's current name, not a superseded version's (reports hunt 2a, K8).
                 .filter(code__in=list(why), archived=False, is_current_version=True)
                 .values_list('code', 'name'))
    out = []
    for code, reasons in why.items():
        label = names.get(code) or code
        out.append(f"{label}: {'; '.join(str(r) for r in reasons)}" if reasons else label)
    return out


def _returned_customer_units(shipment) -> list[ReturnedUnit]:
    """Customer returns going back unrepaired on this shipment (RMA_CLOSED), with what
    was reported and found, and QA's Return to customer decision."""
    from Tracker.models import CustomerReturn, QuarantineDisposition
    out = []
    for cr in (CustomerReturn.objects  # tenant-safe: scoped by the shipment's parts
               .filter(returned_part__customer_shipment=shipment,
                       returned_part__part_status='RMA_CLOSED')
               .select_related('returned_part__part_type').order_by('return_number')):
        p = cr.returned_part
        decision = (QuarantineDisposition.objects  # tenant-safe: keyed to an in-tenant part
                    .filter(part=p, archived=False, disposition_type='RETURN_TO_CUSTOMER')
                    .select_related('decision_authorized_by').order_by('-created_at').first())
        findings = [f"Customer reported: {cr.complaint}"]
        if decision is not None and decision.resolution_notes:
            findings.append(f"Our finding: {decision.resolution_notes}")
        decided_at = decision.decision_authorized_at if decision is not None else None
        out.append(ReturnedUnit(
            serial=p.ERP_id or None,
            our_reference=cr.return_number,
            part_type=p.part_type.name if p.part_type_id else "Unit",
            order=None,
            findings=findings,
            answered_on=plant_date(decided_at, shipment.tenant_id),
            answered_by=_name(decision.decision_authorized_by) if decision is not None else None,
            method=None,
            reference=cr.customer_reference or None,
        ))
    return out


def build_returned_as_received_context(shipment, tenant, user=None) -> ReturnedAsReceivedContext:
    units = []
    for core in unrepaired_cores(shipment):
        p = core.part
        wo = p.work_order
        order = p.order or (wo.related_order if wo is not None else None)
        units.append(ReturnedUnit(
            serial=core.serial_number or None,
            our_reference=core.core_number,
            part_type=p.part_type.name if p.part_type_id else "Unit",
            order=(order.order_number or order.name) if order is not None else None,
            findings=_declined_findings(core),
            answered_on=plant_date(core.authorisation_answered_at, tenant),
            answered_by=core.authorisation_contact or None,
            method=core.authorisation_method or None,
            reference=core.authorisation_reference or None,
        ))
    units.extend(_returned_customer_units(shipment))
    return ReturnedAsReceivedContext(
        our_org=tenant.name,
        shipment_number=shipment.shipment_number,
        shipped_date=plant_date(shipment.shipped_at, tenant),
        customer_name=shipment.customer.name,
        units=units,
        issued_by=_name(user),
        issued_date=tenant_today(tenant),
    )


class ReturnedAsReceivedAdapter(ReportAdapter):
    """For a customer's unit returned without repair at their request."""

    name = "returned_as_received"
    title = "Returned As Received"
    template_path = "returned_as_received.typ"
    context_model_class = ReturnedAsReceivedContext
    param_serializer_class = ShipmentParamsSerializer

    def build_context(self, validated_params, user, tenant) -> ReturnedAsReceivedContext:
        from Tracker.models import CustomerShipment
        # tenant-safe: explicit tenant filter (defense-in-depth)
        shipment = (CustomerShipment.unscoped.filter(tenant=tenant)
                    .select_related("customer")
                    .get(id=validated_params["shipment_id"]))
        return build_returned_as_received_context(shipment, tenant, user)

    def get_filename(self, validated_params) -> str:
        return f"returned_as_received_{validated_params.get('shipment_id', 'unknown')}.pdf"
