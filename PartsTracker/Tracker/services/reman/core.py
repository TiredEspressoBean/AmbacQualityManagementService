"""
Core aggregate services.

State-transition logic for the Core lifecycle: disassembly start/completion,
scrapping, and credit issuance.
"""
from __future__ import annotations

from django.db.models import Q
from django.utils import timezone

from Tracker.models import AssemblyUsage, Core, core_stage_meaning
from Tracker.services.core.clock import tenant_today
from Tracker.services.reman.core_part import sync_part_status


def start_core_disassembly(core: Core, user) -> Core:
    """Transition a Core from RECEIVED to IN_DISASSEMBLY: its reman starts.

    Every way a reman starts comes here — the first step's Start Work, the Start
    teardown buttons, an advance — so this is where its start is judged and counted
    (gate review 2026-11-11, complete mediation): the start floor (holds, life limits
    including the reman-cycle count) refuses it, and a start that goes ahead counts one
    more reman on the core's reman-cycle limits.

    Raises:
        ValueError: core is not in RECEIVED status.
        gates.StartRefused: a start gate refuses it.
    """
    if core.status != 'RECEIVED':
        raise ValueError(f"Cannot start disassembly - core is {core.status}")
    from Tracker.services.life_tracking.reman_cycles import count_reman_start
    from Tracker.services.mes.gates import StartContext, StartRefused, floor_blockers
    part = core.part
    refused = floor_blockers(StartContext(part=part, step=part.step,
                                          work_order=part.work_order, operator=user))
    if refused:
        raise StartRefused(refused)
    count_reman_start(core)
    core.status = 'IN_DISASSEMBLY'
    core.disassembly_started_at = timezone.now()
    core.save()
    sync_part_status(core)
    return core


def complete_core_disassembly(core: Core, user) -> Core:
    """Transition a Core from IN_DISASSEMBLY to DISASSEMBLED.

    Raises:
        ValueError: core is not in IN_DISASSEMBLY status.
    """
    if core.status != 'IN_DISASSEMBLY':
        raise ValueError(f"Cannot complete disassembly - core is {core.status}")
    core.status = 'DISASSEMBLED'
    core.disassembly_completed_at = timezone.now()
    core.disassembled_by = user
    core.save()
    sync_part_status(core)
    return core


def override_teardown_completion(core: Core, user, reason: str) -> Core:
    """Close a teardown by hand, outside its route (user decision 2026-10-28, B4).

    Finishing the teardown route closes it on its own; this is the override, so it
    needs a reason, recorded as an edit of the core's status with the person.

    Raises:
        ValueError: no reason, or the core isn't in teardown.
    """
    from django.contrib.contenttypes.models import ContentType
    from django.db import transaction
    from Tracker.models import RecordEdit

    reason = (reason or '').strip()
    if not reason:
        raise ValueError("Say why the teardown is being completed by hand")
    with transaction.atomic():
        RecordEdit.objects.create(
            tenant=core.tenant, content_type=ContentType.objects.get_for_model(Core),
            object_id=core.id, field_name='status', old_value=core.status,
            new_value='DISASSEMBLED', reason=reason, edited_by=user)
        return complete_core_disassembly(core, user)


