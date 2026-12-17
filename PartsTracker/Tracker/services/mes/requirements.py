"""Sourcing & production requirements — what open demand needs that must be bought or
made, with lead-time-driven order-by dates. Feeds the "source it / produce it" report so
purchasing/receiving and production know what to act on and by when.

Three lanes:
  - source  : short purchased Materials (BUY lines) — order-by = need-by − lead time.
  - produce : open pegged child work orders (MAKE lines) — what production must run.
  - tooling : fixtures not yet on hand (quantity 0) that upcoming work needs.

Need-by uses the live schedule's start of the consuming step when available, else the work
order's expected start, else the horizon start.
"""
from __future__ import annotations

import math
from datetime import date, timedelta

from Tracker.services.mes.bom import buy_line_item, planned_share
from Tracker.services.reman.demand import (
    LineDemand, takes_pooled_parts, work_order_line_demand,
)

# On-hand = usable stock. Incoming = inbound, not-yet-usable receipts. The two must be
# disjoint or accepted stock double-counts (it's both "on hand" and "promised"): incoming
# therefore excludes the on-hand statuses as well as the terminal ones.
from Tracker.models.mes_standard import LOT_ON_HAND_STATUSES as _ON_HAND_LOT_STATUSES  # noqa: E402
# RETURNED: shipped back to the supplier — neither stock nor on its way.
# CANCELLED: an expected receipt that won't come.
_TERMINAL_LOT_STATUSES = ('CONSUMED', 'SCRAPPED', 'REJECTED', 'RETURNED', 'CANCELLED', 'SHIPPED')
# Held stock is neither on hand nor coming: it may never clear (a whole-lot reject
# requested, an unqualified supplier), so it isn't counted as supply.
_NOT_INCOMING_LOT_STATUSES = _ON_HAND_LOT_STATUSES + _TERMINAL_LOT_STATUSES + ('QUARANTINE',)

# A work order sourcing reads as demand and supply: open, held ones included (user
# ruling 2026-12-17). A held order's material is still owed and a held child is still
# coming; the buyer sees the hold on the line (hold_note) and may defer. The one set
# both the per-order and the shop-wide readers use — one dropped held orders, the other
# counted a held child as supply. The scheduler keeps excluding held jobs.
SOURCING_WO_STATUSES = ('PENDING', 'IN_PROGRESS', 'ON_HOLD')


def hold_note(work_order) -> dict:
    """{'held', 'hold_reason', 'hold_kind'} for a line that comes from `work_order`:
    held, why (its open hold's notes) and what kind of hold (customer, engineering…)."""
    from Tracker.models import WorkOrderHold
    if work_order.workorder_status != 'ON_HOLD':
        return {'held': False, 'hold_reason': None, 'hold_kind': None}
    hold = (WorkOrderHold.objects  # tenant-safe: keyed to an in-tenant work order
            .filter(work_order=work_order, cleared_at__isnull=True, is_voided=False)
            .order_by('-placed_at').first())
    return {'held': True,
            'hold_reason': (hold.notes or hold.get_reason_display()) if hold else None,
            'hold_kind': hold.reason if hold else None}


def _recoverable_for(line, tenant=None) -> float:
    """What the core bank could yield of this line's component, or 0.

    A raw-material line always returns 0 — you cannot harvest sealant — and so does
    anything the item master says is expendable.
    """
    from Tracker.services.reman.recovery import recoverable_supply

    if line.component_type_id is None:
        return 0.0
    return float(recoverable_supply(line.component_type, tenant=tenant).quantity)


