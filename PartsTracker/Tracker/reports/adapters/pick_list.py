"""
Material Requisition adapter.

A Material Requisition is the shop-floor document printed at job release that lists
every component and raw material required to build a work order quantity, and
records who pulled it, who checked it and who took delivery.

It is one of three material documents and the only per-JOB one. The shelf walk is
`pick_sheet` — one row per material across every open job, ordered by location,
because a picker walks the crib once rather than once per work order. The per-bench
kit is `staging_list`. This sheet is what authorises issue against a job and carries
the signatures; calling it a pick list too made three documents claim the same name.

The PDF covers:
- Title block: work order number, part being built, qty to produce, due date
- Component table:
    Find # | Part Number | Description | Qty/Ea | Qty Req'd | Pull from | Lot pulled | Opt | ✓
  where "Pull from" names the lots FEFO consumption will draw, "Lot pulled" is written
  in by the picker, and ✓ is the picker's check
- Issue record: Picked by / Checked by / Issued to / Cell, each with name and date
- Footer: "Record the lot you actually pulled — that is the lot the traceability
  record will claim went into the unit. Return this sheet to production after picking."
  (pick_list.typ is the source of truth for the printed layout.)

Qty Required per line = BOMLine.quantity × WorkOrder.quantity.  This
multiplication is performed in build_context(); the template only displays the
pre-computed value.

Part type is resolved via WorkOrder → Process → PartType.  The released BOM for
that PartType is then fetched (status=RELEASED).

Lines are scoped to the job's ROUTE, not to the whole BOM. `BOMLine.consumed_at_step`
pegs a line to the operation that consumes it, and a process may carry rework or
alternate branches a released job will not run; picking those would hand the crib parts
for operations that are not going to happen. The route comes from `resolve_route` walking
DEFAULT edges from the process head — the same resolver the scheduler uses.

Reman repair branches (Repair nodes) are off the DEFAULT route, so lines pegged to them
show as off-route here: whether a unit takes a repair is decided per unit at its check,
and this sheet is per work order. A core's own parts for its expected repairs come from
its rebuild kit (`reman.rebuild`), which keeps Repair-node lines for the codes raised on
that unit. An off-route line is *shown*
and marked not-picked rather than dropped: a line that vanishes reads as a BOM that
never had it. A line pegged to nothing is always in scope, and if no route can be
resolved at all nothing is filtered (silently under-picking is worse than over-picking —
the picker cannot see an absence).

Defense-in-depth: every ORM query in build_context() filters by
tenant explicitly, in addition to the param serializer's upstream
check. See Documents/TYPST_MIGRATION_PLAN.md "SPC service methods
and tenant scoping" for the rationale.
"""
from __future__ import annotations

import datetime
from decimal import Decimal
from typing import Optional

from pydantic import BaseModel, Field
from rest_framework import serializers

from Tracker.reports.adapters.base import ReportAdapter
from Tracker.services.core.clock import tenant_today


# ---------------------------------------------------------------------------
# Pydantic context models
# ---------------------------------------------------------------------------


class PickListItem(BaseModel):
    """One component row in the pick list table."""

    find_number: str
    component_part_number: str
    component_name: str
    qty_per_assembly: str     # Decimal serialized as string to avoid float noise
    qty_required: str         # qty_per_assembly × WO quantity, as string
    unit_of_measure: str
    is_optional: bool

    # Where the picker goes and what they pull. `lots` names the lots consumption
    # will actually draw (FEFO) — pulling those keeps the traceability record
    # matching what physically went into the unit, which is the claim an AS9100
    # audit tests. Blank for MAKE lines: those are built, not picked.
    consumed_at_step: str = ""
    storage_location: str = ""  # kept for older fixtures; each lot carries its place
    lots: str = ""            # each lot with its own location and quantity (U1)
    qty_short: str = ""       # blank when fully covered, and always for an optional line
    expected: str = ""        # an optional line's expected use (U2): "up to N, expected M"

    # Why this line has no lot to pull, or "" when it is genuinely pickable.
    # Without it a line the crib never holds renders exactly like an out-of-stock
    # one — both a dash — and the picker goes hunting for something that was never
    # there. Three distinct reasons: built here (MAKE), not on this job's branch, or
    # a BUY line whose part type isn't marked buyable — which is a BOM defect rather
    # than anything the picker can act on. Purchased PARTS are kitted like materials
    # now, so they are no longer a reason.
    not_picked_reason: str = ""

    @property
    def is_make(self) -> bool:
        """Back-compat for anything still reading the old flag."""
        return bool(self.not_picked_reason)


