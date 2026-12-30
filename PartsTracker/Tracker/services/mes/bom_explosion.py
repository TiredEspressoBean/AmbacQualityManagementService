"""BOM explosion → in-house component work orders (make-side, MRP-lite).

Given an assembly work order, walk its released ASSEMBLY BOM. For each **MAKE** line, net
the required quantity against available supply (on-hand accepted stock of the component +
quantity already on live component WOs pegged to this parent + line), and create a child
WorkOrder for the shortfall — pegged to the parent WO and BOM line. The CP-SAT solver
already turns that peg into a cross-WO precedence (child finish + staging ≤ the parent's
`consumed_at_step` start; see `services/scheduling/solver.py`), so this service only has to
*populate* the pegs. Recurses for multi-level BOMs (a component that is itself an assembly).

**BUY** lines are recorded in the result for the buy-side availability pass (Phase 2), not
acted on here.

Known Phase-1 limitations (honest scope):
- On-hand netting is not a hard *reservation*: two assembly WOs exploded against the same
  limited stock can each count it. A real allocation/reservation ledger is future work
  (the inventory ledger itself is a documented Phase-2 in `services/mes/inventory.py`).
- A component's build process is resolved as the single APPROVED, current, non-disassembly
  `Processes` for its part type. If there are zero or several, the line is reported `short`
  (we don't guess a routing) rather than guessed.
"""
from __future__ import annotations

import logging
import math
from dataclasses import dataclass, field
from decimal import Decimal

from django.db import transaction
from django.db.models import Sum

logger = logging.getLogger(__name__)

# WorkOrder statuses that count as live (in-flight supply, not cancelled / shipped out).
from Tracker.models.order_status_meaning import WO_OPEN as _LIVE_WO_STATUSES  # noqa: E402
# Guard against pathological / self-referential BOMs.
_MAX_DEPTH = 12


@dataclass
class ExplodeResult:
    """What an explosion did / would do, aggregated across the whole tree."""
    created: list = field(default_factory=list)  # {wo, component, qty, process}
    netted: list = field(default_factory=list)   # {component, required, covered}
    buy: list = field(default_factory=list)      # {component, required}
    short: list = field(default_factory=list)    # {component, required, reason}

    def merge(self, other: "ExplodeResult") -> None:
        self.created += other.created
        self.netted += other.netted
        self.buy += other.buy
        self.short += other.short

    def as_summary(self) -> dict:
        return {
            'created_count': len(self.created),
            'created': [
                {
                    'work_order_id': str(c['wo'].id) if c['wo'] is not None else None,
                    'erp_id': c['wo'].ERP_id if c['wo'] is not None else None,
                    'component': c['component'],
                    'quantity': c['qty'],
                    'process': c['process'],
                }
                for c in self.created
            ],
            'netted': self.netted,
            'buy': self.buy,
            'short': self.short,
        }


def _released_bom(part_type):
    """The effective released ASSEMBLY BOM for a part type, or None (leaf / purchased).

    The latest RELEASED version — deliberately NOT gated on `is_current_version`. Opening a
    draft revision flips the released row to non-current (the draft becomes the chain head),
    but the released BOM is still what the floor builds to until the draft is itself released.
    Gating on is_current_version would make an open draft silently erase the production BOM.
    """
    from Tracker.models import BOM
    return (
        BOM.objects.in_force().filter(   # tenant-safe: .objects auto-scopes to the request tenant
            part_type=part_type).first()
    )


def _build_process(component_type):
    """The new-build routing for `component_type` (build_process): what a component
    explosion, a new-build order line and a new job for the part type are made on."""
    return build_process(component_type)


def build_process(part_type, *, reman: bool = False):
    """The single APPROVED, non-disassembly process that makes `part_type` for its
    purpose — the one home every "which routing" question reads. New build is the base
    track; remanufacture and rework routes are additions (build-vs-reman split), so a
    new build chooses among the non-remanufactured routes only and a reman line among
    the remanufactured ones — an approved rework route made every new-build line of its
    part type ambiguous. Returns (process, None) on a unique match, else (None, reason)
    — we never guess which routing to use when it's ambiguous.

    Not `is_current_version`: opening a draft revision makes the approved row
    non-current (the draft is now the latest version) while it is still the routing in
    force. Approving the revision archives its predecessor, so "approved and not
    archived" is exactly the version in force — one per process, even mid-revision.
    Requiring "current" made every open revision read as "no approved build process".
    """
    from Tracker.models import Processes
    procs = list(
        Processes.objects.filter(archived=False,   # tenant-safe: .objects auto-scopes to the request tenant
            part_type=part_type, status='APPROVED', is_disassembly=False, is_remanufactured=reman,
            # A temporary change's version is approved and in force too, but only for
            # the work orders its change order named — never a second build routing.
            is_temporary=False)[:2]
    )
    kind = "remanufacture" if reman else "build"
    if not procs:
        return None, f"no approved {kind} process for this part type"
    if len(procs) > 1:
        return None, f"several approved {kind} processes — none designated"
    return procs[0], None