def work_order_material_requirements(work_order) -> dict:
    """Top-level material requirements for one work order — the "what this job needs"
    readout (picklist-*lite*: components, quantities, consumed-at-step, and a shortage
    flag; NO bins / lot picking / reservations — that's the ERP/WMS's job).

    Explodes only the immediate released ASSEMBLY BOM (one level): MAKE sub-components are
    their own work orders with their own requirements. Coverage is net-vs-on-hand + promised
    (same "gate and flag" the material gate uses), not a reservation.
    """
    from decimal import Decimal
    from django.db.models import Sum
    from Tracker.models import (
        BOM, BOMLine, MaterialLot, WorkOrder,
    )
    from Tracker.services.mes.bom import usable_stock_parts
    from Tracker.services.scheduling.data import get_schedule_horizon

    pt_id = work_order.process.part_type_id if work_order.process_id else None
    if pt_id is None:
        return {'rows': []}
    # Whose stock covers this job: ours, and its own customer's free-issue lots
    # (MaterialLot.our_stock — consumption draws by the same rule).
    customer_id = (work_order.related_order.company_id
                   if getattr(work_order, 'related_order_id', None) else None)
    # The effective production BOM is the latest RELEASED one — NOT gated on
    # is_current_version, since an open DRAFT revision makes the released row
    # non-current while it's still what the floor builds to.
    bom = (BOM.objects.filter(archived=False, part_type_id=pt_id, bom_type='ASSEMBLY',
           status='RELEASED').order_by('-version').first())
    if bom is None:
        return {'rows': []}

    # For "when to order" on short BUY lines: need-by = the live schedule's start of the
    # consuming step (else WO start, else horizon), order-by = need-by − purchase lead time.
    tenant = work_order.tenant
    h_date = get_schedule_horizon(tenant).start.date()
    sched = _active_schedule_starts(tenant)
    wo_need = sched.get((work_order.id, None)) or work_order.expected_start or h_date

    live_wo = SOURCING_WO_STATUSES   # held children are supply (ruling 12/17)
    # Recovered stock may only go into units that take pooled parts — exchange
    # rebuilds. See `usable_stock_parts` and services/reman/demand.py.
    takes_pool = takes_pooled_parts(work_order)
    rows = []
    # tenant-safe: `bom` is a tenant-scoped row; its lines belong to the same tenant.
    lines = list(BOMLine.objects.filter(archived=False, bom=bom)
                 .select_related('component_type', 'material', 'consumed_at_step')
                 .order_by('line_number'))
    # A reman work order's demand is read per core from where each core is — the
    # same reading the buy list uses, so the two cannot disagree about one order.
    reman = (work_order_line_demand(work_order, lines)
             if work_order.cores.exists() else None)
    # What the job's units have already drawn: gone from on-hand, so gone from demand.
    from Tracker.services.mes.consumption import drawn_by_work_order, net_of_drawn
    drawn = drawn_by_work_order(tenant, [work_order.id]) if reman is None else {}
    for line in lines:
        buy = buy_line_item(line)
        expected = None
        if reman is None:
            required = float(Decimal(str(line.quantity)) * Decimal(work_order.quantity))
            if line.is_optional and planned_share(line) is not None:
                # What the job is expected to use of an optional line (its usage %),
                # beside the "up to" — before the netting below takes the draws.
                have = drawn.get((work_order.id, buy.key), 0.0) if buy is not None else 0.0
                expected = max(0.0, float(Decimal(str(required)) * planned_share(line)) - have)
            if buy is not None:
                required = net_of_drawn(drawn, work_order.id, buy.key, required)
            line_forecast, pool_ok = 0.0, False
        else:
            d = reman.get(line.id) or LineDemand()
            required, line_forecast, pool_ok = d.firm, d.forecast, d.pool_eligible > 0
        step = line.consumed_at_step.name if line.consumed_at_step_id else None
        row = {
            'source': line.source,
            'quantity': required,
            # Expected replacements on a unit not yet opened. Reported, never netted
            # into `short_qty`.
            'forecast': round(line_forecast, 2),
            'unit_of_measure': line.unit_of_measure or '',
            'consumed_at_step': step,
            'is_optional': line.is_optional,
            # An optional line's expected use (quantity x usage %, net of draws); null
            # when it has no usage % (or isn't optional).
            'expected': None if expected is None else round(expected, 2),
            # Present on every row so the response shape is uniform; the BUY branch
            # below fills them in. A MAKE line is built, not bought, so it has neither
            # a purchase kind nor a stocking buffer.
            'buy_kind': None,
            'safety_stock': 0.0,
        }

        if buy is not None:
            # Stock hangs off `material` for a raw Material and `material_type` for a
            # buyable PartType — same lot table, different column.
            # `tenant=` stays spelled out on each call rather than folded into the dict:
            # the tenant-scoping lint reads these literally, and a scoping filter that
            # only a human can see is exactly the kind it exists to catch.
            item_q = {f'{buy.lot_field}_id': buy.id}
            on_hand = float(MaterialLot.objects.filter(archived=False,
                tenant=tenant, **item_q).usable(tenant).our_stock(customer_id)
                .aggregate(s=Sum('quantity_remaining'))['s'] or 0)
            need_by = sched.get((work_order.id, line.consumed_at_step_id)) or wo_need
            incoming_qs = (MaterialLot.objects.filter(archived=False,
                tenant=tenant, **item_q,
                promised_date__isnull=False, quantity_remaining__gt=0)
                .our_stock(customer_id)
                .exclude(status__in=_NOT_INCOMING_LOT_STATUSES))  # not already on-hand or terminal
            incoming = float(incoming_qs.aggregate(s=Sum('quantity_remaining'))['s'] or 0)
            # Only a delivery due by the need date covers it; one due after leaves the
            # job short on the day, however much is on its way.
            in_time = float(incoming_qs.filter(promised_date__lte=need_by)
                            .aggregate(s=Sum('quantity_remaining'))['s'] or 0)
            # Safety stock is held back from planning, so coverage nets against what is
            # free to commit — not the whole shelf. `on_hand` still reports the physical
            # count; a report that quietly shrinks it would have the picker and the
            # planner disagreeing about the same bin.
            safety = buy.safety_stock
            # An optional line is owed only its expected use (none without a usage %).
            owed = (expected or 0.0) if line.is_optional else required
            short = max(0.0, owed - (on_hand - safety) - in_time)
            lead = buy.lead_time_days
            order_by = (need_by - timedelta(days=lead)) if lead else need_by
            # The RECOVER lane: what the core bank could yield of this component.
            # REPORTED, never netted into `short_qty` — teardown has not happened, so
            # it is a forecast sitting beside facts. Netting it would let a planner
            # skip an order on stock that does not exist yet, and that error stops a
            # line while the reverse only buys a part you could have harvested.
            # Zero on a new build: the bank's yield cannot go into it, so reporting
            # it there would invite a planner to wait on supply the job may not use.
            recoverable = (_recoverable_for(line, tenant=work_order.tenant)
                           if pool_ok else 0.0)
            row.update({
                'component': buy.name, 'kind': 'BUY',
                'buy_kind': buy.kind,
                'on_hand': on_hand, 'incoming': incoming,
                'recoverable': recoverable,
                'safety_stock': safety,
                'short_qty': short,
                'status': 'short' if short > 0 else 'ok',
                # "When to order" — only meaningful when there's a shortfall to buy.
                'lead_time_days': lead,
                'need_by': need_by if short > 0 else None,
                'order_by': order_by if short > 0 else None,
            })
        elif line.source == 'MAKE' and line.component_type_id:
            comp = line.component_type
            on_hand = float(usable_stock_parts(
                comp.id, tenant=tenant, for_reman=takes_pool).count())
            pegged = float(WorkOrder.objects.live().filter(
                tenant=tenant, pegged_to_workorder=work_order, pegged_to_bom_line=line,
                workorder_status__in=live_wo).aggregate(s=Sum('quantity'))['s'] or 0)
            short = max(0.0, required - on_hand - pegged)
            row.update({
                'component': comp.name, 'kind': 'MAKE',
                'on_hand': on_hand, 'incoming': pegged,  # 'incoming' = qty on live child WOs
                'recoverable': (_recoverable_for(line, tenant=work_order.tenant)
                                if pool_ok else 0.0),
                'short_qty': short,
                'status': 'ok' if short <= 0 else ('building' if pegged > 0 else 'short'),
                # Made in-house, not purchased — no buy lead time / order-by.
                'lead_time_days': None, 'need_by': None, 'order_by': None,
            })
        else:
            # Misconfigured line (source set but no matching component) — surface it plainly.
            row.update({'component': '(unset)', 'kind': line.source or '?',
                        'on_hand': 0.0, 'incoming': 0.0, 'recoverable': 0.0,
                        'short_qty': required,
                        'status': 'short',
                        'lead_time_days': None, 'need_by': None, 'order_by': None})
        rows.append(row)

    # Held, its material is still owed: said, so the buyer may defer (ruling 12/17).
    return {'rows': rows, **hold_note(work_order)}


