"""The order book: open customer demand, how far it's got, and whether it will make
its promise (user-approved spec, 2026-10-21).

Read-side aggregation over records that already exist — orders and their lines, the
work orders pegged to them, their parts, the active schedule, shipments, holds and
reman cores. Nothing financial: UQMES records demand, progress and promises; prices,
order value and credit belong to the system that owns them (CLAUDE.md boundary).

Two entry points, both scoped to what `user` may see (`for_user`):
- `order_book(user)` — one row per open order, including orders with no work orders
  (the ones a planner most needs to see, and that /tracker can't show).
- `order_detail(order, user)` — the staff order page: lines, work orders, shipments.
"""
from __future__ import annotations
from Tracker.models import part_status_meaning as status_meaning

from dataclasses import dataclass, field
from datetime import date

from django.utils import timezone

from Tracker.models.order_status_meaning import ORDER_ENDED as OPEN_ORDER_EXCLUDED  # noqa: E402
# The status table's (pattern search 12/17): hand-kept copies counted INSTALLED and
# CORE_BANKED nowhere. In work: started and not ended. Done: built and still here
# (delivered, not yet at the customer — shipped is its own column).
IN_WORK_STATUSES = status_meaning.IN_WORK
DONE_STATUSES = status_meaning.BUILT_HERE
MAX_CHIPS = 3


@dataclass(frozen=True)
class Blocker:
    """Something holding the order up, and where it's resolved."""
    kind: str          # no_units | on_hold | quarantined | awaiting_authorisation | material_short | cores_missing
    label: str
    link: str


@dataclass(frozen=True)
class Progress:
    ordered: int
    planned: int
    in_work: int
    done: int
    shipped: int


@dataclass(frozen=True)
class Projection:
    """Projected finish against the promise. `state` is late | on_track | not_scheduled."""
    due: date | None
    projected: date | None
    slip_days: int | None
    state: str


@dataclass(frozen=True)
class OrderBookRow:
    order_id: str
    order_number: str
    name: str
    customer_name: str | None
    earliest_due: date | None
    unplanned: int
    projection: Projection
    blockers: tuple[Blocker, ...]
    more_blockers: int
    progress: Progress

    @property
    def at_risk(self) -> bool:
        return self.projection.state == "late" or bool(self.blockers) or self.more_blockers > 0


@dataclass(frozen=True)
class OnTimeDelivery:
    days: int
    deliveries: int
    on_time: int
    on_time_pct: float | None
    unmeasured: int


@dataclass(frozen=True)
class OrderBook:
    rows: tuple[OrderBookRow, ...]
    on_time: OnTimeDelivery


@dataclass(frozen=True)
class LineView:
    line_id: str
    line_number: int
    part_type_id: str
    part_type_name: str
    quantity: int
    remaining: int
    due_date: date | None
    status: str
    progress: Progress
    # NEW_BUILD / REPAIR_RETURN / EXCHANGE.
    fulfilment: str = 'NEW_BUILD'


@dataclass(frozen=True)
class WorkOrderView:
    work_order_id: str
    erp_id: str
    status: str
    released: bool
    due: date | None
    projection: Projection
    blockers: tuple[Blocker, ...]
    # Set when the WO isn't the order's own: the order's units that are on it.
    units: tuple[str, ...] = ()


@dataclass(frozen=True)
class ShipmentView:
    shipment_id: str
    shipment_number: str
    shipped_at: date | None
    line_number: int | None
    quantity: int
    on_time: bool | None    # None: no due date to judge against


@dataclass(frozen=True)
class OrderDetail:
    row: OrderBookRow
    original_completion: date | None
    estimated_completion: date | None
    lines: tuple[LineView, ...]
    work_orders: tuple[WorkOrderView, ...]
    shipments: tuple[ShipmentView, ...]
    ready_to_ship: int


# --------------------------------------------------------------------------- facts