def scrap_core(core: Core, reason: str = '', *, category: str = '', ncr=None,
               by_disposition: bool = False, user=None, destruction: dict | None = None) -> Core:
    """Mark a Core as scrapped, with a structured reason (batch 34b, 2026-12-15).

    Works at any point, not only before teardown: a core is just as often found
    unusable DURING disassembly — cracked housing, corrosion past limits — and that is
    the third end state beside rebuild and harvest. Which way it may be scrapped is
    `scrap_route`: directly while it's being worked or declined; only by a SCRAP
    disposition once it is rebuilt (`by_disposition`, category NONCONFORMANCE, `ncr`
    linked); not at all once gone.

    `reason` is the note. `category` is required, on every path (a disposition's is
    NONCONFORMANCE); OTHER and CONDITION_NOT_INSPECTED need a note saying what.

    Destruction is triggered by disposal, not by its reason (user ruling 2026-12-15, FAA
    AC 21-38 / OEM "not returned shall be destroyed" clauses): on an order that requires
    it, EVERY scrap of the unit needs the destruction record — `destruction` ({method,
    on, witness}), or one already recorded on the core (a disposition decision records
    it first: record_destruction) — and keeps its real reason beside it. What was taken
    out of the unit is destroyed with it. CONTRACT_DESTRUCTION is the category only
    where no other applies: the customer released it and nothing is wrong with it.

    Raises:
        ValueError: already scrapped, gone, rebuilt (scrap by nonconformance), or the
            reason or destruction record is missing or wrong.
    """
    from django.db import transaction

    note = (reason or '').strip()
    if core.status == 'SCRAPPED':
        raise ValueError("Core is already scrapped")
    route = scrap_route(core.status)
    # Gone (returned, shipped, harvested): nothing here to scrap — the one rule the page
    # reads too. The API scrapped them (reman hunt round 3, 12).
    if route is None:
        raise ValueError(
            f"{core.core_number} is {core.get_status_display().lower()}; it's no longer here "
            "to scrap.")
    if route == SCRAP_BY_NONCONFORMANCE and not by_disposition:
        raise ValueError(
            f"{core.core_number} is {core.get_status_display().lower()}; a finished unit is "
            "scrapped through a nonconformance — raise one and disposition it Scrap.")
    destroy = must_destroy(core)
    released_for_destruction = destroy and core.customer_released_at is not None
    if by_disposition:
        category = 'NONCONFORMANCE'
    elif not category and released_for_destruction:
        category = 'CONTRACT_DESTRUCTION'
    elif category == 'CONTRACT_DESTRUCTION' and released_for_destruction:
        pass
    elif category in AUTOMATIC_SCRAP_CATEGORIES:
        raise ValueError(f"{dict(Core.SCRAP_REASON_CHOICES)[category]} is set by the system, "
                         "not chosen.")
    elif category not in dict(Core.SCRAP_REASON_CHOICES):
        raise ValueError(f"Choose why {core.core_number} is being scrapped.")
    if category in NOTE_REQUIRED_CATEGORIES and not note:
        raise ValueError(f"Say what — {dict(Core.SCRAP_REASON_CHOICES)[category].lower()} "
                         "needs a note.")
    if destroy:
        record_destruction(core, destruction, user, save=False)

    with transaction.atomic():
        if destroy:
            _destroy_taken_out(core, user)
        core.status = 'SCRAPPED'
        core.condition_grade = 'SCRAP'
        core.scrap_reason_category = category
        core.scrap_note = note
        core.scrap_ncr = ncr if by_disposition else None
        core.save()
        sync_part_status(core)
        # The unit's time in the flow is over, so the visit it was on ends too.
        from Tracker.services.mes.parts import end_open_executions
        end_open_executions(core.part)
    return core


# Set by the service, never chosen: a SCRAP disposition's, and the order's contract.
AUTOMATIC_SCRAP_CATEGORIES = ('NONCONFORMANCE', 'CONTRACT_DESTRUCTION')
NOTE_REQUIRED_CATEGORIES = ('OTHER', 'CONDITION_NOT_INSPECTED')


def part_needs_destruction(part) -> bool:
    """Scrapping `part` takes a destruction record: it plays a core whose order requires
    units not returned to be destroyed. What the scrap and decision forms read."""
    from Tracker.services.reman.core_steps import core_of
    core = core_of(part) if part is not None else None
    return core is not None and must_destroy(core)


def parts_needing_destruction(part_ids) -> set:
    """The ids among `part_ids` that part_needs_destruction answers yes for, in one
    query — what a list reads, so a page of rows doesn't cost two queries a row (the
    disposition list and Needs-you grew with every row: sweep 2026-12-15)."""
    return set(Core.objects.filter(  # tenant-safe: .objects auto-scopes
        Q(part__order__destroy_unreturned_units=True) | Q(received_for_order__destroy_unreturned_units=True),
        part_id__in=[p for p in part_ids if p])
        .values_list('part_id', flat=True))


