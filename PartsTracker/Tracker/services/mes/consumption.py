"""Material consumption — recording what actually went into a part.

`MaterialUsage` and the stock deduction it performs have existed for a while, but
nothing ever created a row: receipts pushed `quantity_remaining` up and nothing pushed
it down. On-hand therefore drifted high, and two features already believe it —
`get_material_gates` decides whether the SOLVER thinks material is available, and the
staging list tells a handler what to pick. Both were reading a number that only ever
grew.

This module is the missing call site. When a part leaves a step, the BOM lines
consumed at that step are drawn from stock, oldest-expiry first, and recorded against
the part for traceability ("what lots went into this unit", "which units are affected
if this lot is recalled").

Three decisions worth stating:

**Consumption never blocks advancement.** If stock says there isn't enough but the
operator physically built the part, the stock figure was wrong — refusing to advance
would punish them for a data error and, worse, teach people to work around the system.
We record what we can, report the shortfall, and let the material GATE (which runs
before work is scheduled) be the thing that prevents starting without material.

**FEFO, not FIFO.** Shelf-life-controlled material is drawn oldest-expiry-first so the
stock most at risk of expiring is used first. Lots with no expiry sort last.

**No operator, no record.** `MaterialUsage.consumed_by` is required and traceability
is the point of the table — an automated or seeded advance has no one to attribute
consumption to, so it records nothing rather than inventing an actor.
"""
from __future__ import annotations

import logging
from dataclasses import dataclass, field
from decimal import Decimal

from django.db import transaction

from Tracker.models import lot_status_meaning

logger = logging.getLogger(__name__)


@dataclass
class ConsumptionResult:
    """What was drawn for one part at one step."""
    usages: list = field(default_factory=list)      # MaterialUsage rows created
    shortfalls: list = field(default_factory=list)  # {material, needed, drawn, short}
    skipped_reason: str | None = None

    @property
    def consumed_any(self) -> bool:
        return bool(self.usages)


def _released_bom_lines(part_type_id, cache: dict) -> list:
    """BUY/consumable lines of the part type's released assembly BOM.

    Latest RELEASED rather than `is_current_version`, matching the material gate: an
    open draft revision flips the released row non-current while the floor still
    builds to it.
    """
    if part_type_id not in cache:
        from Tracker.models import BOM, BOMLine

        bom = (BOM.objects.filter(archived=False, part_type_id=part_type_id, bom_type='ASSEMBLY',
                                  status='RELEASED').order_by('-version').first())
        if not bom:
            cache[part_type_id] = []
        else:
            # tenant-safe: `bom` is a tenant-scoped row; its lines share its tenant.
            lines = BOMLine.objects.filter(archived=False, bom=bom).select_related('material')
            cache[part_type_id] = list(lines)
    return cache[part_type_id]


def item_filter(item, prefix: str = '') -> dict:
    """ORM kwargs selecting rows for one purchased subject.

    `item` is a `('MATERIAL'|'PART_TYPE', id)` key — the same shape
    `services.mes.bom.BuyItem.key` and `MaterialStagingLine.item_key` produce. Both
    `MaterialLot` and `MaterialStagingLine` carry the pair, so one translator serves
    the lot query, the reservation query and the staging lookup.

    Deliberately refuses a bare id. These functions took `material_id` as a scalar, and
    a missed call site silently reading a part id as a material id would return an empty
    lot list — i.e. "no stock", which looks like a shortage rather than a bug, on the
    document a picker walks the crib with.
    """
    if not isinstance(item, tuple) or len(item) != 2:
        raise TypeError(
            f"expected a ('MATERIAL'|'PART_TYPE', id) key, got {item!r}. "
            "Use BuyItem.key or MaterialStagingLine.item_key.")
    kind, ident = item
    field = 'material_id' if kind == 'MATERIAL' else 'material_type_id'
    return {f'{prefix}{field}': ident}