@dataclass
class _Facts:
    """Everything the rows are built from, fetched once for the orders in view."""
    wos_by_order: dict = field(default_factory=dict)        # order_id -> [WorkOrder]
    parts_by_wo: dict = field(default_factory=dict)         # wo_id -> [Parts]
    finish_by_wo: dict = field(default_factory=dict)        # wo_id -> latest task end (datetime)
    covered_by_wo: dict = field(default_factory=dict)       # wo_id -> parts with a task
    held_wo: set = field(default_factory=set)               # wo ids with an open hold
    short_wo: set = field(default_factory=set)              # wo ids with a material shortage
    awaiting_cores_by_wo: dict = field(default_factory=dict)  # wo_id -> [Core]
    cores_by_wo: dict = field(default_factory=dict)         # wo_id -> count of cores
    cores_by_order: dict = field(default_factory=dict)      # order_id -> [Core] received for it
    # The order's units worked on a work order that isn't the order's — a repair core
    # torn down and rebuilt on its teardown WO (`Parts.order`, set at receipt).
    linked_parts_by_order: dict = field(default_factory=dict)  # order_id -> [Parts]
    finish_by_part: dict = field(default_factory=dict)      # linked part_id -> task end


def _facts(user, orders) -> _Facts:
    from Tracker.models import (
        Core, Parts, ScheduledTask, ScheduleResult, WorkOrder, WorkOrderHold)
    f = _Facts()
    order_ids = [o.id for o in orders]
    if not order_ids:
        return f
    # The cores received FOR each order (`Parts.order`, set at receipt). Fetched before
    # the work orders: a repair order's cores arrive before anything is planned.
    from django.db.models import Q
    for core in (Core.objects  # tenant-safe: .objects auto-scopes; keyed to scoped orders
                 .filter(Q(part__order_id__in=order_ids) | Q(received_for_order_id__in=order_ids), archived=False)
                 .exclude(status='SCRAPPED').select_related('part')):
        # Received for it — still so once rebuilt to stock and off the order.
        f.cores_by_order.setdefault(core.received_for_order_id or core.part.order_id, []).append(core)
    wos = list(WorkOrder.objects.for_user(user)  # scoped to what the user may see
               .filter(archived=False, related_order_id__in=order_ids)
               .select_related('order_line', 'process'))
    for wo in wos:
        f.wos_by_order.setdefault(wo.related_order_id, []).append(wo)
    wo_ids = [wo.id for wo in wos]
    wo_order = {wo.id: wo.related_order_id for wo in wos}
    # The order's linked units by the one rule (linked_units) — counted as linked, dealt
    # to its lines, and not again under the job they sit on.
    linked_ids = []
    for p in (linked_units(Parts.objects.for_user(user)  # scoped
                           .filter(archived=False, order_id__in=order_ids))
              .select_related('step', 'work_order', 'core_role')):
        f.linked_parts_by_order.setdefault(p.order_id, []).append(p)
        linked_ids.append(p.id)
    linked_set = set(linked_ids)
    for p in (Parts.objects.for_user(user)  # scoped
              .filter(archived=False, work_order_id__in=wo_ids).select_related('step')):
        # A unit on another order is that order's (stock shipped against an exchange
        # order, off the rebuild work order it came from): counted there, as linked.
        if p.id in linked_set or (p.order_id and p.order_id != wo_order.get(p.work_order_id)):
            continue
        f.parts_by_wo.setdefault(p.work_order_id, []).append(p)
    if not wo_ids and not linked_ids:
        return f

    from django.db.models import Q
    schedule = (ScheduleResult.objects  # tenant-safe: .objects auto-scopes to the request tenant
                .filter(is_active=True, is_draft=False).order_by('-created_at').first())
    if schedule is not None:
        for wo_id, part_id, end in (ScheduledTask.objects  # tenant-safe: scoped by the schedule FK
                                    .filter(Q(part__work_order_id__in=wo_ids) | Q(part_id__in=linked_ids),
                                            schedule=schedule)
                                    .values_list('part__work_order_id', 'part_id', 'end_time')):
            if part_id in linked_ids and wo_id not in wo_ids:
                if end and (part_id not in f.finish_by_part or end > f.finish_by_part[part_id]):
                    f.finish_by_part[part_id] = end
                continue
            if end and (wo_id not in f.finish_by_wo or end > f.finish_by_wo[wo_id]):
                f.finish_by_wo[wo_id] = end
            f.covered_by_wo.setdefault(wo_id, set()).add(part_id)
    if not wo_ids:
        return f

    f.held_wo = set(WorkOrderHold.objects.open()  # tenant-safe: .objects auto-scopes; keyed to scoped WOs
                    .filter(work_order_id__in=wo_ids)
                    .values_list('work_order_id', flat=True))
    for core in (Core.objects  # tenant-safe: .objects auto-scopes; keyed to scoped WOs
                 .filter(archived=False, part__work_order_id__in=wo_ids)
                 .select_related('part')):
        wo_id = core.part.work_order_id
        f.cores_by_wo[wo_id] = f.cores_by_wo.get(wo_id, 0) + 1
        if core.status == 'AWAITING_AUTHORISATION':
            f.awaiting_cores_by_wo.setdefault(wo_id, []).append(core)

    try:
        from Tracker.services.scheduling import data as sched
        horizon = sched.get_schedule_horizon(wos[0].tenant)
        _release, short_keys, _detail = sched.get_material_gates(wos[0].tenant, horizon)
        f.short_wo = {k[0] for k in short_keys} & set(wo_ids)
    except Exception:  # noqa: BLE001 — a shortage chip is advisory; never fail the book on it
        f.short_wo = set()
    return f