def needs_destruction_in_list(serializer, obj, part_id_of=lambda r: r.part_id) -> bool:
    """For a serializer field reading part_needs_destruction: answered for the whole list
    it renders at once and kept in its context (`destroy_part_ids`) — the page's parts
    when it renders a list, `obj`'s alone otherwise. A caller that renders records one by
    one (Needs-you) puts the set in the context itself (and `destroy_part_ids_for`, the
    parts it covers)."""
    ctx = serializer.context
    pid = part_id_of(obj)
    if pid is None:
        return False
    if pid not in ctx.get('destroy_part_ids_for', ()):
        parent = getattr(serializer, 'parent', None)
        rows = getattr(parent, 'instance', None) if parent is not None else None
        rows = list(rows) if rows is not None and not isinstance(rows, dict) else [obj]
        asked = {part_id_of(r) for r in rows} | {pid}
        if isinstance(ctx, dict):
            ctx['destroy_part_ids'] = parts_needing_destruction(asked)
            ctx['destroy_part_ids_for'] = asked
        else:
            return pid in parts_needing_destruction({pid})
    return pid in ctx['destroy_part_ids']


def must_destroy(core: Core) -> bool:
    """The core's order says units not returned to the customer are destroyed
    (Orders.destroy_unreturned_units) — every unit on it inherits that."""
    # The order it came in on — kept as received_for_order once it's rebuilt to stock.
    order = core.received_for_order or (core.part.order if core.part_id else None)
    return bool(order is not None and order.destroy_unreturned_units)


def destroy_refusal(core: Core) -> str | None:
    """Why `core` can't feed stock, whole or a component at a time: its order requires
    units not returned to be destroyed. The one rule releasing the core to inventory and
    accepting one of its components read (sibling sweep 12/15, 1: a component accepted
    one by one slipped past the core's refusal)."""
    if must_destroy(core):
        return (f"{core.core_number}'s order requires units not returned to the customer to be "
                "destroyed; it can't be harvested. Scrap it — destroy.")
    return None


def record_destruction(core: Core, destruction: dict | None, user, *, save: bool = True) -> None:
    """The destruction record for a unit its order requires destroyed — the one rule every
    scrap path reads (scrap_core; a disposition decision records it before its cascade
    scraps the unit): method, date, who, and an optional witness. Without `destruction`,
    one already on the core stands; with neither, refused."""
    d = destruction or {}
    method = d.get('method') or ''
    if not method and core.destruction_method:
        return
    if method not in dict(Core.DESTRUCTION_METHOD_CHOICES):
        raise ValueError(f"{core.core_number}'s order requires units not returned to be "
                         "destroyed; record how (crushed, cut, drilled or other).")
    core.destruction_method = method
    core.destroyed_on = d.get('on') or tenant_today(core.tenant)
    core.destroyed_by = user if getattr(user, 'is_authenticated', False) else None
    core.destruction_witness = (d.get('witness') or '').strip()
    if save:
        core.save(update_fields=['destruction_method', 'destroyed_on', 'destroyed_by',
                                 'destruction_witness', 'updated_at'])


def _destroy_taken_out(core: Core, user) -> None:
    """What was taken out of a unit destroyed per contract goes with it: each component
    not already scrapped — the stock part it became too — unless it is fitted back in
    the unit itself, which is destroyed whole. Left in stock, the customer's parts
    outlived the destruction their contract requires."""
    from Tracker.services.reman.harvested_component import fitted_usage, scrap_component
    reason = f"Destroyed per contract with {core.core_number}"
    for hc in core.harvested_components.filter(is_scrapped=False, archived=False):
        usage = fitted_usage(hc)
        part = hc.component_part
        if usage is None and part is not None:
            usage = AssemblyUsage.objects.installed().filter(component=part).first()  # tenant-safe: .objects auto-scopes
        if usage is not None and usage.assembly_id == core.part_id:
            continue
        scrap_component(hc, user, reason=reason)