def _usable_lots(item, tenant, customer_id=None):
    """Accepted stock of a material, oldest-expiry first (FEFO), then oldest receipt.

    Lots with no expiry date sort last: dated stock is the stock that can spoil, so it
    should leave first.

    Customer property (`owner`) is drawn only for that customer's work — `customer_id`
    — and first, ahead of our own stock: a free-issue kit is meant for their job. With
    no customer, only our own stock is offered.
    """
    from django.db.models import F
    from Tracker.models import MaterialLot

    # Returns lots EXACTLY as stored. Reservation netting deliberately does not happen
    # here: `MaterialUsage.save()` decrements `self.lot.quantity_remaining` and saves
    # the instance, so handing consumption a lot whose in-memory quantity had been
    # reduced would persist the reduction — silently destroying the reserved units.
    #
    # It is also the wrong place conceptually. A reservation stops the system offering
    # a lot to SOMEONE ELSE; it must not stop the reserver consuming it, which is the
    # whole point of having reserved. Netting therefore lives in `plan_draw`, which
    # makes suggestions, not in the path that draws stock down.
    base = MaterialLot.objects.filter(archived=False,
        tenant=tenant, **item_filter(item), quantity_remaining__gt=0,
    ).usable(tenant)   # not shelf-life expired (E1)
    order = (F('expiration_date').asc(nulls_last=True), 'received_date')
    # The customer's own lots first, then ours (MaterialLot.our_stock is which lots; the
    # order — theirs first — is the draw's).
    theirs = list(base.filter(owner_id=customer_id).order_by(*order)) if customer_id else []
    return theirs + list(base.our_stock().order_by(*order))


def reserved_by_lot(item, tenant, exclude_job=None) -> dict:
    """`{lot_id: quantity}` picked to a bench and not yet consumed, per lot.

    `exclude_job` = `(work_order_id, step_id)`, or a list of them: a job's own pick isn't
    held against it — it read SHORT for what was in its own tote, and "substituted"
    (supply round 1, S5). A list is a sheet covering several jobs (`consolidated_pick`).
    Each entry counts what's left of it after consumption drew some (`issued`, S17).

    Read out of `MaterialStagingLine.picked_lots`, which is what the picker actually
    recorded taking. The aggregate `reserved_quantity` makes totals honest; this makes
    the LOT SUGGESTION honest, which is the half a traceability record depends on.
    """
    from Tracker.models import MaterialStagingLine

    held: dict = {}
    # tenant-safe: explicit tenant filter
    # Picks still holding stock — not a closed or deleted job's (E4).
    rows = MaterialStagingLine.objects.holding().filter(tenant=tenant, **item_filter(item))
    if exclude_job:
        jobs = [exclude_job] if isinstance(exclude_job, tuple) else list(exclude_job)
        for wo_id, step_id in jobs:
            rows = rows.exclude(staging__work_order_id=wo_id, staging__step_id=step_id)
    for row in rows.values_list('picked_lots', flat=True):
        for entry in (row or []):
            lot_id = entry.get('lot_id')
            if not lot_id:
                continue
            left = Decimal(str(entry.get('qty') or 0)) - Decimal(str(entry.get('issued') or 0))
            if left > 0:
                held[str(lot_id)] = held.get(str(lot_id), Decimal('0')) + left
    return held


def reserved_quantity(material_id, tenant) -> Decimal:
    """Stock already pulled to a bench but not yet consumed.

    A `MaterialStagingLine` with a `qty_picked` and no `issued_at` is material that
    physically left the shelf. `MaterialLot.quantity_remaining` doesn't move until
    consumption, so without netting this out every reader — pick sheets, the shortage
    banner, the capacity page's material lane — treats a full cart as available stock
    and confidently promises it twice.
    """
    from django.db.models import Sum
    from Tracker.models import MaterialStagingLine

    # tenant-safe: explicit tenant filter
    from django.db.models import F
    total = (MaterialStagingLine.objects.holding()   # not a closed or deleted job's (E4)
             .filter(tenant=tenant, material_id=material_id)
             .aggregate(q=Sum(F('qty_picked') - F('qty_issued')))['q'])
    return Decimal(str(total or 0))


def available_quantity(material_id, tenant) -> Decimal:
    """On-hand minus what's already reserved on a cart. The number to promise against."""
    from django.db.models import Sum
    from Tracker.models import MaterialLot

    # tenant-safe: explicit tenant filter
    on_hand = (MaterialLot.objects
               .filter(archived=False, tenant=tenant, material_id=material_id)
               .usable(tenant).our_stock()
               .aggregate(q=Sum('quantity_remaining'))['q'])
    return max(Decimal('0'), Decimal(str(on_hand or 0)) - reserved_quantity(material_id, tenant))


