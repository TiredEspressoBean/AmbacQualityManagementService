"""
AssemblyUsage aggregate services: fitting a component into a unit, and taking it out.

A stock part fitted into a unit is consumed into it — INSTALLED, out of stock — and
goes back IN_STOCK when it is removed (user ruling 2026-12-15). The reman rebuild and
the API's create both install through here, so the part's status moves the same way
on every path.
"""
from __future__ import annotations

from django.utils import timezone

from Tracker.models import AssemblyUsage, core_stage_meaning


def install_assembly_usage(*, tenant, assembly, user, component=None, component_harvested=None,
                           bom_line=None, step=None, **fields) -> AssemblyUsage:
    """Fit a component into `assembly`: the usage row, and a stock part taken out of
    stock (INSTALLED). It stayed IN_STOCK, so it still counted as recovered stock —
    the next core planned it as a pool candidate — and read In Stock after its unit
    shipped (reman hunt round 2, 1).

    The one install, with its refusals (assert_installable) — the reman rebuild and the
    API's create both come here, so neither can fit what the other refuses (shop-floor
    round 3, c: the generic endpoint fitted a scrapped part, another core's reserved one,
    or one already fitted elsewhere).

    Raises:
        ValidationError: the component can't be fitted into this assembly (why)."""
    from django.db import transaction
    from Tracker.models import PartsStatus
    assert_installable(assembly, component=component, component_harvested=component_harvested,
                       bom_line=bom_line)
    with transaction.atomic():
        usage = AssemblyUsage.objects.create(
            tenant=tenant, assembly=assembly, component=component,
            component_harvested=component_harvested, bom_line=bom_line, step=step,
            installed_by=user, **fields)
        if component is not None and component.part_status == PartsStatus.IN_STOCK:
            was = component.part_status
            component.part_status = PartsStatus.INSTALLED
            component.save(update_fields=['part_status', 'updated_at'])
            from Tracker.services.mes.part_status import after_status_change
            after_status_change(component, was, component.part_status, user)
        # The component changed hands: its own order may be complete now (round 3, 3).
        if component is not None and component.work_order_id:
            from Tracker.services.mes.parts import recheck_work_order_completion
            recheck_work_order_completion(component.work_order)
    return usage


