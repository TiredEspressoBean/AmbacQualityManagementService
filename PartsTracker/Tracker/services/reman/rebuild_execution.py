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
    repair-and-return customer's components are their property. Every refusal is the one
    install's (assembly_usage.assert_installable), which the API's create reads too.
    """
    # Through the one install (services/mes/assembly_usage): its refusals, and a stock
    # part out of stock as it goes in.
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
    fields = ['status', 'updated_at']
    if core.status == 'REBUILT_TO_STOCK' and core.part.order_id:
        # Stock (user ruling 12/29): it leaves the order it came in on — which keeps on the
        # core as the order it was received for — until it ships against the exchange
        # order it fulfils (shipping.ship). Left on, delivery credited the wrong order.
        core.received_for_order_id = core.part.order_id
        fields.append('received_for_order')
        core.part.order = None
        core.part.save(update_fields=['order'])
    core.save(update_fields=fields)
    from Tracker.services.reman.core_part import sync_part_status
    sync_part_status(core)
    return core