def choose_lots(item, tenant, needed, *, customer_id=None, job=None, picked=None,
                preferred=(), fallback_to_reserved=False):
    """Which lots a draw of `needed` takes, and how much of each — the one choice the
    pick sheet (`plan_draw`) and the draw itself (`_draw`) both make, so the sheet names
    the lots the record will (inventory hunt 2026-12-08, rule 3). Returns
    `([(lot, take)], [expired picked lot numbers])`; nothing is written.

    In order:
    1. the lots the operator named (`preferred`, a "used?" answer's);
    2. this job's pick (`picked`, its staging line's entries) — each lot capped at what
       the pick put in the tote and hasn't issued yet, not at all that's left of the lot;
    3. FEFO for the rest, from stock not on another job's cart;
    4. for a draw only (`fallback_to_reserved`): still short, from another job's cart.
       The unit was built, so the material came from somewhere; the draw records it
       rather than refusing.

    Customer property goes only into that customer's job (`customer_id`), its own lots
    first (`_usable_lots`); `job` is `(work_order_id, step_id)`, or a list of them, whose
    picks aren't held against it. Lots values are read as stored — the caller locks them
    first when it will draw.
    """
    from Tracker.models import MaterialLot
    from Tracker.services.life_tracking.shelf_life import assert_lot_usable

    needed = Decimal(str(needed))
    plan: list = []
    expired: list = []
    taken: dict = {}
    drawn = Decimal('0')
    # Stock already on someone else's cart. Without it two sheets print correct totals
    # against the same lot and the second picker walks to a bin emptied this morning.
    held = reserved_by_lot(item, tenant, exclude_job=job)

    def ours(lot):
        return lot.owner_id is None or lot.owner_id == customer_id

    def usable(lot):
        try:
            assert_lot_usable(lot)
            return True
        except ValueError:
            return False

    def take_from(lot, limit):
        nonlocal drawn
        key = str(lot.id)
        t = min(Decimal(str(limit)), Decimal(str(lot.quantity_remaining)) - taken.get(key, Decimal('0')),
                needed - drawn)
        if t > 0:
            plan.append((lot, t))
            taken[key] = taken.get(key, Decimal('0')) + t
            drawn += t

    def live(ids):
        # Only lots still usable: one held, rejected or emptied since is passed over.
        return {str(l.id): l for l in MaterialLot.objects.filter(  # tenant-safe: explicit tenant filter
            tenant=tenant, id__in=ids, archived=False, quantity_remaining__gt=0,
            **item_filter(item)).usable(tenant)} if ids else {}

    named_ids = [str(p) for p in dict.fromkeys(preferred or ()) if p]
    by_id = live(named_ids)
    for i in named_ids:
        lot = by_id.get(i)
        if lot is not None and ours(lot) and usable(lot):
            take_from(lot, needed)

    entries = [e for e in (picked or []) if e.get('lot_id')]
    by_id = live([e['lot_id'] for e in entries])
    for e in entries:
        lot = by_id.get(str(e['lot_id']))
        if lot is None or not ours(lot) or drawn >= needed:
            continue
        if not usable(lot):
            expired.append(lot.lot_number)
            continue
        left = Decimal(str(e.get('qty') or 0)) - Decimal(str(e.get('issued') or 0))
        take_from(lot, left - taken.get(str(lot.id), Decimal('0')))

    if drawn < needed:
        fefo = [l for l in _usable_lots(item, tenant, customer_id) if usable(l)]
        for lot in fefo:
            if drawn >= needed:
                break
            take_from(lot, Decimal(str(lot.quantity_remaining)) - held.get(str(lot.id), Decimal('0'))
                      - taken.get(str(lot.id), Decimal('0')))
        if fallback_to_reserved:
            for lot in fefo:
                if drawn >= needed:
                    break
                take_from(lot, needed)
    return plan, expired