def _active_schedule_starts(tenant):
    """{(work_order_id, step_id): earliest scheduled start date} on the live schedule."""
    from Tracker.models import ScheduledTask, ScheduleResult

    active = (ScheduleResult.objects.filter(archived=False, tenant=tenant, is_active=True, is_draft=False)
              .order_by('-created_at').first())
    if active is None:
        return {}
    from Tracker.services.core.clock import plant_tz
    tz = plant_tz(tenant)
    out: dict = {}
    # tenant-safe: scoped via schedule=active (the tenant's own active ScheduleResult).
    for t in (ScheduledTask.objects.filter(archived=False, schedule=active, part__isnull=False)
              .values('part__work_order_id', 'step_id', 'start_time')):
        key = (t['part__work_order_id'], t['step_id'])
        # The plant's date: a start at 20:30 in New York was the next day in UTC, so its
        # material was needed a day late (inventory hunt 2026-12-08, P).
        d = t['start_time'].astimezone(tz).date()
        if key not in out or d < out[key]:
            out[key] = d
    return out


def sourcing_requirements(tenant) -> dict:
    """Compute the source / produce / tooling requirement lanes for open demand."""
    from django.db.models import Sum
    from Tracker.models import (
        BOM, BOMLine, Fixture, MaterialLot, WorkOrder, WorkOrderStatus,
    )
    from Tracker.services.scheduling.data import get_schedule_horizon

    horizon = get_schedule_horizon(tenant)
    h_date = horizon.start.date()
    sched = _active_schedule_starts(tenant)

    def order_by(need_by, lead_days):
        return (need_by - timedelta(days=lead_days)) if lead_days else need_by

    # --- coverage: on-hand + incoming per Material ---------------------------
    # Keyed by (kind, id): a lot is stock of a raw Material or of a buyable PartType,
    # and both kinds can appear on the same BOM, so the kind has to be part of the key.
    def _lot_key(row):
        if row['material_id'] is not None:
            return ('MATERIAL', row['material_id'])
        if row['material_type_id'] is not None:
            return ('PART_TYPE', row['material_type_id'])
        return None  # ad-hoc lot named only by description — not a planning subject

    onhand: dict = {}
    # Customer property covers only that customer's demand — never anyone else's.
    owned_onhand: dict = {}   # (item key, owner company id) -> qty
    for r in (MaterialLot.objects.filter(archived=False, tenant=tenant).usable(tenant)
              .values('material_id', 'material_type_id', 'quantity_remaining', 'owner_id')):
        k = _lot_key(r)
        if k is None:
            continue
        if r['owner_id'] is not None:
            ok = (k, r['owner_id'])
            owned_onhand[ok] = owned_onhand.get(ok, 0.0) + float(r['quantity_remaining'] or 0)
        else:
            onhand[k] = onhand.get(k, 0.0) + float(r['quantity_remaining'] or 0)

    incoming: dict = {}
    incoming_date: dict = {}
    incoming_lots: dict = {}    # (kind, id) -> [(promised_date, qty)]
    for lot in (MaterialLot.objects.filter(archived=False, tenant=tenant, promised_date__isnull=False,
                                           quantity_remaining__gt=0).our_stock()
                .exclude(status__in=_NOT_INCOMING_LOT_STATUSES)  # not already on-hand or terminal
                .values('material_id', 'material_type_id', 'promised_date',
                        'quantity_remaining')):
        k = _lot_key(lot)
        if k is None:
            continue
        incoming[k] = incoming.get(k, 0.0) + float(lot['quantity_remaining'] or 0)
        incoming_lots.setdefault(k, []).append(
            (lot['promised_date'], float(lot['quantity_remaining'] or 0)))
        if k not in incoming_date or lot['promised_date'] < incoming_date[k]:
            incoming_date[k] = lot['promised_date']

    # --- demand: BUY-line materials aggregated across open WOs ----------------
    bom_cache: dict = {}

    def _lines(pt_id):
        if pt_id not in bom_cache:
            # Latest RELEASED — not is_current_version (an open draft revision must not
            # hide the in-force production BOM). See work_order_material_requirements.
            bom = (BOM.objects.filter(archived=False, part_type_id=pt_id, bom_type='ASSEMBLY',
                   status='RELEASED').order_by('-version').first())
            bom_cache[pt_id] = list(
                BOMLine.objects.filter(archived=False, bom=bom)  # tenant-safe: `bom` is tenant-scoped; its lines share its tenant
                .select_related('material', 'component_type')
                if bom else [])
        return bom_cache[pt_id]

    demand: dict = {}       # (kind, id) -> firm qty needed
    demand_dates: dict = {}  # (kind, id) -> [(need-by, firm qty)], for time-phased netting
    # Expected replacements on repair-and-return units not yet opened. Kept apart from
    # `demand` — nobody knows which parts a unit loses until it is torn down — and
    # reported beside the buy figure, never inside it. See services/reman/demand.py.
    forecast: dict = {}
    # Replacements recovered stock may fill: slots on exchange rebuilds. The ONLY
    # demand teardown can be proposed to cover — a repair-and-return unit keeps its
    # own parts and is never offered the pool, and a new build never takes recovered
    # stock at all.
    pool_need: dict = {}
    pool_need_by: dict = {}
    pool_name: dict = {}
    need_by: dict = {}      # (kind, id) -> earliest need-by date
    buy_obj: dict = {}      # (kind, id) -> BuyItem
    demand_by_customer: dict = {}   # (item key, customer company id) -> firm qty
    # Held orders included (SOURCING_WO_STATUSES): their material is still demand.
    open_wos = list(WorkOrder.objects.live().filter(tenant=tenant, process__isnull=False,
                                                    workorder_status__in=SOURCING_WO_STATUSES)
                    .select_related('process', 'related_order')
                    .prefetch_related('parts__core_role'))
    held_from: dict = {}    # (kind, id) -> [{work_order, qty, hold_reason, hold_kind}]
    # What each job's units have already drawn: gone from on-hand, so gone from demand.
    from Tracker.services.mes.consumption import drawn_by_work_order, net_of_drawn
    drawn = drawn_by_work_order(tenant, [wo.id for wo in open_wos])
    # One recovered pool part fills one slot shop-wide: the claims are shared, the work
    # orders read soonest need first so the earliest gets the part (reman round 6, 4).
    shop_pool: set = set()
    # Soonest need first; equal dates in a fixed order, so the same order claims the
    # same pool part every read (12/17).
    open_wos.sort(key=lambda w: (sched.get((w.id, None)) or w.expected_start or h_date, str(w.pk)))
    for wo in open_wos:
        held = hold_note(wo)
        wo_customer = wo.related_order.company_id if wo.related_order_id else None
        pt_id = wo.process.part_type_id
        if pt_id is None:
            continue
        wo_need = sched.get((wo.id, None)) or wo.expected_start or h_date
        is_reman = bool(wo.cores.all())
        # Optional lines count at their usage % (planned_share), and only on a new
        # build: reman replace-if-worn runs through findings and the rebuild plan.
        lines = [ln for ln in _lines(pt_id)
                 if not ln.is_optional or (not is_reman and planned_share(ln) is not None)]
        # A reman work order's demand is read per core from where each core is, not
        # from its process BOM times its quantity: that asked for a full rebuild kit
        # per core, for exchange cores only being harvested and for a unit's own
        # nozzles that go back into it.
        reman = work_order_line_demand(wo, lines, pool_taken=shop_pool) if is_reman else None
        for line in lines:
            if reman is None:
                firm = float(line.quantity * planned_share(line)) * wo.quantity
                fc, pool = 0.0, 0.0
            else:
                d = reman.get(line.id)
                if d is None:
                    continue
                firm, fc, pool = d.firm, d.forecast, d.pool_eligible
            nb = sched.get((wo.id, line.consumed_at_step_id)) or wo.expected_start or wo_need

            # Pool demand is recorded BEFORE the buy filter: a recovered nozzle replaces
            # a made one as well as a bought one. Gating it on BUY lines left the
            # recover lane blind wherever the recoverable parts are made in-house.
            if pool and line.component_type_id:
                pk = ('PART_TYPE', line.component_type_id)
                pool_need[pk] = pool_need.get(pk, 0.0) + pool
                pool_name[pk] = line.component_type.name
                if pk not in pool_need_by or nb < pool_need_by[pk]:
                    pool_need_by[pk] = nb

            buy = buy_line_item(line)
            if buy is None:
                continue
            k = buy.key
            if reman is None:
                firm = net_of_drawn(drawn, wo.id, k, firm)
            if firm:
                demand[k] = demand.get(k, 0.0) + firm
                demand_dates.setdefault(k, []).append((nb, firm))
                if held['held']:
                    held_from.setdefault(k, []).append(
                        {'work_order': wo.ERP_id, 'qty': firm,
                         'hold_reason': held['hold_reason'], 'hold_kind': held['hold_kind']})
                if wo_customer is not None:
                    dk = (k, wo_customer)
                    demand_by_customer[dk] = demand_by_customer.get(dk, 0.0) + firm
            if fc:
                forecast[k] = forecast.get(k, 0.0) + fc
            buy_obj[k] = buy
            if k not in need_by or nb < need_by[k]:
                need_by[k] = nb

    # --- recoverable: what teardown could yield, as its own lane ---------------
    # REPORTED, NEVER NETTED. Recoverable supply is a forecast — teardown has not
    # happened — while on-hand and on-order are facts. Subtracting it from `qty_short`
    # would let a planner skip an order on stock that does not exist yet, and the error
    # is asymmetric: over-counting future supply stops a line, under-counting only buys
    # a part you could have harvested. Shown only where some exchange rebuild could use
    # it: anywhere else the bank's yield is no help to the line.
    recoverable: dict = {}
    pt_ids = [k[1] for k in pool_need if k[0] == 'PART_TYPE']
    if pt_ids:
        from Tracker.models import PartTypes
        from Tracker.services.reman.recovery import recoverable_supply
        for pt in PartTypes.objects.filter(tenant=tenant, id__in=pt_ids,
                                           can_recover=True, archived=False):
            supply = recoverable_supply(pt, tenant=tenant)
            if supply.quantity > 0:
                recoverable[('PART_TYPE', pt.id)] = supply

    source = []
    for k in set(demand) | set(forecast):
        buy = buy_obj[k]
        # Held-back buffer is not available to commit — see the per-WO pass above.
        safety = buy.safety_stock
        # A customer's own stock covers their demand for it, up to what they need.
        owned_cover = sum(min(qty, demand_by_customer.get((key, cid), 0.0))
                          for (key, cid), qty in owned_onhand.items() if key == k)
        base = (onhand.get(k, 0.0) - safety) + owned_cover
        cover = base + incoming.get(k, 0.0)
        firm = demand.get(k, 0.0)
        # Time-phased: at each need date, what is wanted by then against stock plus
        # what is promised by then. A delivery due after a need doesn't cover it, so a
        # late receipt can't hide a shortage on the day; the worst date is the shortfall.
        short = firm - cover
        wanted = 0.0
        for d, q in sorted(demand_dates.get(k, []), key=lambda e: e[0]):
            wanted += q
            arrived = sum(qty for pd, qty in incoming_lots.get(k, []) if pd <= d)
            short = max(short, wanted - base - arrived)
        # What ELSE would be short if the forecast came true — the part of the
        # forecast that current cover does not already absorb. Purchasing can buy
        # ahead on it; nothing here makes them.
        forecast_short = max(0.0, max(0.0, firm + forecast.get(k, 0.0) - cover) - max(0.0, short))
        if short <= 0 and forecast_short <= 0:
            continue
        nb = need_by.get(k, h_date)
        lead = buy.lead_time_days
        source.append({
            'material': buy.name,
            'buy_kind': buy.kind,
            # What a buyer needs to raise an expected receipt from this row without
            # re-keying it: the item itself, its number in the ERP, and who to buy from.
            'item_id': str(buy.id),
            'part_number': buy.part_number,
            'unit_of_measure': buy.unit_of_measure,
            'preferred_supplier_id': (str(buy.preferred_supplier_id)
                                      if buy.preferred_supplier_id else None),
            # Rounded UP (user ruling 2026-12-08): 2.4 short is 3 to buy — rounded to
            # the nearest, it ordered 2 and the job stayed short.
            'qty_short': math.ceil(round(max(0.0, short), 6)),
            'forecast_short': round(forecast_short, 2),
            'safety_stock': safety,
            'need_by': nb,
            'lead_time_days': lead,
            'order_by': order_by(nb, lead),
            'incoming_date': incoming_date.get(k),
            'recoverable': float(recoverable[k].quantity) if k in recoverable else 0.0,
            'recoverable_cores': recoverable[k].core_count if k in recoverable else 0,
            # Which cores the number came from. A planner who cannot see the basis of a
            # forecast cannot judge whether to trust it, and an untrusted number is
            # just noise on the sheet.
            'recoverable_sources': recoverable[k].sources if k in recoverable else [],
            # How much of the demand comes from held orders, and which (ruling 12/17):
            # the buyer may defer it — a customer or engineering hold, say.
            'held': bool(held_from.get(k)),
            'held_qty': round(sum(h['qty'] for h in held_from.get(k, [])), 2),
            'held_from': held_from.get(k, []),
        })
    source.sort(key=lambda r: (r['order_by'] or r['need_by']))
    # Supplier names in one query rather than a join per BOM line.
    from Tracker.models import Companies
    sup_ids = {r['preferred_supplier_id'] for r in source if r['preferred_supplier_id']}
    sup_names = {str(i): n for i, n in
                 Companies.objects.filter(tenant=tenant, id__in=sup_ids)  # tenant-safe: explicit tenant filter
                 .values_list('id', 'name')} if sup_ids else {}
    for r in source:
        r['preferred_supplier_name'] = sup_names.get(r['preferred_supplier_id'])

    recover =_recover_lane(tenant, pool_need, pool_need_by, pool_name, order_by)

    # --- produce: open pegged child work orders (MAKE) -----------------------
    produce = []
    for cwo in (WorkOrder.objects.live().filter(tenant=tenant, pegged_to_bom_line__isnull=False,
                                                workorder_status__in=SOURCING_WO_STATUSES)
                .select_related('process__part_type', 'pegged_to_workorder')):
        comp = cwo.process.part_type.name if (cwo.process_id and cwo.process.part_type_id) else cwo.ERP_id
        parent = cwo.pegged_to_workorder
        nb = (parent.expected_start if parent else None) or cwo.expected_completion or h_date
        produce.append({
            'work_order': cwo.ERP_id,
            'component': comp,
            'qty': cwo.quantity,
            'need_by': nb,
            'status': cwo.workorder_status,
            **hold_note(cwo),   # a held child is still supply; the hold shows (ruling 12/17)
        })
    produce.sort(key=lambda r: r['need_by'])

    # --- tooling: fixtures not on hand (none, or none in service and within life) ---
    from Tracker.services.life_tracking.tool_life import fixture_capacity
    tooling = []
    for fx in Fixture.objects.filter(archived=False, tenant=tenant):
        if fixture_capacity(fx) > 0:
            continue
        lead = fx.lead_time_days
        tooling.append({
            'fixture': fx.name,
            'kind': fx.kind,
            'need_by': h_date,
            'lead_time_days': lead,
            'order_by': order_by(h_date, lead),
        })

    return {'source': source, 'produce': produce, 'tooling': tooling,
            'recover': recover, 'ship': ship_lane(tenant)}