# --------------------------------------------------------------------------- pieces

# Unschedulable but not finished: the unit still owes the order work, and nothing can
# schedule it until someone decides. Counted open, so it can never read "on track".
HELD_STATUSES = status_meaning.STALLED


def _open_parts(parts):
    from Tracker.services.scheduling import data as sched
    finished = sched._UNSCHEDULABLE_PART_STATUSES - HELD_STATUSES
    return [p for p in parts if p.part_status not in finished
            and not (p.step_id and p.step.is_terminal)]


def _missing_units(wo, parts) -> int:
    """Units an open work order is for but has no part for yet. Nothing can schedule
    them, so they count against the projection as unplanned quantity does."""
    if wo.is_ended:
        return 0
    return max(0, (wo.quantity or 0) - sum(1 for p in parts if p.part_status != 'CANCELLED'))


def _wo_due(wo) -> date | None:
    return (wo.order_line.due_date if wo.order_line_id and wo.order_line else None) or wo.expected_completion


def _projection(due, projected_dt, open_count, covered_count, unplanned, tenant,
                undelivered: int = 0) -> Projection:
    """Projected finish against `due`, on the plant's calendar. `undelivered`: units still
    owed and not shipped (_undelivered). The due date is a delivery date, so past it with
    anything undelivered is late — whatever the schedule says, and before "not
    scheduled": units waiting at Ship, unscheduled work and a stale schedule (its finish
    already past) all read on track or not-scheduled on an overdue order. Otherwise work
    not on the schedule (unplanned quantity, or open units with no task) is "not
    scheduled" — never "on track"."""
    from Tracker.services.core.clock import plant_tz, tenant_today
    projected = projected_dt.astimezone(plant_tz(tenant)).date() if projected_dt else None
    today = tenant_today(tenant)
    if due and undelivered and today > due:
        late_by = max((projected or today) - due, today - due).days
        return Projection(due, projected, late_by, "late")
    if unplanned > 0 or (open_count and covered_count < open_count):
        slip = (projected - due).days if (projected and due and projected > due) else None
        return Projection(due, projected, slip, "not_scheduled")
    if projected is None:
        return Projection(due, None, None, "on_track")
    if due and projected > due:
        return Projection(due, projected, (projected - due).days, "late")
    return Projection(due, projected, 0 if due else None, "on_track")


