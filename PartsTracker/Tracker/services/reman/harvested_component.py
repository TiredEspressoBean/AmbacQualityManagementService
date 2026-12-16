"""
HarvestedComponent aggregate services.

Scrap a component or accept it into inventory as a Parts record.
Life-tracking transfer is kept on the model for now (`_transfer_life_tracking`)
because it straddles the reman → life_tracking aggregate boundary and
has no other callers.
"""
from __future__ import annotations

from django.utils import timezone

from Tracker.models import HarvestedComponent


def fitted_usage(component):
    """The live AssemblyUsage of `component` in a unit, or None."""
    from Tracker.models import AssemblyUsage
    return (AssemblyUsage.objects.installed()  # tenant-safe: .objects auto-scopes
            .filter(component_harvested=component).select_related('assembly').first())


def taken_refusal(component) -> str | None:
    """Why a harvested component isn't free — to fit into a unit, or to accept to stock —
    or None. The one rule both read (reman hunt round 2, 2): fitted and accepted are
    exclusive. A component fitted in a unit was accepted to stock as well (a duplicate
    identity in two places), and one accepted to stock was fitted as the customer's own.
    Scrapped, accepted (a part of its own now) or fitted: taken."""
    if component.is_scrapped:
        return f"{component} was scrapped."
    if component.component_part_id:
        return (f"{component} was already accepted to stock as "
                f"{component.component_part.ERP_id}; install that part instead.")
    fitted = fitted_usage(component)
    if fitted is not None:
        return f"{component} is already installed in {fitted.assembly}; remove it there first."
    return None


def accept_refusal(component) -> str | None:
    """Why a harvested component can't be accepted to stock, or None: taken
    (taken_refusal), or from a core its order requires destroyed (core.destroy_refusal,
    the rule releasing the whole core reads). The page reads it to offer Accept."""
    from Tracker.services.reman.core import destroy_refusal
    return taken_refusal(component) or destroy_refusal(component.core)


def scrap_component(
    component: HarvestedComponent,
    user,
    reason: str = '',
) -> HarvestedComponent:
    """Mark a harvested component as scrapped — the one scrap, by hand or by a SCRAP
    finding (user ruling 2026-12-15; reman hunt round 3, 6). Fitted in a unit still on
    the floor, it comes out on the as-built with the reason and its slot reopens; the
    stock part it became is scrapped too; a unit that has gone refuses (raise an RMA).

    Raises:
        ValueError: component is already scrapped.
        ValidationError: it's fitted in a unit that has gone.
    """
    from django.db import transaction
    if component.is_scrapped:
        raise ValueError("Component already scrapped")

    with transaction.atomic():
        _scrap_out_of_units(component, user, reason)
        component.is_scrapped = True
        component.scrap_reason = reason
        component.scrapped_at = timezone.now()
        component.scrapped_by = user
        component.condition_grade = 'SCRAP'
        component.save()
    return component


def _scrap_out_of_units(component, user, reason: str) -> None:
    """Out of any unit `component` (or the stock part it became) is fitted in — removed
    on the as-built record with `reason`, its slot open for a replacement — and that
    stock part scrapped, never left in stock with a scrapped source. A unit that has gone
    refuses (remove_assembly_usage's own check). It stayed fitted, and in stock, as
    though nothing had been found (reman hunt round 2, 7; round 3, 6)."""
    from Tracker.models import AssemblyUsage, PartsStatus
    from Tracker.services.mes.assembly_usage import remove_assembly_usage
    part = component.component_part if component.component_part_id else None
    usages = [u for u in (
        fitted_usage(component),
        AssemblyUsage.objects.installed().filter(component=part).first()  # tenant-safe: .objects auto-scopes
        if part is not None else None) if u is not None]
    for usage in usages:
        remove_assembly_usage(usage, user, reason=reason)   # refuses a unit that has gone
    if part is not None:
        part.refresh_from_db()
        if part.part_status != PartsStatus.SCRAPPED:
            from Tracker.services.mes.part_status import scrap_part
            scrap_part(part, reason=reason or "Its harvested component was scrapped", user=user)


def accept_component_to_inventory(
    component: HarvestedComponent,
    user,
    erp_id: str | None = None,
    transfer_life: bool = True,
):
    """Accept a component into inventory by creating a Parts record.

    Generates a default ERP id if one isn't provided. Optionally
    transfers applicable life-tracking records from the parent Core to
    the new Part.

    When the parent core does NOT allow pooled harvest — a repair-and-return unit,
    which goes back to the customer it came from — the new part is reserved to that
    core. Otherwise it enters stock unreserved, like any other inventory.

    Raises:
        ValueError: component is scrapped, or already accepted to inventory.
    """
    from Tracker.models import Parts, PartsStatus

    if component.is_scrapped:
        raise ValueError("Cannot accept scrapped component to inventory")
    if component.component_part:
        raise ValueError("Component already accepted to inventory")
    # Fitted in a unit: not free (taken_refusal, the rule install reads too). From a unit
    # its order requires destroyed: not ours to stock (destroy_refusal, as for the core).
    refusal = accept_refusal(component)
    if refusal:
        raise ValueError(refusal)

    if not erp_id:
        short_id = str(component.pk).replace('-', '')[:8].upper()
        prefix = component.component_type.ID_prefix or 'P'
        erp_id = f"HC-{component.core.core_number}-{prefix}{short_id}"

    part = Parts.objects.create(
        tenant=component.tenant,
        ERP_id=erp_id,
        part_type=component.component_type,
        # IN_STOCK, not PENDING. `_available_supply` counts only IN_STOCK, so a
        # recovered component left PENDING was invisible as supply and the exchange
        # premise — teardown feeds stock, rebuild consumes it — connected at neither
        # end. PENDING means "created, not yet started", which describes a unit to be
        # built, not a part on a shelf. Acceptance is already gated on the
        # `accept_component` permission (QA tier), so the accept IS the inspection.
        part_status=PartsStatus.IN_STOCK,
        # Reserved at CREATION rather than in a second write: between the two there
        # would be a window in which the customer's part sits in stock looking free,
        # and this is the one transition the reservation exists to cover.
        reserved_for_core=(
            None if component.core.allows_pooled_harvest else component.core
        ),
    )

    component.component_part = part
    component.save()

    if transfer_life:
        component._transfer_life_tracking(part)

    return part