def ship_lane(tenant) -> list:
    """What customers are owed, by when: one row per open order line still to ship.

    Read-only — shipping itself stays on the shipping pages. Shipped and ready count the
    same units `planned_quantity` counts as coverage: parts on the line's work orders,
    plus units received for the order of the line's part type and worked elsewhere (a
    repair-and-return core on its teardown work order). A line fully shipped drops out. Of what is still to ship, `planned` is covered by work orders and
    `unplanned` is not yet. RFI lines are `tentative`: a deal not yet won, shown apart.
    No forecast rows — a forecast is not a customer's ask and has nothing to ship.

    Overdue lines first, then by due date; lines with no due date last.
    """
    from collections import Counter
    from django.db.models import Count, F, Q
    from Tracker.models import OrderLine, Parts
    from Tracker.services.core.clock import tenant_today
    from Tracker.services.mes.shipping import _ready_parts

    today = tenant_today(tenant)
    lines = list(
        OrderLine.objects  # tenant-safe: explicit tenant filter
        .filter(tenant=tenant, archived=False, status='OPEN', order__archived=False)
        .exclude(order__order_status__in=['COMPLETED', 'CANCELLED'])
        .select_related('order__company', 'part_type')
        .annotate(shipped=Count('work_orders__parts', filter=Q(
            work_orders__parts__part_status='SHIPPED', work_orders__parts__archived=False))))
    ready: Counter = Counter()
    # A unit received FOR the order and worked elsewhere — a repair-and-return core on
    # its teardown work order — covers the line just as `planned_quantity` counts it, so
    # it ships and readies the line the same way. Keyed by (order, part type) and dealt
    # out to that order's lines of the part type in line order.
    ready_elsewhere: Counter = Counter()
    for p in _ready_parts(tenant):
        if p.work_order_id and p.work_order.order_line_id:
            ready[p.work_order.order_line_id] += 1
        elif p.order_id:
            ready_elsewhere[(p.order_id, p.part_type_id)] += 1
    shipped_elsewhere = Counter(
        (r['order_id'], r['part_type_id']) for r in
        Parts.objects.filter(  # tenant-safe: explicit tenant filter
            tenant=tenant, archived=False, part_status='SHIPPED',
            order_id__in={ln.order_id for ln in lines}, work_order__isnull=False)
        .exclude(work_order__related_order_id=F('order_id'))
        .values('order_id', 'part_type_id'))

    def _deal(pool: Counter, key, want: int) -> int:
        n = min(pool.get(key, 0), max(0, want))
        pool[key] -= n
        return n

    rows = []
    for ln in sorted(lines, key=lambda x: (x.order_id, x.line_number)):
        key = (ln.order_id, ln.part_type_id)
        shipped = ln.shipped + _deal(shipped_elsewhere, key, ln.quantity - ln.shipped)
        to_ship = ln.quantity - shipped
        if to_ship <= 0:
            continue
        ln.shipped = shipped
        unplanned = ln.remaining_quantity
        n_ready = ready.get(ln.id, 0)
        n_ready += _deal(ready_elsewhere, key, to_ship - n_ready)
        if n_ready:
            note = f"{n_ready} ready to ship"
        elif ln.planned_quantity > ln.shipped:
            note = "in work"
        else:
            note = "not started"
        order = ln.order
        rows.append({
            'order_line_id': str(ln.id),
            'order_id': str(order.id),
            'order': order.order_number or order.name,
            'customer': order.company.name if order.company_id else None,
            'line_number': ln.line_number,
            'part_type': ln.part_type.name,
            'part_type_erp_id': ln.part_type.ERP_id or "",
            'due_date': ln.due_date,
            'month': f"{ln.due_date:%Y-%m}" if ln.due_date else None,
            'overdue': bool(ln.due_date and ln.due_date < today),
            'tentative': order.order_status == 'RFI',
            # New build, or remanufacture of the customer's unit.
            'fulfilment': ln.fulfilment,
            'quantity': ln.quantity,
            'shipped': ln.shipped,
            'to_ship': to_ship,
            # Of what is still to ship: on work orders, and not yet.
            'planned': max(0, to_ship - unplanned),
            'unplanned': min(unplanned, to_ship),
            'ready': n_ready,
            'note': note,
        })
    rows.sort(key=lambda r: (r['due_date'] is None, not r['overdue'],
                             r['due_date'] or today, r['order'], r['line_number']))
    return rows