def assert_installable(assembly, *, component=None, component_harvested=None, bom_line=None) -> None:
    """Refuse a component that can't go into `assembly`: exactly one of a stock part or a
    harvested component; not scrapped, not taken (accepted to stock, or fitted); a stock
    part in stock, of the slot's type, fitted nowhere else. Into a core: the core under
    rebuild, its own harvested components only, and a reserved part only to the core it is
    reserved to — and a customer's own unit only its own parts.

    Raises:
        ValidationError: why it can't be fitted."""
    from django.core.exceptions import ValidationError
    from Tracker.models import PartsStatus
    from Tracker.services.reman.core_steps import core_of

    harvested, part = component_harvested, component
    if (harvested is None) == (part is None):
        raise ValidationError("Install exactly one of a harvested component or a part.")
    core = core_of(assembly) if assembly is not None else None
    if core is not None and core.status != 'IN_REBUILD':
        raise ValidationError(
            f"{core.core_number} is {core.get_status_display()} — components can only be "
            "installed into a unit under rebuild.")
    if harvested is not None:
        # A harvested component fits only its own core — into any other unit, core or
        # not, it goes through accept-to-stock first, which makes it a part (reman
        # round 4, 6: a customer's component went into an unrelated assembly).
        if core is None:
            raise ValidationError(
                f"{harvested} is a component harvested from {harvested.core.core_number}; it "
                "goes back into that unit only. Accept it to stock first to use it elsewhere.")
        if harvested.core_id != core.id:
            raise ValidationError(
                f"{harvested} came out of a different core. A repair-and-return unit is "
                "rebuilt with its own components.")
        if harvested.is_scrapped:
            raise ValidationError(f"{harvested} was scrapped and cannot be installed.")
        # Accepted to stock, or fitted elsewhere: not free (the rule accept reads too).
        from Tracker.services.reman.harvested_component import taken_refusal
        refusal = taken_refusal(harvested)
        if refusal:
            raise ValidationError(refusal)
        return
    if core is not None:
        # A reserved part may only serve the core it is reserved to — that core, not any
        # unit on its work order (teardown batches mix customers; reman hunt round 2, 14).
        from Tracker.services.reman.reservation import assert_core_allowed
        assert_core_allowed(part, core)
        # A customer's own unit takes only its own parts (reman hunt round 3, 11).
        if not core.allows_pooled_harvest and part.reserved_for_core_id != core.id:
            raise ValidationError(
                f"{core.core_number} goes back to its customer and is rebuilt with its own "
                f"components; {part.ERP_id} isn't one of them.")
    else:
        from Tracker.services.reman.reservation import is_reserved, raise_reserved
        if is_reserved(part):
            raise_reserved(part)
    # One component is in one unit at a time; removing it frees it.
    fitted = (AssemblyUsage.objects.installed()  # tenant-safe: .objects auto-scopes
              .filter(component=part).select_related('assembly').first())
    if fitted is not None:
        raise ValidationError(f"{part} is already installed in {fitted.assembly}. Remove it "
                              "there first.")
    # Re-read at install: what was offered may have moved since (round 3, 11).
    part.refresh_from_db(fields=['part_status', 'part_type'])
    if part.part_status != PartsStatus.IN_STOCK:
        raise ValidationError(
            f"{part.ERP_id} is {part.get_part_status_display().lower()}, not in stock; it "
            "can't be fitted.")
    wanted = bom_line.component_type_id if bom_line is not None else None
    if wanted and part.part_type_id != wanted:
        raise ValidationError(
            f"{part.ERP_id} is a {part.part_type}, not the {bom_line.component_type} this "
            "slot takes.")
    # A recovered part (harvested from another unit) only on a line that allows recovery —
    # the one rule (mes/bom.line_allows_recovery) the plan, demand, staging and
    # consumption read (reman round 4, 3). A unit's own part going back is its own.
    if bom_line is not None:
        from Tracker.models import HarvestedComponent
        from Tracker.services.mes.bom import line_allows_recovery
        source = HarvestedComponent.objects.filter(component_part=part).first()  # tenant-safe: keyed to an in-tenant part
        own = source is not None and core is not None and source.core_id == core.id
        if source is not None and not own and not line_allows_recovery(bom_line):
            raise ValidationError(
                f"{part.ERP_id} is a recovered part, and this line takes a new "
                f"{bom_line.component_type} every time.")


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

    from Tracker.services.reman.core import LEFT_STAGES
    core = core_of(usage.assembly) if usage.assembly_id else None
    if core is not None and core.status in LEFT_STAGES:
        raise ValidationError(
            f"{core.core_number} has already gone ({core.get_status_display()}) — its as-built "
            "record stands; raise an RMA to bring it back.")
    # Any other assembly that has gone to the customer: the same (12/15 ruling) — only
    # reman cores were guarded, so a component came out of a shipped unit's as-built
    # record (quality hunt 1 round 5, 9). The status table's "at the customer".
    from Tracker.models import part_status_meaning as status_meaning
    assembly = usage.assembly if usage.assembly_id else None
    if core is None and assembly is not None:
        assembly.refresh_from_db(fields=['part_status'])
        if assembly.part_status in status_meaning.AT_THE_CUSTOMER:
            raise ValidationError(
                f"{assembly.ERP_id} has already gone ({assembly.get_part_status_display()}) — its "
                "as-built record stands; raise an RMA to bring it back.")
    # A finished unit goes back to work: the order its finishing closed reopens with it
    # (core.order_to_reopen, the rule Reopen core and a corrected decline read) — it was
    # left in rebuild on a closed order (reman hunt round 3, 4).
    reopen = None
    if core is not None and core.status in core_stage_meaning.BUILT:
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
            was = part.part_status
            part.part_status = PartsStatus.IN_STOCK
            part.save(update_fields=['part_status', 'updated_at'])
            from Tracker.services.mes.part_status import after_status_change
            after_status_change(part, was, part.part_status, user)
        if part is not None and part.work_order_id:
            from Tracker.services.mes.parts import recheck_work_order_completion
            recheck_work_order_completion(part.work_order)
        if core is not None and core.status in core_stage_meaning.BUILT:
            from Tracker.services.reman.core_part import sync_part_status
            who = (user.get_full_name() or user.get_username()) if user else 'system'
            why = (reason or '').strip().rstrip('.')
            from Tracker.services.core.clock import tenant_today
            line = (f"{tenant_today(core.tenant):%Y-%m-%d} {who}: back to rebuild — {usage.component or usage.component_harvested} "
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