def plan_draw(item, tenant, needed, exclude_job=None, customer_id=None) -> list:
    """Which lots a draw of `needed` WOULD take, without taking them — `choose_lots`,
    the draw's own choice, so a pick list and the record written on step completion
    name the same lots. That correspondence is the point: if a picker grabs whatever is
    nearest while consumption records oldest-expiry, the traceability record says one
    lot went into the unit and another physically did — which is exactly the claim an
    AS9100 audit tests.

    `customer_id` is the job's customer: their own free-issue lots are planned for it
    first, as the draw takes them (inventory hunt 2026-12-08, B).

    Returns `[{lot_number, storage_location, expiration_date, take}]`, shortest-dated
    first. Expired lots are skipped, as consumption skips them.
    """
    chosen, _expired = choose_lots(item, tenant, needed, customer_id=customer_id, job=exclude_job)
    plan: list = []
    for lot, take in chosen:
        plan.append({
            # The id, not just the number: confirming a pick has to name the row, and a
            # lot number is only unique by convention.
            'lot_id': str(lot.id),
            'lot_number': lot.lot_number,
            'storage_location': lot.storage_location or '',
            'expiration_date': lot.expiration_date,
            'take': float(take),
            # Whose it is: a customer's free-issue lot, or ours (None).
            'owner_id': str(lot.owner_id) if lot.owner_id else None,
        })
    return plan


def draws_from_stock(line, *, is_reman: bool) -> bool:
    """Whether a BOM line is issued from stock for a job — the ONE rule for "pull it".
    A reman job's recoverable line is supplied by its own teardown, and the draw skips
    it; anything that plans or lists picks (the kit sheet, the shelf sweep, the
    requisition) asks this, so the pick and the issue never disagree about a line
    (reports hunt 2b, B5: the requisition and the sweep planned lines no draw takes).
    Nor does a reman job draw an OPTIONAL line: replace-if-worn runs through findings
    and the rebuild plan (consume_for_step's optional branch), so its kit lists none."""
    from Tracker.services.mes.bom import line_allows_recovery
    return not (is_reman and (line.is_optional or line_allows_recovery(line)))


def plan_lines(requests, tenant, exclude_job=None, customer_id=None) -> list:
    """Plan several lines' draws together: `requests` is `[(item_key, needed[,
    optional]), …]`, and the result is one plan per request, in request order. Each
    item is planned ONCE for the sum of its lines, then split across them — planned line
    by line, two lines of the same item both claimed the same lots (reports hunt 2b,
    B9). Owed (required) lines claim first, optional ones after: split in BOM order, an
    optional line listed first took stock a required line needed (E2)."""
    from collections import defaultdict
    reqs = [(r[0], Decimal(str(r[1])), bool(r[2]) if len(r) > 2 else False) for r in requests]
    totals: dict = defaultdict(Decimal)
    for key, needed, _optional in reqs:
        totals[key] += needed
    pools = {key: [dict(p) for p in plan_draw(key, tenant, total, exclude_job=exclude_job,
                                              customer_id=customer_id)]
             for key, total in totals.items() if total > 0}
    out = [None] * len(reqs)
    # Required first, then optional; each group in request order.
    for i in sorted(range(len(reqs)), key=lambda i: (reqs[i][2], i)):
        key, needed, _optional = reqs[i]
        want, plan = needed, []
        for row in pools.get(key, []):
            if want <= 0:
                break
            have = Decimal(str(row['take']))
            if have <= 0:
                continue
            take = min(have, want)
            plan.append({**row, 'take': float(take)})
            row['take'] = float(have - take)
            want -= take
        out[i] = plan
    return out


def pick_text(plan) -> str:
    """The lots a plan pulls, each with its own location and quantity:
    "LOT-A · Shelf 1 (3), LOT-B · Overflow 4 (2)" — the one wording, so the kit sheet,
    the requisition, the pick sheet and the staging screen agree (user ruling
    2026-12-09, U1: a pick spanning lots printed the first lot's location for all)."""
    from Tracker.services.core.numbers import quantity_text
    parts = []
    for p in plan or []:
        where = f" · {p['storage_location']}" if p.get('storage_location') else ""
        parts.append(f"{p['lot_number']}{where} ({quantity_text(p['take'])})")
    return ", ".join(parts)


