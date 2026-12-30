"""Material demand, time-phased into the RCCP buckets.

The third lane. Capacity answers "can we build it"; this answers "will we have the
parts", on the same grid so both read off one picture.

Two things make it different from a capacity lane, and both matter:

1. **A material has no capacity, it has a balance.** A work centre offers so many hours
   *per bucket*; stock is a quantity that sits there until something consumes it. So the
   comparison is cumulative — demand through bucket N against everything on hand plus
   everything arriving by then — the same shape CTP uses for capacity, and for the same
   reason: an order due in March may draw on stock that arrives in February.

2. **Demand lands at the planned START, not the due date.** Material is consumed while
   the job runs, so an order released in January to ship in April needs its parts in
   January. Placing them at the due date is the classic way to be three months late and
   look fine on the report.

Deliberately NOT a projected available balance. A real PAB rolls stock forward bucket by
bucket, nets gross requirements, and offsets by lead time to emit planned order releases.
This is the honest first approximation: cumulative demand against cumulative supply, so a
bucket goes red the moment commitments outrun what will exist by then.
"""
from __future__ import annotations

from collections import defaultdict
from decimal import Decimal

# On-hand is usable stock; incoming is MaterialLot.objects.incoming(), disjoint from it.


class BomExplosion:
    """A part type's in-force BOM down to what is bought — the one explosion the
    material lane and capable-to-promise read. Through MAKE lines (no child work order
    carries those components yet), each made quantity grossed up by its routing's
    expected scrap, as planning a work order would; an optional line at its usage %.
    Caches BOM lines and routings for the tenant."""

    def __init__(self, tenant):
        self.tenant = tenant
        self._bom_lines: dict = {}
        self._process: dict = {}

    def lines(self, part_type_id) -> list:
        from Tracker.models import BOM, BOMLine
        if part_type_id not in self._bom_lines:
            # Latest RELEASED, not is_current_version — an open DRAFT revision must not
            # hide the BOM the floor is actually building to.
            bom = BOM.objects.in_force().filter(tenant=self.tenant, part_type_id=part_type_id).first()  # tenant-safe: explicit tenant filter
            # tenant-safe: `bom` is a tenant-scoped row; its lines belong to the same tenant.
            self._bom_lines[part_type_id] = list(
                BOMLine.objects.filter(archived=False, bom=bom)
                .select_related('material', 'component_type')
                if bom else [])
        return self._bom_lines[part_type_id]

    def started(self, part_type_id, good: float) -> float:
        """Grossed up for the routing's expected scrap, as planning a work order is."""
        from Tracker.services.mes.bom_explosion import _build_process
        from Tracker.services.mes.yield_planning import start_quantity_for_good
        if part_type_id not in self._process:
            self._process[part_type_id] = _build_process(part_type_id)[0]
        proc = self._process[part_type_id]
        if proc is None or good <= 0:
            return good
        return float(start_quantity_for_good(proc, int(-(-good // 1))))

    def bought(self, part_type_id, good: float):
        """[(BuyItem, quantity)] to make `good` of `part_type_id` (grossed up first)."""
        out: list = []
        self._explode(part_type_id, self.started(part_type_id, good), 0, frozenset(), out)
        return out

    def _explode(self, part_type_id, qty: float, depth: int, seen: frozenset, out: list):
        from Tracker.services.mes.bom import buy_line_item, planned_share
        if depth > 10 or part_type_id in seen:  # a BOM cycle is an authoring error; stop
            return
        for line in self.lines(part_type_id):
            share = planned_share(line)   # an optional line at its usage %, or not at all
            if share is None:
                continue
            line_qty = float(Decimal(str(line.quantity)) * share) * qty
            buy = buy_line_item(line)
            if buy is not None:
                out.append((buy, line_qty))
            elif line.source == 'MAKE' and line.component_type_id:
                self._explode(line.component_type_id, self.started(line.component_type_id, line_qty),
                              depth + 1, seen | {part_type_id}, out)


def material_series(tenant, buckets, wo_starts: dict, extra_demand: list | None = None,
                    *, today=None, cover_until=None) -> list:
    """Per material: demand per bucket, and the stock left after it.

    `wo_starts` maps work-order id -> the bucket index its work begins in, which the
    caller already computed when placing capacity load. Reusing it is the point: the
    material lane and the capacity lanes then agree about when a job runs, instead of
    each deciding separately and disagreeing on the same screen.

    `extra_demand` is demand not yet carried by work orders — open order lines (and, in
    time, forecast): `[{'part_type_id', 'quantity', 'idx', 'band'}]`, placed at the bucket
    its work would start in. Unlike a work order, whose MAKE components are child work
    orders with their own demand, nothing carries these components yet, so the BOM is
    exploded through its MAKE lines down to what is bought (2026-11-02). The quantity is
    grossed up by the routing's expected yield first, as planning a work order would.
    Each bucket's demand is also broken out by `band`.

    `today` is the plant's date the view is measured from (default: now), for what is
    already late. `cover_until`: a promise's due date — incoming promised after it in its
    month counts from the next month, so that month's cover is read at the date.
    """
    from django.db.models import Q
    from Tracker.models import BOM, BOMLine, MaterialLot, Processes, WorkOrder
    from Tracker.services.mes.bom import buy_line_item, planned_share

    n = len(buckets)
    extra_demand = extra_demand or []
    if not n or not (wo_starts or extra_demand):
        return []

    # process -> part type, so a work order can find its BOM without another query each.
    # tenant-safe: explicit tenant filter
    pt_of_process = {
        r['id']: r['part_type_id']
        for r in Processes.objects.filter(tenant=tenant).values('id', 'part_type_id')
    }

    explosion = BomExplosion(tenant)
    _lines = explosion.lines

    # demand[(kind, id)][bucket] = quantity. Keyed by kind as well as id because a BUY
    # line can point at a raw Material or a buyable PartType, and both stock as lots.
    demand: dict = defaultdict(lambda: [0.0] * n)
    by_band: dict = defaultdict(lambda: defaultdict(lambda: [0.0] * n))  # key -> band -> buckets
    names: dict = {}
    safety: dict = {}   # (kind, id) -> buffer held back from planning
    items: dict = {}    # (kind, id) -> BuyItem, for the export's keys and units

    def _add(buy, qty: float, idx: int, band: str):
        demand[buy.key][idx] += qty
        by_band[buy.key][band][idx] += qty
        if buy.key not in names:
            names[buy.key] = buy.name
            safety[buy.key] = buy.safety_stock
            items[buy.key] = buy

    # What each job's units have already drawn: gone from on-hand, so gone from demand
    # (services/mes/consumption.drawn_by_work_order — the same netting the Requirements
    # report does).
    from Tracker.models import Core
    from Tracker.services.mes.consumption import drawn_by_work_order, net_of_drawn
    from Tracker.services.reman.demand import work_order_line_demand
    from Tracker.services.mes.requirements import hold_note
    held_from: dict = defaultdict(list)   # key -> [{work_order, qty, hold_reason, hold_kind}]
    drawn = drawn_by_work_order(tenant, list(wo_starts))
    # A reman work order's demand is read per core, from where each core is — the
    # reading the Requirements page uses — not its BOM times its quantity, which asked
    # a teardown order for a whole rebuild kit per core.
    reman_wos = set(Core.objects.filter(  # tenant-safe: explicit tenant filter
        tenant=tenant, part__work_order_id__in=list(wo_starts))
        .values_list('part__work_order_id', flat=True))
    # One recovered pool part fills one slot shop-wide, the soonest start first (reman
    # round 6, 4).
    shop_pool: set = set()
    # tenant-safe: explicit tenant filter
    # Only work starting inside the view: a work order starting after it has no bucket
    # (its start is None), and sorting None beside an index raised (a 500 on the page).
    in_view = [wid for wid, idx in wo_starts.items() if idx is not None and 0 <= idx < n]
    for wo in sorted(WorkOrder.objects.filter(tenant=tenant, id__in=in_view),
                     key=lambda w: wo_starts[w.id]):
        idx = wo_starts[wo.id]
        pt = pt_of_process.get(wo.process_id)
        if pt is None:
            continue
        # MAKE lines are their own work orders with their own demand. An optional line
        # counts at its usage % on a new build (planned_share), and not on reman, whose
        # replace-if-worn runs through findings — the Requirements page's rule.
        # A held order's material is still demand (ruling 12/17), marked as the
        # Requirements page marks it (requirements.hold_note).
        held = hold_note(wo)
        is_reman = wo.id in reman_wos
        lines = [line for line in _lines(pt)
                 if not line.is_optional or (not is_reman and planned_share(line) is not None)]
        per_core = work_order_line_demand(wo, lines, pool_taken=shop_pool) if is_reman else None
        for line in lines:
            buy = buy_line_item(line)
            if buy is None:
                continue
            if per_core is not None:
                # Firm only: a reman forecast is reported beside demand, never in it.
                d = per_core.get(line.id)
                qty = d.firm if d is not None else 0.0
            else:
                qty = net_of_drawn(drawn, wo.id, buy.key, float(
                    Decimal(str(line.quantity)) * planned_share(line) * wo.quantity))
            if qty:
                _add(buy, qty, idx, 'firm')
                if held['held']:
                    held_from[buy.key].append({'work_order': wo.ERP_id, 'qty': qty,
                                               'hold_reason': held['hold_reason'],
                                               'hold_kind': held['hold_kind']})

    # Demand no work order carries yet: exploded through MAKE lines down to what is
    # bought (BomExplosion), since no child work order exists to carry the components.
    for d in extra_demand:
        idx = d['idx']
        if idx is None or not (0 <= idx < n) or d['quantity'] <= 0:
            continue
        for buy, qty in explosion.bought(d['part_type_id'], d['quantity']):
            _add(buy, qty, idx, d.get('band', 'firm'))

    if not demand:
        return []

    keys = list(demand)
    mat_ids = [k[1] for k in keys if k[0] == 'MATERIAL']
    pt_ids = [k[1] for k in keys if k[0] == 'PART_TYPE']
    # One lot table, two columns: a raw Material's stock hangs off `material`, a bought
    # part's off `material_type`. Query both and fold into the same (kind, id) space.
    lot_scope = Q(material_id__in=mat_ids) | Q(material_type_id__in=pt_ids)

    def _key(row):
        return (('MATERIAL', row['material_id']) if row['material_id'] is not None
                else ('PART_TYPE', row['material_type_id']))

    on_hand: dict = {}
    # Our stock only: customer property covers only its owner's work, which this
    # aggregate view can't attribute — undercounting is the safe side for a capacity gate.
    for r in (MaterialLot.objects.filter(archived=False, tenant=tenant).usable(tenant).our_stock()
              .filter(lot_scope)
              .values('material_id', 'material_type_id', 'quantity_remaining')):
        k = _key(r)
        on_hand[k] = on_hand.get(k, 0.0) + float(r['quantity_remaining'] or 0)

    # Incoming, placed in the bucket it is promised for — a receipt that lands in March
    # cannot cover a February commitment. A lot promised BEFORE the first bucket and not
    # yet received is late, not gone: it is still expected, so it counts as supply in the
    # current bucket (dropping it read items short and flagged false Late order-bys), and
    # `incoming_late` keeps it visible as a late receipt.
    incoming: dict = defaultdict(lambda: [0.0] * n)
    incoming_late: dict = defaultdict(float)
    if today is None:
        from Tracker.services.core.clock import tenant_today
        today = tenant_today(tenant)
    # Our supply only, as on hand is: a customer's lot is theirs, drawn for their job.
    for lot in (MaterialLot.objects.filter(archived=False,
            tenant=tenant).incoming().our_stock()
            .filter(lot_scope)
            .values('material_id', 'material_type_id', 'promised_date',
                    'quantity_remaining')):
        qty = float(lot['quantity_remaining'] or 0)
        # Late is promised before TODAY, not before the month: one due on the 5th and
        # not here on the 15th is late too. It still counts as supply where it falls.
        if lot['promised_date'] < today:
            incoming_late[_key(lot)] += qty
        if lot['promised_date'] < buckets[0].start.date():
            incoming[_key(lot)][0] += qty
            continue
        for i, b in enumerate(buckets):
            if b.start.date() <= lot['promised_date'] < b.end.date():
                # Cover read AT a date (a promise): a lot promised after it, in the same
                # month, can't serve it — it counts from the next month.
                if cover_until is not None and lot['promised_date'] > cover_until >= b.start.date():
                    if i + 1 < n:
                        incoming[_key(lot)][i + 1] += qty
                    break
                incoming[_key(lot)][i] += qty
                break

    # How each item is bought, for the outlook export: quantities stay in stock units,
    # with the purchase unit and its conversion beside them for whoever orders.
    from Tracker.models import Material, PartTypes
    buying: dict = {}
    for kind, model, ids in (('MATERIAL', Material, mat_ids), ('PART_TYPE', PartTypes, pt_ids)):
        if ids:
            for r in (model.objects.filter(tenant=tenant, id__in=ids)  # tenant-safe: explicit tenant filter
                      .values('id', 'purchase_unit', 'units_per_purchase_unit')):
                buying[(kind, r['id'])] = r

    from datetime import date, timedelta
    from Tracker.services.core.clock import tenant_today
    # The plant's day: drives `order_by_late`. The caller's `today` when given (set above).
    today = today or tenant_today(tenant)

    out = []
    for mid in keys:
        # Opening cover is free stock, not physical stock: the safety buffer is held back
        # so the row goes red while there is still something on the shelf to react with.
        # Without it "will we have it" is knife-edge at zero, which is where the warning
        # arrives too late to place an order against.
        series, cum_demand = [], 0.0
        cover = on_hand.get(mid, 0.0) - safety.get(mid, 0.0)
        for i, b in enumerate(buckets):
            cum_demand += demand[mid][i]
            cover += incoming[mid][i]
            # What's LEFT after everything committed through this bucket. A quantity,
            # not a ratio: it falls as commitments accrue, goes negative exactly when
            # you're short, and the number itself is the thing a planner acts on.
            #
            # A percentage was wrong here. For a capacity row both sides are hours in
            # that bucket, so 13% for eleven months means eleven months of steady work.
            # For a material the numerator is cumulative and the denominator is a stock
            # level, so the same 13% held flat means one month of demand and then
            # nothing — the same glyph reading the opposite way on adjacent rows.
            remaining = cover - cum_demand
            series.append({
                'bucket': b.label,
                'demand': round(demand[mid][i], 2),
                # Where this bucket's demand comes from: firm (work orders and confirmed
                # order lines), tentative (RFI), forecast (unclaimed forecast).
                'demand_by_band': {band: round(v[i], 2) for band, v in by_band[mid].items()},
                'cumulative_demand': round(cum_demand, 2),
                'available': round(cover, 2),
                'remaining_cover': round(remaining, 2),
                'short': remaining < 0,
            })
        kind, item_id = mid
        item, buy = items[mid], buying.get(mid, {})
        per = buy.get('units_per_purchase_unit')
        # WHEN to act, not what to buy (2026-11-02): the first month the running balance
        # goes below zero, and the date an order must go in to land by that month's
        # first day — calendar days. Only the FIRST shortage: rolling later ones forward
        # would be a buying plan, which is the ERP's. A past order-by stays shown;
        # `order_by_late` marks it.
        #
        # Order-by is for shortages FIRM demand causes. One that appears only once RFI
        # or forecast demand is added is a WATCH, not an order: `watch_from` / `watch_on`
        # say from when, and on what (2026-11-02).
        def _first_short(bands):
            cover, cum = on_hand.get(mid, 0.0) - safety.get(mid, 0.0), 0.0
            for i, b in enumerate(buckets):
                cover += incoming[mid][i]
                cum += sum(by_band[mid][band][i] for band in bands if band in by_band[mid])
                if cover - cum < 0:
                    return i
            return None
        firm_i = _first_short(('firm',))
        first_short = buckets[firm_i] if firm_i is not None else None
        order_by = None
        if first_short is not None:
            need_by = date(first_short.start.year, first_short.start.month, 1)
            lead = item.lead_time_days
            order_by = (need_by - timedelta(days=lead)) if lead else need_by
        all_i = next((i for i, row in enumerate(series) if row['short']), None)
        watch_from = watch_on = None
        if all_i is not None and (firm_i is None or all_i < firm_i):
            watch_from = buckets[all_i].label
            # The smallest addition to firm demand that makes that month short.
            if _first_short(('firm', 'tentative')) == all_i:
                watch_on = 'RFI'
            elif _first_short(('firm', 'forecast')) == all_i:
                watch_on = 'forecast'
            else:
                watch_on = 'RFI and forecast'
        out.append({'id': str(item_id), 'kind': kind,
                    'name': names.get(mid, str(item_id)),
                    # What a buyer keys into the ERP: part number / ERP id.
                    'part_number': item.part_number,
                    'unit_of_measure': item.unit_of_measure,
                    'purchase_unit': buy.get('purchase_unit') or 'STOCK',
                    'units_per_purchase_unit': float(per) if per is not None else None,
                    'on_hand': round(on_hand.get(mid, 0.0), 2),
                    'incoming': round(sum(incoming[mid]), 2),
                    # Of `incoming`, lots whose promised date has already passed.
                    'incoming_late': round(incoming_late.get(mid, 0.0), 2),
                    'lead_time_days': item.lead_time_days,
                    'first_short_month': first_short.label if first_short else None,
                    'order_by': order_by,
                    'order_by_late': order_by is not None and order_by < today,
                    'watch_from': watch_from,
                    'watch_on': watch_on,
                    'safety_stock': safety.get(mid, 0.0),
                    'held': bool(held_from.get(mid)),
                    'held_qty': round(sum(h['qty'] for h in held_from.get(mid, [])), 2),
                    'held_from': held_from.get(mid, []),
                    'series': series})

    out.sort(key=lambda m: m['name'])
    return out