def _wo_blockers(wo, f: _Facts) -> list[Blocker]:
    out: list[Blocker] = []
    if _missing_units(wo, f.parts_by_wo.get(wo.id, [])) and not f.parts_by_wo.get(wo.id):
        out.append(Blocker('no_units', f"{wo.ERP_id}: no units created yet", f"/workorder/{wo.id}"))
    if wo.id in f.held_wo or wo.workorder_status == 'ON_HOLD':
        out.append(Blocker('on_hold', f"{wo.ERP_id} on hold", f"/workorder/{wo.id}"))
    parts = f.parts_by_wo.get(wo.id, [])
    quarantined = sum(1 for p in parts if p.part_status == 'QUARANTINED')
    if quarantined:
        out.append(Blocker('quarantined', f"{wo.ERP_id}: {quarantined} quarantined",
                           f"/workorder/{wo.id}/control"))
    for core in f.awaiting_cores_by_wo.get(wo.id, []):
        out.append(Blocker('awaiting_authorisation', f"{core.core_number} awaiting authorisation",
                           f"/reman/cores/{core.id}"))
    if wo.id in f.short_wo:
        out.append(Blocker('material_short', f"{wo.ERP_id} material short", "/production/requirements"))
    return out


def _order_core_blockers(order, lines, f: _Facts) -> list[Blocker]:
    """From the cores received for the order: lines still short of their cores, and
    cores waiting on the customer's authorisation. Counted against the LINE's quantity
    by core type, since the cores arrive before (and apart from) any work order. A line
    with no core received for it isn't a core line, so it gets no chip."""
    cores = f.cores_by_order.get(order.id, [])
    out: list[Blocker] = []
    # Dealt by the one deal (deal_to_lines) — to the line of the core's fulfilment, else
    # the lines of its type — each taking up to its quantity, so cores received and cores
    # shipped follow one rule. Counted against every line of the type, a new-build line
    # beside a repair line read as short of cores it never takes.
    dealt = deal_to_lines(lines, [(c, c.core_type_id, c.fulfilment_mode) for c in cores])
    for ln in sorted(lines, key=lambda ln: ln.line_number):
        n = len(dealt.get(ln.id, []))
        if 0 < n < ln.quantity:
            out.append(Blocker('cores_missing', f"L{ln.line_number}: cores {n}/{ln.quantity} received",
                               "/reman/cores"))
    for core in cores:
        if core.status == 'AWAITING_AUTHORISATION':
            out.append(Blocker('awaiting_authorisation', f"{core.core_number} awaiting authorisation",
                               f"/reman/cores/{core.id}"))
    return out


def _progress(ordered, planned, parts) -> Progress:
    return Progress(
        ordered=ordered, planned=planned,
        in_work=sum(1 for p in parts if p.part_status in IN_WORK_STATUSES),
        done=sum(1 for p in parts if p.part_status in DONE_STATUSES),
        # Delivered: shipped, or destroyed at the customer's instruction (fulfils its line).
        shipped=sum(1 for p in parts if p.part_status == 'SHIPPED' or p.destroyed_for_customer))


def _undelivered(parts, owed: int) -> int:
    """Units still OWED and not shipped: `owed` less the units of `parts` shipped or
    placed elsewhere (fitted into another unit, banked as a core — built output that
    never ships as itself) — whatever state the rest are in (in work, waiting at Ship,
    built, not started or not yet created). The one count the order row and its
    work-order rows judge "past due" by. Surplus beyond what's owed (a work order's
    yield gross-up, an exchange core rebuilt to stock once the exchange is met) never
    counts: it isn't owed to anyone."""
    gone = sum(1 for p in parts if p.part_status == 'SHIPPED'
               or p.part_status in status_meaning.PLACED_ELSEWHERE)
    return max(0, owed - gone)


def _owed_back(parts) -> int:
    """A customer's own units owed back to them: those that will ship back as
    themselves (Parts.ships_back)."""
    return sum(1 for p in parts if p.ships_back)


def _wo_owed(wo) -> int:
    """The good units a work order covers (order_line.wo_covers, OrderLine.planned_quantity's
    measure)."""
    from Tracker.services.mes.order_line import wo_covers
    return wo_covers(wo)


def unit_fulfilment(part) -> str | None:
    """What an order's unit fulfils: a customer's core its mode (repair-and-return, or
    exchange — exchange stock shipped against an order too), anything else a new build."""
    from django.core.exceptions import ObjectDoesNotExist
    try:
        core = part.core_role
    except ObjectDoesNotExist:
        return 'NEW_BUILD'
    return getattr(core, 'fulfilment_mode', None)