class PickListContext(BaseModel):
    """Top-level shape passed to the pick_list.typ template."""

    # ---- Work order header ----
    wo_number: str
    part_number: str
    part_name: str
    qty_to_produce: int
    due_date: Optional[datetime.date]

    # ---- Pick items ----
    items: list[PickListItem] = Field(default_factory=list)
    total_line_count: int
    # Shortages are per-row and easy to miss on a long BOM; the header carries the
    # count so a picker knows before walking to the crib, not on line 31.
    short_line_count: int = 0

    # ---- Document metadata ----
    # Code 128 of the work order, so the sheet can be scanned back to the job.
    barcode_svg: str = ""
    # The work order's page: the sheet scans back to its job (the QR is the main code).
    qr_svg: str = ""
    tenant_name: str
    generated_date: datetime.date


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


from Tracker.reports.adapters.base import quantity_text as _fmt_qty  # noqa: E402 — the one formatter


# ---------------------------------------------------------------------------
# DRF param serializer
# ---------------------------------------------------------------------------


class PickListParamsSerializer(serializers.Serializer):
    """
    Accepts {"id": <uuid>} identifying the WorkOrder to pick for.
    Confirms the WorkOrder exists in the requesting user's tenant.
    The adapter re-queries with an explicit tenant filter for
    defense-in-depth.

    WorkOrder uses a UUID primary key (SecureModel default), so the
    id field is a UUIDField, not IntegerField.
    """

    id = serializers.UUIDField()

    def validate_id(self, value):
        from Tracker.models.mes_lite import WorkOrder

        user = self.context.get("user") or (
            getattr(self.context.get("request"), "user", None)
        )
        if user is None:
            raise serializers.ValidationError("Authenticated user required.")

        tenant = getattr(user, "_current_tenant", None) or getattr(user, "tenant", None)
        if tenant is None:
            raise serializers.ValidationError("No tenant context on user.")

        # tenant-safe: explicit tenant filter
        exists = WorkOrder.unscoped.filter(id=value, tenant=tenant).exists()
        if not exists:
            raise serializers.ValidationError(f"WorkOrder {value} not found.")
        return value


# ---------------------------------------------------------------------------
# Adapter
# ---------------------------------------------------------------------------