def _recover_lane(tenant, pool_need, need_by, names, order_by) -> list:
    """Teardown proposed to refill the recovered pool — one row per CORE TYPE.

    Per core type, not per component: one core yields several components, so a
    per-component list asks for the same unit over and over — nozzles need 2 cores,
    bodies need 3 of the same type, and the answer is 3 cores, not 5.

    What it covers is pool demand: replacement slots on exchange rebuilds. Against
    that it counts, in order, what is already on the shelf and what teardowns already
    committed will yield, and proposes only the rest — so accepting a proposal makes
    it disappear rather than reappear.

    It PROPOSES; accepting raises a PLANNED teardown work order through
    `plan_teardown`. Nothing here commits a core: a unit in pieces has no undo.
    """
    from math import ceil
    from Tracker.services.mes.bom import recovered_stock_by_type

    def _lot_draw(lots, wanted):
        draw = []
        for lot in lots:
            if wanted <= 0:
                break
            take = min(wanted, int(lot.quantity_remaining))
            draw.append({'id': str(lot.id), 'lot_number': lot.lot_number, 'quantity': take})
            wanted -= take
        return draw

    from Tracker.services.reman.recovery import teardown_banks, teardown_lead_days

    comp_ids = [k[1] for k, q in pool_need.items() if k[0] == 'PART_TYPE' and q > 0]
    if not comp_ids:
        return []
    banks = teardown_banks(tenant)
    on_shelf = recovered_stock_by_type(tenant)

    in_flight_yield: dict = {}
    for bank in banks.values():
        for comp, per_core in bank.yields.items():
            in_flight_yield[comp] = in_flight_yield.get(comp, 0.0) + bank.in_flight * per_core

    gap, basis = {}, {}
    for comp in comp_ids:
        need = pool_need[('PART_TYPE', comp)]
        shelf = float(on_shelf.get(comp, 0))
        flight = in_flight_yield.get(comp, 0.0)
        gap[comp] = max(0.0, need - shelf - flight)
        basis[comp] = {'needed': need, 'on_shelf': shelf, 'in_flight': round(flight, 2)}

    rows = []
    for ct_id, bank in sorted(banks.items(), key=lambda kv: kv[1].core_type.name):
        comps = [c for c in bank.yields if gap.get(c, 0.0) > 0]
        if not comps or not bank.available:
            continue
        # Enough units for the component that needs the most of them; the others ride
        # along. Whole units — you cannot tear down part of a core.
        n = min(max(ceil(gap[c] / bank.yields[c]) for c in comps), bank.available)
        components = []
        for c in comps:
            covered = min(gap[c], n * bank.yields[c])
            gap[c] -= covered
            components.append({
                'component': names[('PART_TYPE', c)],
                '_id': c,
                **basis[c],
                'covered_by_teardown': round(covered, 2),
            })
        needs = [need_by[('PART_TYPE', c)] for c in comps if ('PART_TYPE', c) in need_by]
        nb = min(needs) if needs else None
        lead = teardown_lead_days(bank.core_type, tenant=tenant)
        rows.append({
            'core_type': bank.core_type.name,
            'core_type_id': str(ct_id),
            'cores_to_tear_down': n,
            'cores_available': bank.available,
            'cores_in_flight': bank.in_flight,
            # What "accept" commits, oldest received first. A planner can swap them:
            # these are the default, not a decision.
            'candidate_cores': [{'id': str(core.id), 'core_number': core.core_number}
                                for core in bank.proposable[:n]],
            # The rest come out of bulk lots, oldest receipt first. A lot unit has no
            # identity yet, so it cannot be committed until it is given one.
            'candidate_lots': _lot_draw(bank.lots, n - min(n, len(bank.proposable))),
            'lead_time_days': lead,
            'need_by': nb,
            # Omitted when the core type has no authored teardown duration. A made-up
            # lead time reads as authored fact on the sheet and gets scheduled against.
            'start_by': order_by(nb, lead) if (lead is not None and nb) else None,
            'components': components,
        })

    # What is still short once every core type has contributed — set last, since a
    # component can be yielded by more than one type.
    for row in rows:
        for comp in row['components']:
            comp['still_short'] = round(gap[comp.pop('_id')], 2)
    # Soonest first; an undated row sorts last rather than failing the comparison.
    rows.sort(key=lambda r: r['start_by'] or r['need_by'] or date.max)
    return rows