REOPENABLE_STAGES = core_stage_meaning.REOPENABLE
# Stages at which the unit is gone — left the building or consumed — with nothing left
# to scrap. Every other stage is still here: a rebuilt or declined unit found beyond use
# before it ships is scrapped like any other (by hand, or by a SCRAP disposition through
# core_part.scrap_if_core). The one rule — the core's serializer exposes it
# (`scrappable`) so the page offers Scrap where the server takes it (reman hunt round
# 3, 12: a returned, shipped or harvested core was scrapped through the API).
# Left the building: what comes back only on an RMA (a component isn't taken out of it).
LEFT_STAGES = core_stage_meaning.LEFT
GONE_STAGES = core_stage_meaning.GONE
# Finished units are scrapped only through a nonconformance with a SCRAP disposition,
# never directly (user ruling 2026-12-15, batch 34b).
NONCONFORMANCE_ONLY_STAGES = core_stage_meaning.BUILT
SCRAP_DIRECT = 'DIRECT'
SCRAP_BY_NONCONFORMANCE = 'NONCONFORMANCE'


def is_scrappable(stage: str) -> bool:
    return bool(stage) and stage not in GONE_STAGES


def scrap_route(stage: str) -> str | None:
    """How a core at `stage` may be scrapped: DIRECT (Scrap on its page), NONCONFORMANCE
    (only by a SCRAP disposition), or None (gone). The one rule; the serializers expose
    it and the page reads it."""
    if not is_scrappable(stage):
        return None
    return SCRAP_BY_NONCONFORMANCE if stage in NONCONFORMANCE_ONLY_STAGES else SCRAP_DIRECT


def _field_history(core: Core, field: str):
    """(old, new) for each logged change of ``field`` on this core, newest first."""
    import json
    from auditlog.models import LogEntry
    from django.contrib.contenttypes.models import ContentType

    for entry in (LogEntry.objects  # tenant-safe: by this core's own content type and pk
                  .filter(content_type=ContentType.objects.get_for_model(Core),
                          object_pk=str(core.pk), changes__has_key=field)
                  .order_by('-timestamp', '-id')):
        changes = json.loads(entry.changes) if isinstance(entry.changes, str) else entry.changes
        old, new = changes[field]
        yield (None if old in (None, 'None', '') else old), new


def stage_before(core: Core) -> str | None:
    """The stage the core was at before it reached its current one — from the audit log
    of its status changes (every stage write is a save, and every save is logged). None
    when that isn't on record."""
    for old, new in _field_history(core, 'status'):
        if new == core.status:
            return old
    return None


def order_its_ending_closed(core):
    """The core's work order when it is closed, whoever closed it — the shared rule
    (parts.order_its_ending_closed), read for the core's part."""
    from Tracker.services.mes.parts import order_its_ending_closed as for_part
    return for_part(core.part, label=core.core_number) if core.part_id else None


def order_to_reopen(core, stage: str):
    """The work order to reopen when `core` goes back to `stage` — the one rule every
    path that puts a core back to work reads (reopen, a corrected decline, a component
    removed from a finished unit: reman hunt round 3, 4/5). Back to a working stage: its
    order, when closed (order_its_ending_closed). Back to a stage that is
    itself an ending (REBUILT, REBUILT_TO_STOCK, DECLINED…): None — the order stays closed
    with its own completion, and nothing records it reopened."""
    from Tracker.services.reman.core_part import ENDED_STAGES
    if stage in ENDED_STAGES:
        return None
    return order_its_ending_closed(core)


def reopen_order_with(core, wo, user, reason: str) -> None:
    """Reopen `wo`, closed (order_its_ending_closed), for `core` put back to work,
    recording who and why. Reopen core and a corrected customer decline both use it (shop-floor close-out
    2026-12-09: the correction left the core in rebuild on a closed order). The shared
    rule: parts.reopen_order_closed_by."""
    from Tracker.services.mes.parts import reopen_order_closed_by
    reopen_order_closed_by(core.part, wo, user, reason, label=core.core_number)


