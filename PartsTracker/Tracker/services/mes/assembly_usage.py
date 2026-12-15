"""
AssemblyUsage aggregate services: fitting a component into a unit, and taking it out.

A stock part fitted into a unit is consumed into it — INSTALLED, out of stock — and
goes back IN_STOCK when it is removed (user ruling 2026-12-15). The reman rebuild and
the API's create both install through here, so the part's status moves the same way
on every path.
"""
from __future__ import annotations

from django.utils import timezone

from Tracker.models import AssemblyUsage


def install_assembly_usage(*, tenant, assembly, user, component=None, component_harvested=None,
                           bom_line=None, step=None, **fields) -> AssemblyUsage:
    """Fit a component into `assembly`: the usage row, and a stock part taken out of
    stock (INSTALLED). It stayed IN_STOCK, so it still counted as recovered stock —
    the next core planned it as a pool candidate — and read In Stock after its unit
    shipped (reman hunt round 2, 1)."""
    from django.db import transaction
    from Tracker.models import PartsStatus
    with transaction.atomic():
        usage = AssemblyUsage.objects.create(
            tenant=tenant, assembly=assembly, component=component,
            component_harvested=component_harvested, bom_line=bom_line, step=step,
            installed_by=user, **fields)
        if component is not None and component.part_status == PartsStatus.IN_STOCK:
            component.part_status = PartsStatus.INSTALLED
            component.save(update_fields=['part_status', 'updated_at'])
    return usage


def remove_assembly_usage(
    usage: AssemblyUsage,
    user,
    reason: str = '',
) -> AssemblyUsage:
    """Mark a component as removed from the assembly.

    A reman unit finished and ready to go back goes back to In Rebuild — it's missing
    a component now, so it isn't ready to ship until the slot is filled again (user
    decision 2026-10-26). A unit that has already left can't have components removed.
    """
    from django.core.exceptions import ValidationError
    from django.db import transaction
    from Tracker.services.reman.core_steps import core_of

    core = core_of(usage.assembly) if usage.assembly_id else None
    if core is not None and core.status in ('RETURNED', 'RETURNED_UNREPAIRED', 'SHIPPED'):
        raise ValidationError(
            f"{core.core_number} has already gone ({core.get_status_display()}) — its as-built "
            "record stands; raise an RMA to bring it back.")
    # A finished unit goes back to work: the order its finishing closed reopens with it
    # (core.order_to_reopen, the rule Reopen core and a corrected decline read) — it was
    # left in rebuild on a closed order (reman hunt round 3, 4).
    reopen = None
    if core is not None and core.status in ('REBUILT', 'REBUILT_TO_STOCK'):
        from Tracker.services.reman.core import order_to_reopen
        try:
            reopen = order_to_reopen(core, 'IN_REBUILD')
        except ValueError as exc:
            raise ValidationError(str(exc))
    with transaction.atomic():
        usage.removed_at = timezone.now()
        usage.removed_by = user
        usage.removal_reason = reason
        usage.save()
        # Out of the unit: back in stock.
        from Tracker.models import PartsStatus
        part = usage.component
        if part is not None and part.part_status == PartsStatus.INSTALLED:
            part.part_status = PartsStatus.IN_STOCK
            part.save(update_fields=['part_status', 'updated_at'])
        if core is not None and core.status in ('REBUILT', 'REBUILT_TO_STOCK'):
            from Tracker.services.reman.core_part import sync_part_status
            who = (user.get_full_name() or user.get_username()) if user else 'system'
            why = (reason or '').strip().rstrip('.')
            line = (f"{timezone.now():%Y-%m-%d} {who}: back to rebuild — {usage.component or usage.component_harvested} "
                    f"removed{f': {why}' if why else ''}.")
            if reopen is not None:
                from Tracker.services.reman.core import reopen_order_with
                reopen_order_with(core, reopen, user, f"{usage.component or usage.component_harvested} removed"
                                  f"{f': {why}' if why else ''}")
            core.status = 'IN_REBUILD'
            core.condition_notes = f"{core.condition_notes}\n{line}".strip()
            core.save(update_fields=['status', 'condition_notes', 'updated_at'])
            sync_part_status(core)
    return usage