@transaction.atomic
def consume_for_step(part, step, operator, bom_cache: dict | None = None
                     ) -> ConsumptionResult:
    """Draw and record the material the BOM consumes at `step` for one `part`.

    Returns a `ConsumptionResult`; never raises for insufficient stock. A shelf-life
    expired lot is skipped rather than consumed — `assert_lot_usable` is the gate, and
    this path calls it explicitly rather than relying on the model's save() backstop.
    """
    result = ConsumptionResult()
    if operator is None or not getattr(operator, 'is_authenticated', True):
        result.skipped_reason = "no operator to attribute consumption to"
        return result
    if part.part_type_id is None or step is None:
        result.skipped_reason = "part has no part type, or no step given"
        return result

    work_order = part.work_order
    order = getattr(work_order, 'related_order', None) if work_order is not None else None
    customer_id = getattr(order, 'company_id', None) if order is not None else None
    # A reman unit's harvested components come from teardown, not purchased stock —
    # the same carve-out the material gate makes, so the two can't disagree.
    is_reman = bool(work_order and work_order.cores.exists())

    from Tracker.services.mes.bom import buy_line_item

    cache = bom_cache if bom_cache is not None else {}
    tenant = part.tenant
    questions = None   # the step's "used?" questions, read once if an optional line needs them
    for line in _released_bom_lines(part.part_type_id, cache):
        if line.consumed_at_step_id != step.id:
            continue
        if line.source != 'BUY':
            continue
        # Both BUY kinds draw here now. A line is either a raw material or a purchased
        # part, and `MaterialLot` has always been able to hold stock of either — it was
        # the staging/reservation key that was Material-only, so a bought part could be
        # received and never issued against the job that consumed it.
        item = buy_line_item(line)
        if item is None:
            continue
        answered_lots: list = []
        if line.is_optional:
            # An optional line draws what the unit's "used?" answer says, else at its
            # usage %, else nothing (services/mes/optional_usage; user ruling
            # 2026-11-24). Reman never draws one this way: replace-if-worn runs through
            # findings and the rebuild plan.
            from Tracker.services.mes import optional_usage
            if questions is None:
                # By the line in force: a question names a line id, and a released
                # revision's lines are copies with new ids (inventory hunt #6).
                questions = optional_usage.questions_in_force(step, cache)
            share = Decimal(str(line.quantity))
            needed = Decimal('0')
            at_rate = False
            if not is_reman:
                if str(line.id) in questions:
                    substep, node_id = questions[str(line.id)]
                    answer = optional_usage.answer_for(part, step, node_id, substep)
                    if answer is None:
                        # Only a move that skips the release gate gets here (a decision
                        # routing a FAIL on, a force advance): not drawn rather than
                        # stranding the unit.
                        logger.warning("Optional part %s not answered for part=%s step=%s; "
                                       "nothing drawn.", item.name, part.id, step.id)
                        answer = {}
                    if answer.get('used'):
                        needed = Decimal(str(answer.get('quantity') or 0))
                        answered_lots = [l.get('lot_id') for l in answer.get('lots') or []]
                elif line.usage_percent is not None:
                    needed = optional_usage.rate_quantity(part, step, line)
                    at_rate = True
            drawn = (_draw(part, step, item, needed, operator, result, customer_id,
                           preferred=answered_lots) if needed > 0 else Decimal('0'))
            if at_rate:
                optional_usage.record_rate_draw(part, step, line, drawn)
            # Whatever wasn't drawn of the unit's share comes off any kit picked for
            # the job, as a drawn line's does: left there, an optional pick held its
            # stock off on-hand forever.
            if share > drawn:
                _release_line_share(part, step, item.key, tenant, share - drawn)
            continue
        # Resolved from the item master, not the line's flag — a raw-material line can
        # never be recovered, whatever the override says. This used to read
        # `line.allow_harvested`, which defaulted True on EVERY line including material
        # ones, so a reman job silently never issued its springs or seals.
        if not draws_from_stock(line, is_reman=is_reman):
            continue
        _draw(part, step, item, Decimal(str(line.quantity)), operator, result, customer_id)
    return result