def unit_cutoff(part):
    """When a linked unit's demand was fixed: a unit on a job of its own order with no line
    is that job's work, and lines are additive — a line added to the order after the job
    is new demand it doesn't cover (line_for_new_work_order's ruling). None for any other
    linked unit (a customer's core covers its order's lines whenever they were added)."""
    wo = part.work_order if part.work_order_id else None
    if wo is not None and wo.related_order_id == part.order_id and wo.order_line_id is None:
        return wo.created_at
    return None


def deal_to_lines(lines, items, covered=None, *, overflow: bool = False) -> dict:
    """Deal `items` — (thing, part type id, fulfilment) — ONCE across an order's live
    `lines`, each line taking up to its quantity less what `covered` says its own work
    already covers, in line order. The one deal (the order page and Shipping card,
    planned quantity, cores received):

    - to the lines whose fulfilment matches first: a customer's core to its reman line,
      exchange stock to the exchange line, a built unit to new-build lines — dealt by
      part type alone, a mixed order's repair cores filled its new-build line;
    - only when the order has no line of that fulfilment for the part type, to its lines
      of the part type (a shop that never sets fulfilment receives repair cores against
      its default new-build lines).

    `overflow`: for what has SHIPPED — a unit no line has room for still counts, as
    over-delivery on the first line it was dealt to, so a shipped unit is never dropped
    from the card. Planned and owed readings leave it off: over-delivery never makes a
    line owed or covered beyond its quantity.
    {line_id: [thing]}."""
    covered = covered or {}
    live = sorted((ln for ln in lines if ln.status != 'CANCELLED' and not ln.archived),
                  key=lambda ln: ln.line_number)
    room = {ln.id: max(0, ln.quantity - covered.get(ln.id, 0)) for ln in live}
    groups: dict = {}
    for item in items:
        thing, pt, kind = item[:3]
        # An optional fourth: the lines it may cover were made by then (unit_cutoff).
        cutoff = item[3] if len(item) > 3 else None
        groups.setdefault((pt, kind, cutoff), []).append(thing)
    matched, fallback = [], []
    for (pt, kind, cutoff), group in groups.items():
        eligible = [ln for ln in live if ln.part_type_id == pt
                    and (cutoff is None or ln.created_at is None or ln.created_at <= cutoff)]
        targets = [ln for ln in eligible if ln.fulfilment == kind]
        if targets:
            matched.append((group, targets))
        else:
            fallback.append((group, eligible))
    out: dict = {}
    # Matching lines take theirs before a fallback deal can use up their room.
    for group, targets in matched + fallback:
        for ln in targets:
            take = min(len(group), room[ln.id])
            if take:
                out.setdefault(ln.id, []).extend(group[:take])
                room[ln.id] -= take
                group = group[take:]
        if overflow and group and targets:
            out.setdefault(targets[0].id, []).extend(group)
    return out


def _deal_linked(lines, wos, linked) -> dict:
    """The order's linked units (linked_units), dealt to its lines by the one deal
    (deal_to_lines), each line taking what its own work orders leave uncovered —
    OrderLine.planned_quantity's deal — and any with no room counted as over-delivery
    on their line: these are progress and shipped readings (the order page, the
    Shipping card, on-time delivery), and a unit that went is never dropped.
    {line_id: [Parts]}."""
    covered = {ln.id: sum(_wo_owed(w) for w in wos if w.order_line_id == ln.id) for ln in lines}
    items = [(p, p.part_type_id, unit_fulfilment(p), unit_cutoff(p))
             for p in sorted(linked, key=lambda p: p.ERP_id or '')
             # The one owed-back rule (Parts.wont_ship_back_q); a unit destroyed at the
             # customer's instruction fulfils its line all the same.
             if p.ships_back or p.destroyed_for_customer]
    return deal_to_lines(lines, items, covered, overflow=True)