def _available_supply(component_type, parent_wo, line) -> Decimal:
    """Existing supply that offsets a MAKE line's requirement: finished in-house stock of
    the component (Parts marked IN_STOCK) + quantity already on live component WOs pegged
    to this (parent, line). The pegged term makes re-explosion idempotent. (MAKE
    components are in-house PartTypes — their inventory is Parts, not MaterialLots, which
    now only track purchased Materials.)"""
    from Tracker.models import WorkOrder
    from Tracker.services.mes.bom import usable_stock_parts

    # Not every IN_STOCK part is cover: archived, reserved-to-a-core and — for a new
    # build — recovered parts are on the shelf but unusable here. Over-counting cover
    # is the dangerous direction: explosion would skip raising the work order that
    # makes the component.
    from Tracker.services.reman.demand import takes_pooled_parts
    on_hand = usable_stock_parts(
        component_type.id, tenant=parent_wo.tenant,
        for_reman=takes_pooled_parts(parent_wo),
    ).count()
    pegged = (
        WorkOrder.objects.live().filter(   # tenant-safe: .objects auto-scopes to the request tenant
            pegged_to_workorder=parent_wo, pegged_to_bom_line=line,
            workorder_status__in=_LIVE_WO_STATUSES)
        .aggregate(s=Sum('quantity'))['s'] or 0
    )
    return Decimal(on_hand) + Decimal(pegged)


def explode_work_order(work_order, user=None, create: bool = True, _seen=None, _depth: int = 0) -> ExplodeResult:
    """Explode `work_order`'s released BOM into pegged component WOs (see module docstring).

    `create=False` does a shallow (top-level) dry run — it reports what *would* be made
    without creating WOs and without recursing. `create=True` creates + pegs child WOs and
    recurses through multi-level BOMs. Returns an `ExplodeResult`.
    """
    from Tracker.models import BOMLine
    from Tracker.services.mes.work_order import plan_work_order

    result = ExplodeResult()
    part_type = work_order.process.part_type if work_order.process_id else None
    if part_type is None or _depth > _MAX_DEPTH:
        return result
    if _seen is None:
        _seen = {part_type.id}

    bom = _released_bom(part_type)
    if bom is None:
        return result  # leaf / no assembly BOM → nothing to explode

    # tenant-safe: `bom` is a tenant-scoped row; its lines belong to the same tenant.
    lines = BOMLine.objects.filter(archived=False, bom=bom).select_related('component_type', 'material')
    for line in lines:
        if line.is_optional:
            continue
        required = Decimal(line.quantity) * Decimal(work_order.quantity)

        if line.source == 'BUY':
            # Purchased — the buy-side pass (material gate / sourcing report) handles it.
            # Never spawns a child WO, whether it's a raw Material or a buyable PartType:
            # a bought part is procured, not produced, even though we could make it.
            from Tracker.services.mes.bom import buy_line_item
            buy = buy_line_item(line)
            if buy is not None:
                result.buy.append({'component': buy.name, 'buy_kind': buy.kind,
                                   'material_id': str(buy.id),
                                   'required': float(required)})
            else:
                # BUY with no component, or pointing at a make-only part type — an
                # authoring error that would otherwise vanish silently.
                result.short.append({
                    'component': line.component_label,
                    'required': float(required),
                    'reason': 'BUY line has no purchasable component set',
                })
            continue

        # --- MAKE line (in-house component / PartType) ----------------------
        comp = line.component_type
        if comp is None:
            continue  # MAKE line without an in-house component set (misconfigured)
        available = _available_supply(comp, work_order, line)
        shortfall = required - available
        if shortfall <= 0:
            result.netted.append({'component': comp.name, 'required': float(required),
                                  'covered': float(available)})
            continue
        if comp.id in _seen:
            result.short.append({'component': comp.name, 'required': float(shortfall),
                                 'reason': 'BOM cycle — component depends on itself'})
            continue
        proc, reason = _build_process(comp)
        if proc is None:
            result.short.append({'component': comp.name, 'required': float(shortfall),
                                 'reason': reason})
            continue

        qty = int(math.ceil(shortfall))
        if not create:  # shallow preview — don't create, don't recurse
            result.created.append({'wo': None, 'component': comp.name, 'qty': qty,
                                   'process': proc.name})
            continue

        child = plan_work_order(
            tenant=work_order.tenant, process=proc, quantity=qty, user=user,
            auto_explode=False,  # this service owns the recursion, not plan_work_order
            apply_yield=True,    # `qty` is good components needed → start more for scrap
        )
        child.pegged_to_workorder = work_order
        child.pegged_to_bom_line = line
        child.save(update_fields=['pegged_to_workorder', 'pegged_to_bom_line'])
        result.created.append({'wo': child, 'component': comp.name, 'qty': qty,
                               'process': proc.name})
        # recurse for multi-level BOMs, guarding against cycles
        result.merge(explode_work_order(
            child, user=user, create=True, _seen=_seen | {comp.id}, _depth=_depth + 1))

    return result


def explode_work_order_tx(work_order, user=None, create: bool = True) -> ExplodeResult:
    """`explode_work_order` wrapped in its own transaction — the entry point for the
    explicit re-explode action (auto-explode from `plan_work_order` already runs inside
    that call's transaction)."""
    with transaction.atomic():
        result = explode_work_order(work_order, user=user, create=create)
    logger.info("Exploded WO %s: created=%d netted=%d buy=%d short=%d by user=%s",
                work_order.ERP_id, len(result.created), len(result.netted),
                len(result.buy), len(result.short), getattr(user, 'id', None))
    return result