def _draw(part, step, item, needed, operator, result, customer_id, preferred=()) -> Decimal:
    """Draw `needed` of `item` for one unit at `step`: the lots the operator named
    (`preferred`, a "used?" answer's), then the lots picked for the job, then FEFO —
    recorded per lot against the unit, taken off the job's pick, and any shortfall
    reported. Returns what was drawn."""
    from Tracker.models import MaterialLot, MaterialUsage

    tenant = part.tenant
    work_order = part.work_order
    drawn = Decimal('0')
    by_lot: dict = {}
    # The item's lots locked, in one fixed order, before choosing: a concurrent draw
    # chose from the same stale quantities and lost a decrement (inventory hunt
    # 2026-12-08, Q). Same lock order as correct_usage_lot, so the two can't deadlock.
    list(MaterialLot.objects.select_for_update().filter(  # tenant-safe: explicit tenant filter
        tenant=tenant, archived=False, quantity_remaining__gt=0, **item_filter(item.key))
        .order_by('pk').values_list('pk', flat=True))
    # Named lots are checked when the answer is given (optional_usage._named_lots) and
    # again here, since a lot can be quarantined or emptied in between. Then the lots the
    # picker actually put in the tote, over re-deriving FEFO: the sheet named what the
    # plan WOULD draw, the picker took what was really on the shelf, and the record has
    # to say what happened. An expired one is left for disposal, never built with, and
    # the shortfall says so (user ruling 2026-11-11: finished work is never held over it).
    row = _staging_line(part, step, item.key, tenant)
    chosen, expired = choose_lots(
        item.key, tenant, needed, customer_id=customer_id,
        job=(work_order.id, step.id) if work_order is not None else None,
        picked=row.picked_lots if row is not None else None,
        preferred=preferred, fallback_to_reserved=True)
    for lot, take in chosen:
        usage = MaterialUsage.objects.create(
            tenant=tenant, lot=lot, part=part, work_order=work_order,
            qty_consumed=take, consumed_by=operator, step=step,
        )
        result.usages.append(usage)
        drawn += take
        by_lot[str(lot.id)] = by_lot.get(str(lot.id), Decimal('0')) + take

    _mark_line_issued(part, step, item.key, tenant, by_lot)

    if drawn < needed:
        # Recorded, not raised: the part was built, so the shortfall is a stock
        # accuracy problem to surface, not a reason to refuse the advance.
        shortfall = {
            'material': item.name,
            'needed': float(needed), 'drawn': float(drawn),
            'short': float(needed - drawn),
        }
        if expired:
            shortfall['reason'] = (f"lot {', '.join(expired)} expired after it was staged")
        result.shortfalls.append(shortfall)
    return drawn


def drawn_by_work_order(tenant, work_order_ids) -> dict:
    """`{(work_order_id, (kind, id)): quantity}` already drawn from stock into each work
    order's units, per bought item.

    What demand nets off: a part drawn here left on-hand when it was drawn, so a
    requirement that still asked for it would count it twice — once gone from the
    shelf, once still wanted — and the shortage would grow with floor progress. Read
    from the same records that took it off the shelf (not from how far the units have
    got), so demand and on-hand always move together: an advance that drew nothing (no
    operator, or the shelf was short) leaves its demand standing against stock that was
    never reduced."""
    return _drawn(tenant, 'work_order_id', work_order_ids)


def drawn_by_part(tenant, part_ids) -> dict:
    """`{(part_id, (kind, id)): quantity}` — the same reading per unit, for demand read
    unit by unit (a reman core is a part: services/reman/demand)."""
    return _drawn(tenant, 'part_id', part_ids)


def _drawn(tenant, owner: str, ids) -> dict:
    from django.db.models import Sum
    from Tracker.models import MaterialUsage
    out: dict = {}
    for r in (MaterialUsage.objects.filter(  # tenant-safe: explicit tenant filter
                  tenant=tenant, lot__isnull=False, **{f'{owner}__in': list(ids)})
              .values(owner, 'lot__material_id', 'lot__material_type_id')
              .annotate(q=Sum('qty_consumed'))):
        if r['lot__material_id'] is not None:
            key = ('MATERIAL', r['lot__material_id'])
        elif r['lot__material_type_id'] is not None:
            key = ('PART_TYPE', r['lot__material_type_id'])
        else:
            continue
        k = (r[owner], key)
        out[k] = out.get(k, 0.0) + float(r['q'] or 0)
    return out