def _dues(lines, wos) -> list:
    """The order's due dates: its open lines', else (an order entered before lines) its
    work orders'."""
    return ([ln.due_date for ln in lines if ln.due_date and ln.status == 'OPEN' and not ln.archived]
            or [d for d in map(_wo_due, wos) if d])


def _order_due(order, lines, wos):
    """The order's promised date: its estimated completion, else the latest of _dues —
    the one date the order row, its linked-unit rows and on-time delivery judge by."""
    dues = _dues(lines, wos)
    return order.estimated_completion or (max(dues) if dues else None)


def linked_units(parts):
    """`parts` narrowed to units LINKED to their order: on an order (Parts.order) and
    worked on a job that isn't one of that order's lines — a repair core rebuilt on its
    teardown job, exchange stock, a unit on a job raised for the order with no line. The
    one rule for which units are dealt to an order's lines rather than counted through
    their job's line: the Shipping card, on-time delivery and planned quantity read it.
    A unit on a job of the order with no line used to fall between the two and go
    uncounted."""
    from django.db.models import F
    return (parts.filter(order__isnull=False, work_order__isnull=False)
            .exclude(work_order__order_line__order=F('order')))


def linked_unit_dues(order_ids) -> dict:
    """{part id: (order line or None, the order's due date)} for the orders' linked units
    (linked_units): each judged against the line it is dealt to (_deal_linked), else the
    order — as the order page judges it, so on-time delivery and the page agree. Callers
    pass ids of orders already scoped to the tenant."""
    from Tracker.models import Orders, Parts, WorkOrder
    out: dict = {}
    for order in Orders.unscoped.filter(pk__in=order_ids).prefetch_related('lines'):  # tenant-safe: ids from tenant rows
        lines = [ln for ln in order.lines.all() if not ln.archived]
        wos = list(WorkOrder.unscoped.live().filter(related_order=order)  # tenant-safe: keyed to the order
                   .exclude(workorder_status='CANCELLED'))
        linked = list(linked_units(Parts.unscoped.live().filter(order=order))  # tenant-safe: keyed to the order
                      .select_related('core_role'))
        due = _order_due(order, lines, wos)
        dealt = {p.id: ln for ln_id, ps in _deal_linked(lines, wos, linked).items()
                 for ln in lines if ln.id == ln_id for p in ps}
        for p in linked:
            out[p.id] = (dealt.get(p.id), due)
    return out


def _row(order, f: _Facts) -> OrderBookRow:
    lines = [ln for ln in order.lines.all() if ln.status == 'OPEN' and not ln.archived]
    wos = [w for w in f.wos_by_order.get(order.id, []) if w.workorder_status != 'CANCELLED']
    linked = f.linked_parts_by_order.get(order.id, [])
    parts = [p for w in wos for p in f.parts_by_wo.get(w.id, [])] + linked
    ordered = sum(ln.quantity for ln in lines)
    planned = sum(ln.planned_quantity for ln in lines)
    unplanned = sum(ln.remaining_quantity for ln in lines)
    if not lines:
        # An order with work but no lines (entered before lines existed): its work
        # orders are the only statement of what it's for.
        # Owed, not the gross-up; with no line to owe it to, a job's own ending decides.
        ordered = planned = sum(max(0, w.good_target - (w.short_close_returned_quantity or 0)) for w in wos)
    missing = sum(_missing_units(w, f.parts_by_wo.get(w.id, [])) for w in wos)

    dues = _dues(lines, wos)
    earliest_due = min(dues) if dues else None
    due = _order_due(order, lines, wos)

    finishes = [f.finish_by_wo[w.id] for w in wos if w.id in f.finish_by_wo]
    open_count = covered = 0
    for w in wos:
        op = _open_parts(f.parts_by_wo.get(w.id, []))
        open_count += len(op)
        covered += sum(1 for p in op if p.id in f.covered_by_wo.get(w.id, ()))
    op = _open_parts(linked)
    open_count += len(op)
    covered += sum(1 for p in op if p.id in f.finish_by_part)
    finishes += [f.finish_by_part[p.id] for p in linked if p.id in f.finish_by_part]
    projection = _projection(due, max(finishes) if finishes else None, open_count, covered,
                             unplanned + missing, order.tenant,
                             undelivered=_undelivered(parts, ordered))

    blockers = _order_core_blockers(order, lines, f)
    blockers += [Blocker('quarantined', f"{p.ERP_id} quarantined", f"/workorder/{p.work_order_id}/control")
                 for p in linked if p.part_status == 'QUARANTINED']
    for b in (b for w in wos for b in _wo_blockers(w, f)):
        if b not in blockers:  # a linked core on one of the order's WOs is chipped once
            blockers.append(b)
    return OrderBookRow(
        order_id=str(order.id), order_number=order.order_number or "", name=order.name,
        customer_name=order.company.name if order.company_id else None,
        earliest_due=earliest_due, unplanned=unplanned, projection=projection,
        blockers=tuple(blockers[:MAX_CHIPS]), more_blockers=max(0, len(blockers) - MAX_CHIPS),
        progress=_progress(ordered, planned, parts))