class PickListAdapter(ReportAdapter):
    """
    Renders a Material Requisition PDF for a given WorkOrder.

    The BOM is resolved via WorkOrder → Process → PartType → released BOM.
    If no released BOM exists the items list will be empty (the template
    handles this gracefully).
    """

    name = "pick_list"
    title = "Material Requisition"
    template_path = "pick_list.typ"
    context_model_class = PickListContext
    param_serializer_class = PickListParamsSerializer

    def build_context(self, validated_params, user, tenant) -> PickListContext:
        from Tracker.models.mes_lite import WorkOrder
        from Tracker.models.mes_standard import BOM
        from Tracker.reports.services.barcodes import render_barcode_svg, render_qr_svg, work_order_url
        from Tracker.services.mes.bom import buy_line_item, planned_share
        from Tracker.services.mes.consumption import draws_from_stock, pick_text, plan_lines
        from Tracker.services.scheduling.data import process_graph
        from Tracker.services.scheduling.routing import resolve_route

        today = tenant_today(tenant)

        # tenant-safe: explicit tenant filter (defense-in-depth)
        wo = (
            WorkOrder.objects
            .filter(tenant=tenant)
            .select_related(
                "process__part_type",
                "tenant",
            )
            .get(id=validated_params["id"])
        )

        # Resolve the part type via the process link
        part_type = wo.process.part_type if (wo.process and wo.process.part_type) else None

        items: list[PickListItem] = []
        part_number = ""
        part_name = ""

        if part_type is not None:
            part_number = part_type.ERP_id or ""
            part_name = part_type.name

            # The released ASSEMBLY BOM consumption draws to — the same pick as
            # consumption._released_bom_lines: not archived, latest version. Ordering by the
            # revision text, any BOM type, picked a superseded or non-assembly BOM
            # (supply round 1, S15).
            bom = (
                BOM.objects
                .filter(
                    tenant=tenant,
                    part_type=part_type,
                    status="RELEASED",
                    bom_type="ASSEMBLY",
                    archived=False,
                )
                .prefetch_related("lines__component_type", "lines__material",
                                  "lines__consumed_at_step")
                .order_by("-version")
                .first()
            )

            # Which steps this job will actually run. A BOM line pegged to a step on a
            # rework or alternate branch is not material for THIS release, and picking it
            # anyway would pull every branch's parts on every job. `resolve_route` walks
            # DEFAULT edges only, which is precisely the nominal path a released job
            # takes — the same resolver the scheduler uses, so the sheet and the schedule
            # cannot disagree about which operations are in scope.
            #
            # From the head rather than from any part's current step: this document is
            # "what the job needs", and its quantities are line × the FULL work-order
            # quantity. A remaining-work route would contradict the quantities beside it.
            #
            # `None` means the route could not be resolved (no process, or a process with
            # no authored steps). Then nothing is filtered — under-picking silently is a
            # worse failure than over-picking, because the picker cannot see the absence.
            route_steps = None
            if wo.process_id:
                nodes, edges = process_graph(wo.process_id)
                if nodes:
                    ids, _ = resolve_route(
                        min(nodes, key=lambda n: n.order).step_id, nodes, edges)
                    route_steps = set(ids)
                    # resolve_route lists the steps to SCHEDULE, terminal ones left out;
                    # a line consumed at the terminal step the route reaches (packing at
                    # Ship) is still this job's material, not "off route" (reports hunt
                    # 2b). Only one the default path reaches — not every terminal (Scrap).
                    terminal = {n.step_id for n in nodes if n.is_terminal}
                    route_steps |= {e.to_step_id for e in edges
                                    if e.edge_type == 'DEFAULT' and e.from_step_id in route_steps
                                    and e.to_step_id in terminal}
                    if not any(e.edge_type == 'DEFAULT' for e in edges):
                        # Linear fallback (no edges): the route runs to the end by order.
                        route_steps |= terminal

            if bom is not None:
                wo_qty = Decimal(wo.quantity)
                # A reman job's recoverable lines come from its own teardown: the draw
                # never issues them (consumption.draws_from_stock, the one rule).
                is_reman = wo.cores.exists()
                # Rows to plan, planned together after the loop — each item once across
                # the job's lines (B9).
                to_plan = []
                job_steps = set()   # this job's (work order, step) picks, not held against it
                for line in bom.lines.all():
                    if line.archived:
                        continue  # a removed line isn't material for the job
                    # Off-route lines stay on the sheet rather than vanishing from it —
                    # a line that disappears looks like a BOM that never had it.
                    off_route = (
                        route_steps is not None
                        and line.consumed_at_step_id is not None
                        and line.consumed_at_step_id not in route_steps
                    )
                    qty_per = line.quantity
                    qty_req = qty_per * wo_qty
                    # A line is EITHER an in-house component_type (MAKE) or a
                    # purchased material (BUY).
                    if line.material_id:
                        component_part_number = line.material.part_number or ""
                        component_name = line.material.name
                    elif line.component_type_id:
                        component_part_number = line.component_type.ERP_id or ""
                        component_name = line.component_type.name
                    else:
                        component_part_number, component_name = "", "(unset)"
                    # Purchased lines get a pick plan — both kinds, raw material and
                    # bought part. MAKE lines are built, not picked, so they stay blank
                    # rather than showing a false shortage.
                    buy = buy_line_item(line)
                    from_teardown = buy is not None and not draws_from_stock(line, is_reman=is_reman)
                    planned_here = buy is not None and not off_route and not from_teardown
                    # An optional line: "up to N, expected M", never short (user ruling
                    # 2026-12-09, U2 — the staging screen's "an optional line isn't owed").
                    expected = ""
                    if line.is_optional:
                        share = planned_share(line)
                        if share is not None:
                            expected = _fmt_qty(qty_req * share)

                    items.append(PickListItem(
                        find_number=line.find_number or "",
                        component_part_number=component_part_number,
                        component_name=component_name,
                        qty_per_assembly=_fmt_qty(qty_per),
                        qty_required=_fmt_qty(qty_req),
                        unit_of_measure=line.unit_of_measure,
                        is_optional=line.is_optional,
                        consumed_at_step=(line.consumed_at_step.name
                                          if line.consumed_at_step_id else ""),
                        storage_location="",
                        lots="",
                        qty_short="",
                        expected=expected,
                        not_picked_reason=(
                            # Off-route wins over the rest: it is a statement about THIS
                            # job's scope, and calling an off-route MAKE line "made
                            # in-house" would imply a child work order exists for it on
                            # this job, which it does not.
                            "not on this job's route" if off_route
                            else "made in-house — not picked" if line.source == 'MAKE'
                            # The staging screen's words (B5).
                            else "from this unit's teardown — don't pull" if from_teardown
                            else "" if buy is not None
                            # A BUY line whose part type isn't marked buyable: the BOM
                            # says purchase it and the part type says it can't be. That
                            # is a BOM to fix, not a picker's problem.
                            else "not marked buyable — check the BOM"),
                    ))
                    if planned_here:
                        to_plan.append((items[-1], buy.key, qty_req, line.is_optional))
                        job_steps.add((wo.id, line.consumed_at_step_id))

                # The lots the draw will take, each item planned once across its lines;
                # this job's own pick isn't held against it (S5), and its customer's
                # free-issue lots come first, as the draw takes them.
                # Owed lines claim first, optional ones after (E2).
                plans = plan_lines([(key, qty, opt) for _i, key, qty, opt in to_plan], tenant,
                                   exclude_job=sorted(job_steps, key=str) or None,
                                   customer_id=(wo.related_order.company_id
                                                if wo.related_order_id else None))
                for (item, _key, qty_req, optional), plan in zip(to_plan, plans):
                    planned = sum((Decimal(str(p['take'])) for p in plan), Decimal('0'))
                    # Each lot with its own location and quantity (U1): the SHORT branch
                    # dropped the location (B8); now it rides in the lot text.
                    item.lots = pick_text(plan)
                    if planned < qty_req and not optional:   # an optional line isn't owed (U2)
                        item.qty_short = _fmt_qty(qty_req - planned)

        return PickListContext(
            wo_number=wo.ERP_id,
            part_number=part_number,
            part_name=part_name,
            qty_to_produce=wo.quantity,
            due_date=wo.expected_completion,
            items=items,
            total_line_count=len(items),
            short_line_count=sum(1 for i in items if i.qty_short),
            barcode_svg=render_barcode_svg(wo.ERP_id or "UNKNOWN", module_height=7.0),
            qr_svg=render_qr_svg(work_order_url(wo)),
            tenant_name=tenant.name,
            generated_date=today,
        )

    def get_filename(self, validated_params) -> str:
        return f"pick_list_{validated_params.get('id', 'unknown')}.pdf"
