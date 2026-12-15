"""
Certificate of destruction — a customer's unit destroyed under their order's contract.

An order may require that units not returned to the customer are destroyed
(`Orders.destroy_unreturned_units`, batch 34b, 2026-12-15). When the customer releases
such a unit, it is scrapped as CONTRACT_DESTRUCTION with a destruction record on the
core: how, when, by whom and who witnessed it, plus what was taken out of it and
destroyed with it. This prints that record for the customer.

Refused for a core not destroyed per contract: a certificate for a unit that wasn't
destroyed is the one thing it must never say.
"""
from __future__ import annotations

from datetime import date
from typing import Optional

from pydantic import BaseModel
from rest_framework import serializers

from Tracker.reports.adapters.base import ReportAdapter
from Tracker.services.core.clock import plant_date, tenant_today


def _who(user) -> Optional[str]:
    if user is None:
        return None
    return (user.get_full_name() or "").strip() or getattr(user, "email", None) or str(user)


class DestroyedComponent(BaseModel):
    component: str
    identifier: str


class CertificateOfDestructionContext(BaseModel):
    our_org: str
    customer_name: Optional[str] = None
    core_number: str
    serial: Optional[str] = None
    part_type: str
    order: Optional[str] = None
    released_on: Optional[date] = None
    released_by_contact: Optional[str] = None
    release_reference: Optional[str] = None
    method: str
    destroyed_on: Optional[date] = None
    destroyed_by: Optional[str] = None
    witness: Optional[str] = None
    note: Optional[str] = None
    components: list[DestroyedComponent] = []
    issued_by: Optional[str] = None
    issued_date: date


class CoreDestroyedParamsSerializer(serializers.Serializer):
    """{"core_id": <uuid>} — a core in the requesting user's tenant, destroyed per contract."""
    core_id = serializers.UUIDField()

    def validate_core_id(self, value):
        from Tracker.models import Core
        user = self.context.get("user") or getattr(self.context.get("request"), "user", None)
        if user is None:
            raise serializers.ValidationError("Authenticated user required.")
        tenant = getattr(user, "_current_tenant", None) or getattr(user, "tenant", None)
        if tenant is None:
            raise serializers.ValidationError("No tenant context on user.")
        # tenant-safe: explicit tenant filter
        core = Core.unscoped.filter(id=value, tenant=tenant, archived=False).first()
        if core is None:
            raise serializers.ValidationError(f"Core {value} not found.")
        if core.status != 'SCRAPPED' or not core.destruction_method:
            raise serializers.ValidationError(
                f"{core.core_number} wasn't destroyed per contract — there is nothing to "
                "certify.")
        return value


def build_certificate_of_destruction_context(core, tenant, user=None) -> CertificateOfDestructionContext:
    part = core.part
    order = part.order if part is not None else None
    components = [
        DestroyedComponent(
            component=hc.component_type.name,
            identifier=(hc.component_part.ERP_id if hc.component_part_id
                        else (hc.position or hc.original_part_number or "—")))
        for hc in (core.harvested_components.filter(archived=False, is_scrapped=True)
                   .select_related('component_type', 'component_part')
                   .order_by('component_type__name', 'position'))
    ]
    return CertificateOfDestructionContext(
        our_org=tenant.name,
        customer_name=core.customer.name if core.customer_id else None,
        core_number=core.core_number,
        serial=core.serial_number or None,
        part_type=core.core_type.name,
        order=(order.order_number or order.name) if order is not None else None,
        released_on=plant_date(core.customer_released_at, tenant),
        released_by_contact=core.customer_release_contact or None,
        release_reference=core.customer_release_reference or None,
        method=core.get_destruction_method_display() or "—",
        destroyed_on=core.destroyed_on,
        destroyed_by=_who(core.destroyed_by),
        witness=core.destruction_witness or None,
        note=core.scrap_note or None,
        components=components,
        issued_by=_who(user),
        issued_date=tenant_today(tenant),
    )


class CertificateOfDestructionAdapter(ReportAdapter):
    """For a customer's unit destroyed under their order's contract."""

    name = "certificate_of_destruction"
    title = "Certificate of Destruction"
    template_path = "certificate_of_destruction.typ"
    context_model_class = CertificateOfDestructionContext
    param_serializer_class = CoreDestroyedParamsSerializer

    def build_context(self, validated_params, user, tenant) -> CertificateOfDestructionContext:
        from Tracker.models import Core
        # tenant-safe: explicit tenant filter (defense-in-depth)
        core = (Core.unscoped.filter(tenant=tenant)
                .select_related('core_type', 'customer', 'part__order', 'destroyed_by')
                .get(id=validated_params["core_id"]))
        return build_certificate_of_destruction_context(core, tenant, user)

    def get_filename(self, validated_params) -> str:
        return f"certificate_of_destruction_{validated_params.get('core_id', 'unknown')}.pdf"