def reopen_core(core: Core, user, reason: str) -> Core:
    """Undo a scrap or a return made by mistake (user ruling 2026-12-01: a QA Manager may).

    The core goes back to the stage it was at before, read from its history — refused
    when that isn't on record — and its part follows the stage. A core that left on a
    shipment is refused: voiding the shipment brings it back. A reason is required and
    kept as an edit of the core's status with the person.

    Raises:
        ValueError: no reason; not scrapped or returned; shipped; earlier stage unknown.
    """
    from django.contrib.contenttypes.models import ContentType
    from django.db import transaction
    from Tracker.models import RecordEdit

    reason = (reason or '').strip()
    if not reason:
        raise ValueError("Say why the core is being reopened.")
    if core.status not in REOPENABLE_STAGES:
        raise ValueError(
            f"{core.core_number} is {core.get_status_display().lower()}; only a scrapped or "
            "returned core is reopened.")
    shipment = core.part.customer_shipment if core.part_id else None
    if core.status == 'RETURNED' and shipment is not None and not shipment.is_voided:
        raise ValueError(
            f"{core.core_number} left on {shipment.shipment_number}. Void the shipment first.")
    if core.status == 'SCRAPPED' and core.destruction_method:
        raise ValueError(f"{core.core_number} was destroyed per contract; it can't be reopened.")
    earlier = stage_before(core)
    if earlier is None or earlier in REOPENABLE_STAGES:
        raise ValueError("This core's earlier stage isn't on record; it can't be reopened.")
    # Only a working stage reopens the order (order_to_reopen): back to REBUILT, say, it
    # was reopened and its completion wiped though nothing was left to do (5).
    wo = order_to_reopen(core, earlier)

    with transaction.atomic():
        RecordEdit.objects.create(
            tenant=core.tenant, content_type=ContentType.objects.get_for_model(Core),
            object_id=core.id, field_name='status', old_value=core.status,
            new_value=earlier, reason=reason, edited_by=user)
        fields = ['status', 'updated_at']
        if core.status == 'SCRAPPED' and core.condition_grade == 'SCRAP':
            # Scrapping set the grade; the grade it had before comes back with the stage.
            before = next((old for old, new in _field_history(core, 'condition_grade')
                           if new == 'SCRAP'), None)
            if before:
                core.condition_grade = before
                fields.append('condition_grade')
            # The notes say it was reopened, and why (walk 2026-12-01).
            core.condition_notes = f"{core.condition_notes}\nReopened: {reason}".strip()
            fields.append('condition_notes')
            # Not scrapped any more, so no scrap reason: a reopened core left in the
            # scrap-reason filter is a scrap that didn't happen. The audit log keeps it.
            core.scrap_reason_category, core.scrap_note, core.scrap_ncr = '', '', None
            fields += ['scrap_reason_category', 'scrap_note', 'scrap_ncr']
        if core.status == 'RETURNED':
            core.returned_at = None
            core.returned_by = None
            core.return_reference = ''
            fields += ['returned_at', 'returned_by', 'return_reference']
            # As for a scrap: the notes say it was reopened, and why (review 2026-12-01).
            core.condition_notes = f"{core.condition_notes}\nReopened: {reason}".strip()
            fields.append('condition_notes')
        if wo is not None:
            reopen_order_with(core, wo, user, reason)
        core.status = earlier
        # "Covers later findings" was that answer's alone; a reopened unit doesn't carry
        # it (user ruling 2026-12-17).
        if core.authorisation_covers_later:
            core.authorisation_covers_later = []
            fields.append('authorisation_covers_later')
        core.save(update_fields=fields)
        sync_part_status(core)
        # Back to work at its step (parts.put_back_to_work): no visit opened, the core
        # dropped out of the queue and a rollback refused it (pattern search 12/17, 2).
        # Its order was reopened above, the core's way.
        if core.part_id:
            from Tracker.services.mes.parts import put_back_to_work
            core.part.refresh_from_db()
            put_back_to_work(core.part, user, reason, reopen=False)
    return core