def net_of_drawn(drawn: dict, owner_id, key, required: float) -> float:
    """`required` less what this work order (or unit) has already drawn of `key`, and
    that much taken off `drawn` — so two lines of one item on a BOM share the draw, not
    each claim all of it."""
    have = drawn.get((owner_id, key), 0.0)
    take = min(have, required)
    if take:
        drawn[(owner_id, key)] = have - take
    return required - take


def consume_for_step_safely(part, step, operator, bom_cache: dict | None = None):
    """`consume_for_step` that can never break the caller's transition.

    Advancement is the operator's real work; recording what it used is bookkeeping.
    A bug or bad BOM data here must not strand a finished part at its old step, so
    failures are logged and swallowed. Returns the result, or None if it blew up.
    """
    try:
        result = consume_for_step(part, step, operator, bom_cache)
    except Exception:  # noqa: BLE001 - bookkeeping must not block the floor
        logger.exception(
            "Material consumption failed for part=%s step=%s; advancing anyway.",
            getattr(part, 'id', None), getattr(step, 'id', None))
        return None
    if result.shortfalls:
        logger.warning(
            "Material shortfall consuming for part=%s step=%s: %s",
            part.id, step.id, result.shortfalls)
    return result


def _staging_line(part, step, item, tenant):
    """The staging line for this part's job at this operation, if a picker recorded one."""
    from Tracker.models import MaterialStagingLine

    wo_id = getattr(part, 'work_order_id', None)
    if wo_id is None:
        return None
    # tenant-safe: explicit tenant filter
    return (MaterialStagingLine.objects
            .filter(archived=False, tenant=tenant, staging__work_order_id=wo_id,
                    staging__step_id=step.id, **item_filter(item))
            .first())


def _mark_line_issued(part, step, item, tenant, drawn_by_lot: dict) -> None:
    """Release what this unit drew from the reservation: that material is in the unit
    now, not on a cart. A job's line covers every unit and this runs per unit, so the
    line is issued only once all of its pick has been drawn — the whole reservation was
    released after the first unit (supply round 1, S17)."""
    from django.utils import timezone

    row = _staging_line(part, step, item, tenant)
    if row is None or row.issued_at is not None:
        return
    total = sum(drawn_by_lot.values(), Decimal('0'))
    entries = list(row.picked_lots or [])
    for entry in entries:
        took = drawn_by_lot.get(str(entry.get('lot_id')))
        if took:
            entry['issued'] = float(Decimal(str(entry.get('issued') or 0)) + took)
    row.picked_lots = entries
    row.qty_issued = Decimal(str(row.qty_issued or 0)) + total
    fields = ['qty_issued', 'picked_lots']
    if row.qty_issued >= Decimal(str(row.qty_picked or 0)):
        row.issued_at = timezone.now()
        fields.append('issued_at')
    row.save(update_fields=fields)


def _release_line_share(part, step, item, tenant, qty: Decimal) -> None:
    """A unit passed the step without drawing this line (an optional part): its `qty`
    comes off the job's pick for it, so the reservation ends once the units have passed
    — the same running count `_mark_line_issued` keeps for a drawn line, with nothing
    drawn (`qty_issued` is what's left the reservation, drawn or released)."""
    from django.utils import timezone

    row = _staging_line(part, step, item, tenant)
    if row is None or row.issued_at is not None:
        return
    row.qty_issued = Decimal(str(row.qty_issued or 0)) + qty
    fields = ['qty_issued']
    if row.qty_issued >= Decimal(str(row.qty_picked or 0)):
        row.issued_at = timezone.now()
        fields.append('issued_at')
    row.save(update_fields=fields)


