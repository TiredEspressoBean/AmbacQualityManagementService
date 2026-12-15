"""Recording what actually went into a rebuilt unit, and finishing the job.

The as-built record. Once a unit ships, this is the only place that answers "where
did this component come from" — see `Documents/REMAN_REBUILD_LOOP_DESIGN.md` §6.5.

`AssemblyUsage` carries it, widened for this: a repair-and-return rebuild has a Core
as parent and `HarvestedComponent`s as children, because those components are the
customer's property and never became stock. Same nullable-pair shape as
`StepExecution.part`/`core`.
"""
from __future__ import annotations

from django.core.exceptions import ValidationError
from django.db import transaction


@transaction.atomic
def install_component(core, *, harvested=None, part=None, user, bom_line=None, step=None):
    """Record a component going into a core under rebuild.

    Exactly one of `harvested` (the customer's own, off this unit) or `part` (a stock
    item) — which mirrors the two supply worlds a slot can be filled from.

    Refuses a component belonging to a DIFFERENT core: reinstalling one unit's part
    into another is precisely what `reserved_for_core` exists to prevent, and a
    repair-and-return customer's components are their property.
    """
    from Tracker.models import AssemblyUsage
    from Tracker.services.reman.reservation import assert_core_allowed

    if (harvested is None) == (part is None):
        raise ValidationError("Install exactly one of a harvested component or a part.")
    if core.status != 'IN_REBUILD':
        raise ValidationError(
            f"{core.core_number} is {core.get_status_display()} — components can only be "
            "installed into a unit under rebuild."
        )

    if harvested is not None:
        if harvested.core_id != core.id:
            raise ValidationError(
                f"{harvested} came out of a different core. A repair-and-return unit is "
                "rebuilt with its own components."
            )
        if harvested.is_scrapped:
            raise ValidationError(f"{harvested} was scrapped and cannot be installed.")
        # Accepted to stock, or fitted elsewhere: not free (the rule accept reads too).
        from Tracker.services.reman.harvested_component import taken_refusal
        refusal = taken_refusal(harvested)
        if refusal:
            raise ValidationError(refusal)
    else:
        # A reserved part may only serve the core it is reserved to — that core, not any
        # unit on its work order (teardown batches mix customers; reman hunt round 2, 14).
        assert_core_allowed(part, core)
        # A customer's own unit takes only its own parts: the pool lane is closed to it
        # (rebuild._pool_candidates), and the API reached it anyway (reman hunt round 3, 11).
        if not core.allows_pooled_harvest and part.reserved_for_core_id != core.id:
            raise ValidationError(
                f"{core.core_number} goes back to its customer and is rebuilt with its own "
                f"components; {part.ERP_id} isn't one of them.")

    # One component is in one unit at a time; removing it (AssemblyUsage.remove) frees it.
    fitted = (AssemblyUsage.objects.installed()  # tenant-safe: .objects auto-scopes
              .filter(**({'component_harvested': harvested} if harvested is not None
                         else {'component': part}))
              .select_related('assembly').first())
    if fitted is not None:
        raise ValidationError(
            f"{harvested or part} is already installed in {fitted.assembly}. Remove it "
            "there first.")
    if part is not None:
        # Re-read at install: the plan offered it when it was in stock (round 3, 11).
        from Tracker.models import PartsStatus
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

    # Through the one install (services/mes/assembly_usage): a stock part goes out of
    # stock as it goes in.
    from Tracker.services.mes.assembly_usage import install_assembly_usage
    return install_assembly_usage(
        tenant=core.tenant,
        # The unit being rebuilt is the core's part.
        assembly=core.part,
        component_harvested=harvested,
        component=part,
        bom_line=bom_line,
        step=step,
        user=user,
    )


@transaction.atomic
def complete_rebuild(core, user=None):
    """End a rebuild. A repair-and-return unit is REBUILT, ready to go back to its
    customer; an exchange unit is REBUILT_TO_STOCK — finished reman goods, same identity.

    Deliberately does NOT check that every slot was filled. The as-built record is what
    went in, and a unit can legitimately ship with a slot resolved differently than
    proposed — that is what curation is for. Asserting completeness here would make the
    proposal authoritative over what the bench actually did, which is backwards.
    """
    if core.status != 'IN_REBUILD':
        raise ValidationError(
            f"{core.core_number} is {core.get_status_display()} — only a unit under "
            "rebuild can be completed."
        )
    core.status = 'REBUILT' if core.returns_to_customer else 'REBUILT_TO_STOCK'
    core.save(update_fields=['status', 'updated_at'])
    from Tracker.services.reman.core_part import sync_part_status
    sync_part_status(core)
    return core