def _on_time(tenant, user) -> OnTimeDelivery:
    """On-time delivery over the units `user` may see — every figure on the book is
    scoped; a customer reading their orders saw the whole shop's OTD."""
    from Tracker.models import Parts
    from Tracker.services.mes.shipping import delivery_performance
    d = delivery_performance(tenant, days=90, units=Parts.objects.for_user(user))  # scoped
    return OnTimeDelivery(days=d['days'], deliveries=d['deliveries'], on_time=d['on_time'],
                          on_time_pct=d['on_time_pct'], unmeasured=d['unmeasured'])


# --------------------------------------------------------------------------- API

def order_book(user, tenant) -> OrderBook:
    """Every open order the user may see, at risk first, then earliest due."""
    from Tracker.models import Orders
    orders = list(Orders.objects.for_user(user)  # scoped to what the user may see
                  .filter(archived=False).exclude(order_status__in=OPEN_ORDER_EXCLUDED)
                  .select_related('company').prefetch_related('lines'))
    f = _facts(user, orders)
    rows = [_row(o, f) for o in orders]
    far = date.max
    rows.sort(key=lambda r: (not r.at_risk, r.earliest_due or far, r.order_number))
    return OrderBook(rows=tuple(rows), on_time=_on_time(tenant, user))


def order_detail(order, user) -> OrderDetail:
    from Tracker.models import Parts
    f = _facts(user, [order])
    row = _row(order, f)
    wos = [w for w in f.wos_by_order.get(order.id, []) if w.workorder_status != 'CANCELLED']

    linked = f.linked_parts_by_order.get(order.id, [])
    order_lines = list(order.lines.filter(archived=False).select_related('part_type'))
    linked_by_line = _deal_linked(order_lines, wos, linked)
    lines = []
    for ln in order_lines:
        parts = [p for w in wos if w.order_line_id == ln.id for p in f.parts_by_wo.get(w.id, [])]
        parts += linked_by_line.get(ln.id, [])
        lines.append(LineView(
            line_id=str(ln.id), line_number=ln.line_number, part_type_id=str(ln.part_type_id),
            part_type_name=ln.part_type.name, quantity=ln.quantity, remaining=ln.remaining_quantity,
            due_date=ln.due_date, status=ln.status,
            progress=_progress(ln.quantity, ln.planned_quantity, parts),
            fulfilment=ln.fulfilment))

    wo_views = []
    for w in sorted(wos, key=lambda w: w.ERP_id):
        op = _open_parts(f.parts_by_wo.get(w.id, []))
        cov = sum(1 for p in op if p.id in f.covered_by_wo.get(w.id, ()))
        wo_views.append(WorkOrderView(
            work_order_id=str(w.id), erp_id=w.ERP_id, status=w.workorder_status,
            released=w.released_at is not None, due=_wo_due(w),
            projection=_projection(_wo_due(w), f.finish_by_wo.get(w.id), len(op), cov,
                                   _missing_units(w, f.parts_by_wo.get(w.id, [])), order.tenant,
                                   undelivered=_undelivered(f.parts_by_wo.get(w.id, []), _wo_owed(w))),
            blockers=tuple(_wo_blockers(w, f))))
    # The work orders the order's own units are worked on without being the order's —
    # a repair core on its teardown WO. Judged on those units alone, against the order.
    linked_by_wo: dict = {}
    for p in f.linked_parts_by_order.get(order.id, []):
        linked_by_wo.setdefault(p.work_order, []).append(p)
    for w, ps in sorted(linked_by_wo.items(), key=lambda kv: kv[0].ERP_id):
        op = _open_parts(ps)
        finishes = [f.finish_by_part[p.id] for p in ps if p.id in f.finish_by_part]
        wo_views.append(WorkOrderView(
            work_order_id=str(w.id), erp_id=w.ERP_id, status=w.workorder_status,
            released=w.released_at is not None, due=row.projection.due,
            projection=_projection(row.projection.due, max(finishes) if finishes else None, len(op),
                                   sum(1 for p in op if p.id in f.finish_by_part), 0, order.tenant,
                                   # The customer's own units: owed back if they ship back.
                                   undelivered=_undelivered(ps, _owed_back(ps))),
            blockers=(), units=tuple(p.ERP_id for p in ps)))

    # One row per shipment per line, judged as delivery_performance judges it — over the
    # same units the row's progress counts: the order's work orders' and its linked
    # units (a repair core rebuilt on its teardown WO shipped missing from this list).
    # A returned unit shipped again isn't a delivery against demand (ruling 2026-11-30).
    from django.db.models import Q
    from Tracker.services.core.clock import plant_tz
    lines_by_id = {ln.id: ln for ln in order_lines}
    line_of_linked = {p.id: lines_by_id[ln_id] for ln_id, ps in linked_by_line.items() for p in ps}
    shipped = (Parts.objects.for_user(user)  # scoped
               .filter(Q(work_order__related_order=order) | Q(id__in=[p.id for p in linked]),
                       archived=False, part_status='SHIPPED', returned_from__isnull=True,
                       customer_shipment__isnull=False, customer_shipment__is_voided=False)
               .values_list('id', 'customer_shipment_id', 'customer_shipment__shipment_number',
                            'customer_shipment__shipped_at', 'work_order__related_order_id',
                            'work_order__order_line__line_number',
                            'work_order__order_line__due_date', 'work_order__expected_completion'))
    groups: dict = {}
    for pid, sid, number, at, wo_order, line_no, line_due, wo_due in shipped:
        if wo_order != order.id:
            # A linked unit: judged against the line it was dealt to, else the order.
            ln = line_of_linked.get(pid)
            line_no, line_due, wo_due = (ln.line_number if ln else None,
                                         ln.due_date if ln else None, row.projection.due)
        key = (sid, line_no)
        g = groups.setdefault(key, {'number': number, 'at': at, 'line': line_no,
                                    'due': line_due or wo_due, 'qty': 0})
        g['qty'] += 1
    shipments = []
    tz = plant_tz(order.tenant)
    for (sid, _), g in sorted(groups.items(), key=lambda kv: (kv[1]['at'] or timezone.now())):
        # The plant's day, as delivery_performance reads it, so a row's mark and the OTD agree.
        shipped_on = g['at'].astimezone(tz).date() if g['at'] else None
        shipments.append(ShipmentView(
            shipment_id=str(sid), shipment_number=g['number'] or "", shipped_at=shipped_on,
            line_number=g['line'], quantity=g['qty'],
            on_time=(shipped_on <= g['due']) if (shipped_on and g['due']) else None))

    # Ready to ship is the shipping screen's own rule (shipping.shippable): not a unit on
    # hold, quarantined or in rework at the last step, not one that has left.
    from Tracker.services.mes.shipping import shippable
    ready = sum(1 for p in [p for w in wos for p in f.parts_by_wo.get(w.id, [])] + linked
                if shippable(p) is None)
    return OrderDetail(row=row, original_completion=order.original_completion_date,
                       estimated_completion=order.estimated_completion,
                       lines=tuple(lines), work_orders=tuple(wo_views),
                       shipments=tuple(shipments), ready_to_ship=ready)