def release_job_picks(work_order) -> int:
    """A job that has ended — completed, short-closed or cancelled — releases what is
    still picked for it and not drawn: its units that left without drawing (scrapped,
    sent to MRB, short-closed) never will. Each open line is closed as released: its
    reservation ends (`qty_issued` is what's left the reservation, drawn or released).
    Archiving handles what points at it (reports hunt 2b, E4). Returns the lines
    released."""
    from django.utils import timezone
    from Tracker.models import MaterialStagingLine
    now = timezone.now()
    released = 0
    for row in (MaterialStagingLine.objects  # tenant-safe: keyed to a scoped work order
                .filter(archived=False, issued_at__isnull=True, staging__work_order=work_order)):
        row.qty_issued = Decimal(str(row.qty_picked or 0))
        row.issued_at = now
        row.save(update_fields=['qty_issued', 'issued_at'])
        released += 1
    return released


def _after_return(lot) -> str:
    if lot.quantity_remaining <= 0:
        return 'CONSUMED'
    return 'ACCEPTED' if lot.quantity_remaining >= lot.quantity else 'IN_USE'


@transaction.atomic
def correct_usage_lot(usage, new_lot, *, user, reason: str):
    """The draw was recorded against the wrong lot: point it at the lot actually used
    (user decision 2026-10-26, Corrections #4). The wrong lot gets its quantity back,
    the right one is drawn, and the record — which is what a recall trace reads — now
    names the right lot. The change and its reason are kept as an edit of `lot`.

    Raises ValueError for anything that isn't a like-for-like swap."""
    from django.contrib.contenttypes.models import ContentType
    from django.utils import timezone
    from Tracker.models import MaterialLot, MaterialUsage, RecordEdit
    from Tracker.services.life_tracking.shelf_life import assert_lot_usable

    reason = (reason or '').strip()
    if not reason:
        raise ValueError("Say why the lot is being corrected")
    if usage.lot_id is None:
        raise ValueError("This draw is a harvested component, not stock from a lot")
    if new_lot.pk == usage.lot_id:
        raise ValueError("That is the lot already recorded")
    ids = [usage.lot_id, new_lot.pk]
    # Locked in a fixed order (pk) — the draw's order too, so the two can't deadlock.
    # Sorting the ids alone didn't set it: the rows lock in the order the query returns them.
    locked = {lot.pk: lot for lot in MaterialLot.objects.select_for_update().filter(pk__in=ids).order_by('pk')}  # tenant-safe: .objects auto-scopes
    old, new = locked[usage.lot_id], locked.get(new_lot.pk)
    if new is None:
        raise ValueError("Lot not found")
    if (old.material_id, old.material_type_id) != (new.material_id, new.material_type_id):
        raise ValueError(f"Lot {new.lot_number} is not the same item as {old.lot_number}")
    if new.archived or new.status not in MaterialLot.ON_HAND_STATUSES:
        raise ValueError(f"Lot {new.lot_number} is {new.get_status_display().lower()}, not stock that can be used")
    if new.owner_id != old.owner_id:
        raise ValueError(f"Lot {new.lot_number} belongs to someone else than {old.lot_number} does")
    assert_lot_usable(new)
    qty = usage.qty_consumed
    if new.quantity_remaining < qty:
        raise ValueError(f"Lot {new.lot_number} has {new.quantity_remaining} {new.unit_of_measure} left; "
                         f"this draw took {qty}")

    old.quantity_remaining += qty
    # Only a status the draw itself set (in use / consumed) goes back; a lot held,
    # rejected or scrapped since keeps that — returning the quantity lifted its hold
    # (supply round 1, S1).
    if old.status in lot_status_meaning.DRAWN:
        old.status = _after_return(old)
    old.save(update_fields=['quantity_remaining', 'status', 'updated_at'])
    new.quantity_remaining -= qty
    new.status = 'CONSUMED' if new.quantity_remaining <= 0 else 'IN_USE'
    new.save(update_fields=['quantity_remaining', 'status', 'updated_at'])

    RecordEdit.objects.create(
        tenant=usage.tenant, content_type=ContentType.objects.get_for_model(MaterialUsage),
        object_id=usage.id, field_name='lot', old_value=old.lot_number, new_value=new.lot_number,
        reason=reason, edited_by=user)
    # An update, not a save: MaterialUsage.save() draws its lot down on insert only,
    # and the draw above is the one that counts.
    MaterialUsage.objects.filter(pk=usage.pk).update(lot=new, updated_at=timezone.now())  # tenant-safe: .objects auto-scopes
    usage.refresh_from_db()
    return usage