def issue_core_credit(core: Core) -> Core:
    """Mark core credit as issued.

    Raises:
        ValueError: no credit value is set on the core.
    """
    if not core.core_credit_value:
        raise ValueError("No credit value set for this core")
    core.core_credit_issued = True
    core.core_credit_issued_at = timezone.now()
    core.save()
    return core


def undo_core_credit(core: Core, user, reason: str) -> Core:
    """Take back a credit recorded as issued by mistake (user ruling 2026-12-02). The
    fields are informational — the credit itself lives in accounting — but a wrong
    record must be correctable, with the reason and the person kept as an edit.

    Raises:
        ValueError: no reason, or the credit isn't recorded as issued.
    """
    from django.contrib.contenttypes.models import ContentType
    from django.db import transaction
    from Tracker.models import RecordEdit

    reason = (reason or '').strip()
    if not reason:
        raise ValueError("Say why the credit is being taken back.")
    if not core.core_credit_issued:
        raise ValueError(f"{core.core_number}'s credit isn't recorded as issued.")
    with transaction.atomic():
        RecordEdit.objects.create(
            tenant=core.tenant, content_type=ContentType.objects.get_for_model(Core),
            object_id=core.id, field_name='core_credit_issued', old_value='True',
            new_value='False', reason=reason, edited_by=user)
        core.core_credit_issued = False
        core.core_credit_issued_at = None
        core.save(update_fields=['core_credit_issued', 'core_credit_issued_at', 'updated_at'])
    return core


def resolve_fulfilment_mode(customer, requested: str | None = None) -> tuple[str, str]:
    """The mode a core being received should take, and where it came from.

    Returns `(mode, provenance)` where provenance is one of 'requested', 'customer' or
    'default' — so the receipt screen can say *why* it is proposing what it proposes.
    A clerk confirming "Exchange, from Acme's standing arrangement" is doing something
    different from a clerk filling in a blank, and only one of those is reliable.

    Precedence: an explicit request wins (someone deliberately overrode it), then the
    customer's standing arrangement, then EXCHANGE.

    EXCHANGE last because the error is asymmetric. Treating a repair-and-return unit as
    an exchange puts its components in the harvest pool, and the customer's own unit can
    then never be reassembled; the reverse merely adds a quoting step nobody needed. So
    the fallback is the mode with no obligations, and 'default' provenance is what lets
    the UI admit it is a fallback rather than an answer.
    """
    if requested:
        return requested, 'requested'
    arrangement = getattr(customer, 'default_core_fulfilment_mode', None) if customer else None
    if arrangement:
        return arrangement, 'customer'
    return 'EXCHANGE', 'default'


def receipt_order_refusal(*, order, customer, fulfilment_mode) -> str | None:
    """Why a core can't be received against `order`, or None when it can.

    The order is what the unit is here FOR, and it lives on the core's part
    (`Parts.order`), so it follows the unit through teardown, split and rebuild.

    Required for a repair-and-return core: it is the customer's own unit, and the order
    is what it is repaired against — without it the order can't count its cores in or
    show what is waiting on their authorisation. Optional for an exchange core, which
    may simply be surrendered into the bank.
    """
    if order is None:
        if fulfilment_mode == 'REPAIR_RETURN':
            return ("A repair-and-return core is the customer's own unit — pick the order "
                    "it is being repaired against.")
        return None
    if customer is None:
        return "Pick the customer before the order."
    if order.company_id != customer.id:
        owner = order.company.name if order.company else "no customer"
        return f"{order.order_number} is {owner}'s order, not {customer.name}'s."
    if order.archived:
        return f"{order.order_number} is archived; pick an open order."
    if order.is_ended:
        return f"{order.order_number} is {order.get_order_status_display().lower()}; pick an open order."
    return None
